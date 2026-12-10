"""配置台的登录与鉴权边界。

这里守的是三条底线：

1. **一个口令都没配时，配置台必须打不开**——它能看到并改写模型 Key、邮箱密码，
   绝不能继承 ``API_TOKEN`` 那套「留空就放行」的习惯。
2. **cookie 必须能验签**：改了伪造的值就得回登录页，不能凭「有个 cookie」就放行。
3. **JSON 接口不认 cookie 之外的东西**，除非带了正确的 ``X-API-Token``。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from factory.app import create_app
from web import auth

PASSWORD = "test-pass-for-admin-1234"


@pytest.fixture(autouse=True)
def _clean_lock_state():
    """每个用例都从「没失败过」开始，否则锁定计数会跨用例串味。"""
    auth._FAILS.clear()
    yield
    auth._FAILS.clear()


@pytest.fixture
def admin_settings(container):
    """在容器配置上打开配置台口令。

    直接改 ``container.settings`` 而不是造新 Settings：``create_app`` 会把这份
    配置注入全局容器，页面里的 ``get_settings_dep`` 读的就是它。
    """
    container.settings.admin_password = PASSWORD
    container.settings.admin_entry_token = ""
    return container.settings


@pytest.fixture
async def admin_client(admin_settings, container):
    app = create_app(admin_settings, container=container)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


@pytest.fixture
async def locked_client(container):
    """配置台完全没配口令的实例。"""
    container.settings.admin_password = ""
    container.settings.api_token = ""
    container.settings.admin_entry_token = ""
    app = create_app(container.settings, container=container)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        yield client


async def test_admin_refuses_to_open_without_password(locked_client) -> None:
    response = await locked_client.get("/admin")
    assert response.status_code == 200
    assert "配置台还没启用" in response.text
    # 登录页也不能给：没有口令时给个表单等于给个可爆破的入口
    login = await locked_client.get("/admin/login")
    assert "配置台还没启用" in login.text


async def test_login_page_is_served(admin_client) -> None:
    response = await admin_client.get("/admin/login")
    assert response.status_code == 200
    assert "管理员口令" in response.text


async def test_wrong_password_shows_hint(admin_client) -> None:
    response = await admin_client.post("/admin/login", data={"password": "nope"})
    assert response.status_code == 200
    assert "口令不对" in response.text
    assert auth.COOKIE_NAME not in response.cookies


async def test_right_password_sets_httponly_cookie(admin_client) -> None:
    response = await admin_client.post("/admin/login", data={"password": PASSWORD})
    assert response.status_code == 303
    assert response.headers["location"] == "/admin"

    cookie_header = response.headers.get("set-cookie", "")
    assert auth.COOKIE_NAME in cookie_header
    assert "httponly" in cookie_header.lower()
    assert PASSWORD not in cookie_header  # cookie 里不能出现口令原文


async def test_cookie_grants_page_access(admin_client) -> None:
    await admin_client.post("/admin/login", data={"password": PASSWORD})
    response = await admin_client.get("/admin")
    assert response.status_code == 200
    assert "体检清单" in response.text


async def test_forged_cookie_is_rejected(admin_client) -> None:
    admin_client.cookies.set(auth.COOKIE_NAME, "9999999999.deadbeef")
    response = await admin_client.get("/admin", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"


async def test_expired_cookie_is_rejected(admin_client, admin_settings) -> None:
    expired = auth.issue_cookie(admin_settings)
    expires, _, sig = expired.partition(".")
    admin_client.cookies.set(auth.COOKIE_NAME, f"{int(expires) - auth.SESSION_SECONDS - 10}.{sig}")

    response = await admin_client.get("/admin", follow_redirects=False)
    assert response.status_code == 303


async def test_entry_token_logs_in_and_strips_url(admin_client) -> None:
    response = await admin_client.get(f"/admin?token={PASSWORD}", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin"  # 地址栏不再带口令
    assert auth.COOKIE_NAME in response.headers.get("set-cookie", "")


async def test_wrong_entry_token_goes_to_login(admin_client) -> None:
    response = await admin_client.get("/admin?token=wrong", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"


async def test_api_requires_login(admin_client) -> None:
    response = await admin_client.get("/admin/api/providers")
    assert response.status_code == 401


async def test_api_accepts_api_token_header(admin_client, admin_settings) -> None:
    admin_settings.api_token = "ops-token-abcdef"
    response = await admin_client.get("/admin/api/providers", headers={"X-API-Token": "ops-token-abcdef"})
    assert response.status_code == 200
    assert "items" in response.json()


async def test_api_works_with_session_cookie(admin_client) -> None:
    await admin_client.post("/admin/login", data={"password": PASSWORD})
    response = await admin_client.get("/admin/api/providers")
    assert response.status_code == 200
    # 响应里不能出现真 Key
    assert "***" in response.text or response.json()["items"] == []


async def test_login_locks_after_repeated_failures(admin_client) -> None:
    for _ in range(auth.MAX_FAILS):
        await admin_client.post("/admin/login", data={"password": "wrong"})

    blocked = await admin_client.post("/admin/login", data={"password": PASSWORD})
    assert blocked.status_code == 200
    assert "分钟后再试" in blocked.text


async def test_logout_clears_cookie(admin_client) -> None:
    await admin_client.post("/admin/login", data={"password": PASSWORD})
    response = await admin_client.get("/admin/logout", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"

    after = await admin_client.get("/admin", follow_redirects=False)
    assert after.status_code == 303


# --------------------------------------------------------------------------- #
# 保存模型：走真实的写入路径，但把目标文件换成临时文件
# --------------------------------------------------------------------------- #
async def test_saving_providers_writes_env_and_keeps_comment(admin_client, monkeypatch, tmp_path) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("# 这段注释必须留下\nLLM_MODE=live\n", encoding="utf-8")

    monkeypatch.setattr("service.config_admin.ENV_PATH", env_file)
    monkeypatch.setattr("service.config_admin.BACKUP_DIR", tmp_path / "backup")

    async def _noop_reload():
        return None

    monkeypatch.setattr("web.routes.reload_container", _noop_reload)

    await admin_client.post("/admin/login", data={"password": PASSWORD})
    response = await admin_client.post(
        "/admin/llm",
        data={
            "llm_mode": "auto",
            "name": ["学院"],
            "model": ["qwen3.8-27b"],
            "api_base": ["http://h:11434/v1"],
            "api_key": ["sk-test-key-123456"],
        },
        follow_redirects=False,
    )

    assert response.status_code == 303
    assert response.headers["location"] == "/admin/llm?saved=1"
    text = env_file.read_text(encoding="utf-8")
    assert "# 这段注释必须留下" in text
    assert "LLM_MODE=auto" in text
    assert "qwen3.8-27b" in text
    assert (tmp_path / "backup").exists()


async def test_blank_row_is_skipped_not_rejected(admin_client, monkeypatch, tmp_path) -> None:
    """「加了一行但什么都没填」是正常操作（点了加号还没写），必须当空行跳过。"""
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_MODE=live\n", encoding="utf-8")
    monkeypatch.setattr("service.config_admin.ENV_PATH", env_file)
    monkeypatch.setattr("service.config_admin.BACKUP_DIR", tmp_path / "backup")

    async def _noop_reload():
        return None

    monkeypatch.setattr("web.routes.reload_container", _noop_reload)

    await admin_client.post("/admin/login", data={"password": PASSWORD})
    response = await admin_client.post(
        "/admin/llm",
        data={"llm_mode": "auto", "name": [""], "model": [""], "api_base": [""], "api_key": [""]},
        follow_redirects=False,
    )

    assert response.status_code == 303
    text = env_file.read_text(encoding="utf-8")
    assert "LLM_MODE=auto" in text
    assert "LLM_PROVIDERS=" in text


async def test_bad_api_base_rejected_without_writing(admin_client, monkeypatch, tmp_path) -> None:
    env_file = tmp_path / ".env"
    original = "LLM_MODE=live\n"
    env_file.write_text(original, encoding="utf-8")
    monkeypatch.setattr("service.config_admin.ENV_PATH", env_file)

    await admin_client.post("/admin/login", data={"password": PASSWORD})
    response = await admin_client.post(
        "/admin/llm",
        data={"llm_mode": "auto", "name": ["a"], "model": ["qwen"], "api_base": ["h:11434/v1"], "api_key": [""]},
    )

    assert response.status_code == 200
    assert "http://" in response.text
    assert env_file.read_text(encoding="utf-8") == original  # 校验失败一个字都不写


async def test_bad_llm_mode_rejected(admin_client, monkeypatch, tmp_path) -> None:
    monkeypatch.setattr("service.config_admin.ENV_PATH", tmp_path / ".env")
    (tmp_path / ".env").write_text("LLM_MODE=live\n", encoding="utf-8")

    await admin_client.post("/admin/login", data={"password": PASSWORD})
    response = await admin_client.post(
        "/admin/llm",
        data={"llm_mode": "turbo", "model": ["qwen"], "name": ["a"], "api_base": [""], "api_key": [""]},
    )
    assert response.status_code == 200
    assert "auto / live / off / local" in response.text
