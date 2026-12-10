"""配置台新页面：预演 → 确认 → 生效。

重点不是"页面能不能打开"，而是三件事：

1. **预演不写盘**、确认才写盘；
2. **停用的供应商真的不进调用链**（不是只在页面上画个灰点）；
3. 保存后**有审计、有生效凭证**。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from model.config_audit import ConfigAudit
from service import config_admin, config_service

#: 测试用自己的口令，不读仓库里那份（也不依赖别的测试文件的常量）
PASSWORD = "test-admin-pass-1234"

TOKEN_RE = re.compile(r'name="pending_token" value="([^"]+)"')


@pytest.fixture
def env_file(monkeypatch, tmp_path: Path) -> Path:
    path = tmp_path / ".env"
    path.write_text("# 这段注释必须留下\nLLM_MODE=auto\n", encoding="utf-8")
    monkeypatch.setattr(config_admin, "ENV_PATH", path)
    monkeypatch.setattr(config_admin, "BACKUP_DIR", tmp_path / "backup")
    return path


@pytest.fixture
async def admin_client(app, container, monkeypatch):
    container.settings.admin_password = PASSWORD

    async def _fake_reload():
        # 不重建真实容器：测试里的 .env 是临时文件，重建会读到仓库里那份
        return container

    monkeypatch.setattr("web.routes.reload_container", _fake_reload)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        await client.post("/admin/login", data={"password": PASSWORD})
        yield client


def _token(html: str) -> str:
    found = TOKEN_RE.search(html)
    assert found, "确认页里没有 pending_token"
    return found.group(1)


# --------------------------------------------------------------------------- #
# 页面可达性
# --------------------------------------------------------------------------- #
async def test_models_page_renders_status_bar(admin_client) -> None:
    response = await admin_client.get("/admin/models")
    assert response.status_code == 200
    assert "大模型配置" in response.text
    assert "statusbar" in response.text  # 状态带在
    # 规格：页面不提供「测试连接」按钮（探测改在保存后自动做）
    assert "测试</button>" not in response.text


async def test_legacy_llm_get_redirects(admin_client) -> None:
    response = await admin_client.get("/admin/llm", follow_redirects=False)
    assert response.status_code == 302
    assert response.headers["location"] == "/admin/models"


# --------------------------------------------------------------------------- #
# 两步保存
# --------------------------------------------------------------------------- #
async def test_preview_does_not_write_and_confirm_does(admin_client, container, env_file: Path) -> None:
    before = env_file.read_text(encoding="utf-8")

    preview = await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "auto",
            "name": ["学院"],
            "model": ["qwen3.8-27b"],
            "api_base": ["http://h:11434/v1"],
            "api_key": ["sk-test-key-123456"],
            "priority": ["1"],
            "enabled_0": ["false", "true"],
            "reason": "首次配置学院节点",
        },
    )
    assert preview.status_code == 200, preview.text
    assert "生效后会有这些变化" in preview.text
    assert "保存" in preview.text
    # 预演阶段一个字节都不许写
    assert env_file.read_text(encoding="utf-8") == before
    # 也不能把刚填的 Key 回显到 HTML 里
    assert "sk-test-key-123456" not in preview.text

    token = _token(preview.text)
    confirmed = await admin_client.post(
        "/admin/models", data={"pending_token": token}, follow_redirects=False
    )
    assert confirmed.status_code == 303
    assert confirmed.headers["location"] == "/admin/models?saved=1"

    text = env_file.read_text(encoding="utf-8")
    assert "# 这段注释必须留下" in text
    assert "qwen3.8-27b" in text
    assert "LLM_MODE=auto" in text

    async with container.session_factory() as session:
        audits = (await session.execute(select(ConfigAudit))).scalars().all()
    assert len(audits) == 1
    assert audits[0].section == "models"
    assert audits[0].reason == "首次配置学院节点"
    assert "LLM_PROVIDERS" in audits[0].keys


async def test_preview_token_is_single_use(admin_client, env_file: Path) -> None:
    preview = await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "auto",
            "name": ["甲"],
            "model": ["qwen1"],
            "api_base": ["http://h:11434/v1"],
            "api_key": ["sk-abcdefgh12345678"],
            "priority": ["1"],
            "reason": "配置甲",
        },
    )
    token = _token(preview.text)
    first = await admin_client.post("/admin/models", data={"pending_token": token}, follow_redirects=False)
    assert first.status_code == 303
    second = await admin_client.post("/admin/models", data={"pending_token": token}, follow_redirects=False)
    # 令牌只能用一次：第二次回页面并提示过期
    assert second.status_code == 303
    assert "error=" in second.headers["location"]


async def test_disabled_provider_not_in_chain(admin_client, container, env_file: Path) -> None:
    """停用 = 不参与调用，但参数仍然留在配置里。"""
    preview = await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "auto",
            "name": ["主", "备"],
            "model": ["qwen-main", "qwen-backup"],
            "api_base": ["http://a:1/v1", "http://b:1/v1"],
            "api_key": ["sk-main-key-123456", "sk-backup-key-123456"],
            "priority": ["1", "2"],
            "enabled_0": ["false", "true"],
            "enabled_1": ["false"],  # 第二个不勾 = 停用
            "reason": "备用先停掉",
        },
    )
    assert "生效后会有这些变化" in preview.text
    assert "停用" in preview.text or "off" in preview.text

    await admin_client.post("/admin/models", data={"pending_token": _token(preview.text)})
    text = env_file.read_text(encoding="utf-8")
    assert "qwen-backup" in text, "停用不是删除，参数要留着"
    assert '"enabled":false' in text.replace(" ", "")

    # 真正生效的链里只剩主供应商
    from config.settings import Settings

    raw = text.split("LLM_PROVIDERS=", 1)[1].splitlines()[0].strip()
    probe = container.settings.model_copy(update={"llm_providers": raw})
    assert [item["name"] for item in probe.llm_provider_chain] == ["主"]


async def test_duplicate_provider_rejected(admin_client, env_file: Path) -> None:
    before = env_file.read_text(encoding="utf-8")
    response = await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "auto",
            "name": ["甲", "乙"],
            "model": ["qwen1", "qwen1"],
            "api_base": ["http://a:1/v1", "http://a:1/v1"],
            "api_key": ["", ""],
            "priority": ["1", "2"],
            "reason": "重复测试",
        },
    )
    assert response.status_code == 200
    assert "重复" in response.text
    assert env_file.read_text(encoding="utf-8") == before


async def test_all_disabled_rejected(admin_client) -> None:
    response = await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "auto",
            "name": ["甲"],
            "model": ["qwen1"],
            "api_base": ["http://a:1/v1"],
            "priority": ["1"],
            "enabled_0": ["false"],
            "reason": "全停用测试",
        },
    )
    assert "至少要启用一个供应商" in response.text


async def test_reason_required(admin_client, env_file: Path) -> None:
    response = await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "live",
            "name": ["甲"],
            "model": ["qwen1"],
            "api_base": ["http://a:1/v1"],
            "priority": ["1"],
            "reason": "",
        },
    )
    assert response.status_code == 200
    assert "改动原因" in response.text
    assert "LLM_MODE=live" not in env_file.read_text(encoding="utf-8")


async def test_no_change_rejected(admin_client, env_file: Path) -> None:
    """原样再存一次 = 没有变化，不许写盘、不许记审计。"""
    env_file.write_text(
        'LLM_MODE=auto\nLLM_PROVIDERS=[{"name":"甲","model":"qwen1","api_base":"http://a:1/v1",'
        '"enabled":true,"priority":1}]\n',
        encoding="utf-8",
    )
    before = env_file.read_text(encoding="utf-8")
    response = await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "auto",
            "name": ["甲"],
            "model": ["qwen1"],
            "api_base": ["http://a:1/v1"],
            "priority": ["1"],
            "enabled_0": ["false", "true"],
            "reason": "什么都没改",
        },
    )
    assert "没有变化" in response.text
    assert env_file.read_text(encoding="utf-8") == before


async def test_probe_skipped_when_llm_off(admin_client, monkeypatch) -> None:
    """llm_mode=off 时不去打外部接口（测试环境不能因为保存而联网）。"""
    from service import llm_probe

    called = {"n": 0}

    async def _boom(*_a, **_k):
        called["n"] += 1
        raise AssertionError("off 模式不应该探测")

    monkeypatch.setattr(llm_probe, "probe_and_record", _boom)
    await admin_client.post(
        "/admin/models",
        data={
            "llm_mode": "off",
            "name": ["甲"],
            "model": ["qwen1"],
            "api_base": ["http://a:1/v1"],
            "priority": ["1"],
            "reason": "关掉模型",
        },
    )
    assert called["n"] == 0


# --------------------------------------------------------------------------- #
# JSON 接口：和页面走同一条写路径
# --------------------------------------------------------------------------- #
async def test_api_put_providers_writes_and_audits(admin_client, env_file: Path, container) -> None:
    """脚本通过接口写配置，也必须留审计。

    修复前：``PUT /admin/api/providers`` 直接调 ``config_admin.write_env``——
    文件改了、审计没有、冲突也没检测，等于绕过整个配置台。
    """
    payload = {
        "llm_mode": "auto",
        "items": [
            {
                "name": "甲",
                "model": "openai/qwen1",
                "api_base": "http://a.example:1/v1",
                "api_key": "sk-abcdef",
                "enabled": True,
                "priority": 1,
            }
        ],
    }
    response = await admin_client.put("/admin/api/providers", json=payload)
    assert response.status_code == 200, response.text
    assert response.json()["ok"] is True
    assert "LLM_PROVIDERS" in env_file.read_text(encoding="utf-8")

    async with container.session_factory() as session:
        rows = await config_service.recent_audits(session, limit=5, section="models")
    assert rows, "接口写入也要留审计"
    assert rows[0].action == "save"
    assert rows[0].reason, "审计必须有说得清的改动原因"


async def test_api_backfill_keeps_disabled_provider_key(admin_client, env_file: Path) -> None:
    """传回来的掩码要按「含停用项」的原始列表回填，否则停用那家的 Key 会被洗成空。"""
    env_file.write_text(
        "LLM_MODE=auto\n"
        'LLM_PROVIDERS=[{"name":"在用","model":"openai/a","api_base":"http://a:1/v1","api_key":"sk-live","enabled":true,"priority":1},'
        '{"name":"备用","model":"openai/b","api_base":"http://b:1/v1","api_key":"sk-spare","enabled":false,"priority":2}]\n',
        encoding="utf-8",
    )
    payload = {
        "items": [
            # priority 从 1 改成 5：制造一处真改动，好让保存真的发生
            {"name": "在用", "model": "openai/a", "api_base": "http://a:1/v1", "api_key": "sk-li***", "enabled": True, "priority": 5},
            {"name": "备用", "model": "openai/b", "api_base": "http://b:1/v1", "api_key": "sk-sp***", "enabled": False, "priority": 2},
        ]
    }
    response = await admin_client.put("/admin/api/providers", json=payload)
    assert response.status_code == 200, response.text

    text = env_file.read_text(encoding="utf-8")
    assert "sk-spare" in text, "停用供应商的 Key 被回填逻辑洗掉了"
    assert "sk-live" in text


async def test_api_has_provider_test_endpoint(admin_client) -> None:
    """保存前测试单个供应商：空 payload 应返回 400，而不是把请求发到外部。"""
    response = await admin_client.post("/admin/api/providers/test", json={})
    assert response.status_code == 400


async def test_api_env_masks_values_that_contain_secrets(admin_client, env_file: Path) -> None:
    """``LLM_PROVIDERS`` / ``DATABASE_URL`` 名字里没有敏感词，值里全是密钥。

    只按「键名含 SECRET/KEY/TOKEN」判断会把这两项原文吐出去——等于把全部
    供应商 Key 和数据库密码一起交出去。
    """
    env_file.write_text(
        'LLM_PROVIDERS=[{"name":"x","model":"openai/m","api_base":"http://a:1/v1","api_key":"sk-verysecret"}]\n'
        "DATABASE_URL=postgresql+asyncpg://user:hunter2@10.0.0.1:5432/db\n",
        encoding="utf-8",
    )
    response = await admin_client.get("/admin/api/env?keys=LLM_PROVIDERS,DATABASE_URL")
    assert response.status_code == 200
    body = response.text
    assert "sk-verysecret" not in body, "供应商 Key 被明文返回了"
    assert "hunter2" not in body, "数据库密码被明文返回了"
