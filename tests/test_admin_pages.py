"""配置台的两个业务页面：组织与主管、连接。

守三件事：

1. **保存要真的生效**：改完主管，``company_config`` 里就是新名字，岗位一个不少；
2. **写坏的输入不许落盘**：邮箱格式错、open_id 不像 ou_ 开头，一律回页面报错；
3. **密钥留空 = 不修改**：这是页面上最容易误伤的一条——留空被当成「清空」的话，
   一次手滑就把 SMTP 密码洗掉了。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient

from factory.app import create_app
from service import config_admin
from web import auth

PASSWORD = "test-org-pages-0a1b2c"
FIXTURE = Path(__file__).parent / "fixtures" / "positions.test.yaml"


@pytest.fixture(autouse=True)
def _clean_lock_state():
    auth._FAILS.clear()
    yield
    auth._FAILS.clear()


@pytest.fixture
def config_copy(tmp_path: Path) -> Path:
    target = tmp_path / "positions.yaml"
    shutil.copyfile(FIXTURE, target)
    return target


@pytest.fixture
def admin_settings(container, config_copy: Path):
    container.settings.admin_password = PASSWORD
    container.settings.admin_entry_token = ""
    # 草稿写在这个临时目录里，别污染仓库里的 tests/fixtures
    container.settings.config_path = config_copy
    return container.settings


@pytest.fixture
async def admin_client(admin_settings, container):
    app = create_app(admin_settings, container=container)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post("/admin/login", data={"password": PASSWORD})
        yield client


# --------------------------------------------------------------------------- #
# 组织与主管
# --------------------------------------------------------------------------- #
async def test_org_page_requires_login(admin_client) -> None:
    await admin_client.get("/admin/logout")
    response = await admin_client.get("/admin/org", follow_redirects=False)
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/login"


async def test_org_page_lists_departments(admin_client) -> None:
    response = await admin_client.get("/admin/org")
    assert response.status_code == 200
    body = response.text
    for name in ("技术部", "产品部", "市场部"):
        assert name in body
    assert "张伟" in body, "预置主管姓名应该显示出来"


async def test_org_save_changes_supervisor_and_keeps_positions(admin_client, container) -> None:
    response = await admin_client.post(
        "/admin/org",
        data={
            "dept": ["技术部", "产品部", "市场部"],
            "sup_name": ["李四", "李娜", "王强"],
            "sup_title": ["李总", "李总", "王总"],
            "sup_email": ["lisi@xingye-test.com", "lina@xingye-test.com", "wangqiang@xingye-test.com"],
            "sup_open_id": ["", "ou_mock_lina", "ou_mock_wangqiang"],
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/org?saved=1"

    tech = next(d for d in container.company_config.departments if d.name == "技术部")
    assert tech.supervisor.name == "李四"
    assert tech.supervisor.email == "lisi@xingye-test.com"
    assert tech.supervisor.feishu_open_id == ""
    assert len(tech.positions) == 3, "改主管不该动岗位"

    # 草稿文件真的写在配置旁边，且带标记
    draft_dir = config_admin.default_draft_dir(container.settings.config_path)
    assert draft_dir.is_dir()
    assert list(draft_dir.glob("*.yaml"))


async def test_org_save_rejects_bad_email_without_writing(admin_client, container) -> None:
    response = await admin_client.post(
        "/admin/org",
        data={
            "dept": ["技术部"],
            "sup_name": ["李四"],
            "sup_title": ["李总"],
            "sup_email": ["not-an-email"],
            "sup_open_id": [""],
        },
    )
    assert response.status_code == 200
    assert "邮箱格式不对" in response.text

    tech = next(d for d in container.company_config.departments if d.name == "技术部")
    assert tech.supervisor.name == "张伟", "校验失败时不能悄悄落盘"


async def test_org_save_rejects_unknown_department(admin_client) -> None:
    response = await admin_client.post(
        "/admin/org",
        data={"dept": ["不存在的部门"], "sup_name": ["李四"], "sup_title": [""], "sup_email": [""], "sup_open_id": [""]},
    )
    assert response.status_code == 200
    assert "已经不在配置里" in response.text


# --------------------------------------------------------------------------- #
# 连接
# --------------------------------------------------------------------------- #
async def test_conn_page_renders_keys(admin_client) -> None:
    response = await admin_client.get("/admin/conn")
    assert response.status_code == 200
    for key in ("IM_CHANNEL", "FEISHU_APP_ID", "DINGTALK_APP_KEY", "SMTP_HOST", "HR_MAILBOX"):
        assert key in response.text
    assert "测邮件通道" in response.text


async def test_conn_save_writes_env_and_keeps_blank_secret(
    admin_client, container, tmp_path: Path, monkeypatch
) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text(
        "SMTP_PASSWORD=original-secret\nMAIL_MODE=mock\nHR_MAILBOX=hr@xingye-test.com\n",
        encoding="utf-8",
    )
    monkeypatch.setattr(config_admin, "ENV_PATH", env_file)

    async def _noop(_container=None) -> None:
        return None

    async def _same_container():
        return container

    monkeypatch.setattr("web.routes.reload_container", _same_container)
    monkeypatch.setattr("service.config_state.record_loaded", _noop)

    preview = await admin_client.post(
        "/admin/conn",
        data={
            "MAIL_MODE": "live",
            "HR_MAILBOX": "hr@xingye-test.com",
            "SMTP_PASSWORD": "",  # 留空 = 不修改
            "SMTP_HOST": "smtp.163.com",
        },
        follow_redirects=False,
    )
    assert preview.status_code == 200
    import re

    found = re.search(r'name="pending_token" value="([^"]+)"', preview.text)
    assert found, "连接页应进入预演确认"
    response = await admin_client.post(
        "/admin/conn",
        data={"pending_token": found.group(1)},
        follow_redirects=False,
    )
    assert response.status_code == 303

    text = env_file.read_text(encoding="utf-8")
    assert "MAIL_MODE=live" in text
    assert "SMTP_HOST=smtp.163.com" in text
    assert "SMTP_PASSWORD=original-secret" in text, "留空不能把密钥洗掉"


async def test_conn_save_rejects_bad_mode(admin_client, tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("MAIL_MODE=mock\n", encoding="utf-8")
    monkeypatch.setattr(config_admin, "ENV_PATH", env_file)

    response = await admin_client.post("/admin/conn", data={"MAIL_MODE": "whatever"})
    assert response.status_code == 200
    assert "只能是" in response.text
    assert "MAIL_MODE=mock" in env_file.read_text(encoding="utf-8")


async def test_conn_save_rejects_bad_port(admin_client, tmp_path: Path, monkeypatch) -> None:
    env_file = tmp_path / ".env"
    env_file.write_text("SMTP_PORT=465\n", encoding="utf-8")
    monkeypatch.setattr(config_admin, "ENV_PATH", env_file)

    response = await admin_client.post("/admin/conn", data={"SMTP_PORT": "abc"})
    assert response.status_code == 200
    assert "要填数字" in response.text


async def test_conn_channel_is_locked_until_switch_enabled(
    admin_client, tmp_path: Path, monkeypatch
) -> None:
    """``ALLOW_IM_CHANNEL_SWITCH`` 关着时，渠道不许从页面上改。"""
    env_file = tmp_path / ".env"
    env_file.write_text("IM_CHANNEL=feishu\nALLOW_IM_CHANNEL_SWITCH=false\n", encoding="utf-8")
    monkeypatch.setattr(config_admin, "ENV_PATH", env_file)

    response = await admin_client.post(
        "/admin/conn",
        data={"IM_CHANNEL": "dingtalk"},
    )
    assert response.status_code == 200
    assert "渠道一栏锁着" in response.text
    assert "IM_CHANNEL=feishu" in env_file.read_text(encoding="utf-8")
