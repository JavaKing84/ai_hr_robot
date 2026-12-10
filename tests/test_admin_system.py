"""系统参数页 ``/admin/system``：白名单、范围校验、后果确认、两步保存、审计。

这一页改的都是「一个开关就改变对外行为」的项（给不给候选人直接发信、绑定要不要
HR 确认、语义分是否真的参与淘汰）。所以用例重点不是"能存进去"，而是四件事：

1. **不该改的键写不进去**（``DATABASE_URL`` 塞进表单也只是被丢掉）；
2. **写坏的值得被拦在写盘之前**（越界、非数字），文件字节级不变；
3. **高危改动必须勾「我知道后果」**，勾了才进预演；
4. **预演不落盘、确认才落盘，并且留下审计**。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from core.deps import get_container
from factory.app import create_app
from model.config_audit import ConfigAudit
from service import config_admin, config_service, config_validate

#: 配置台口令。测试自己造一个，不依赖仓库里 ``.env`` 的 ``ADMIN_PASSWORD``。
PASSWORD = "sys-page-test-pass"

#: 预置内容刻意跟 Settings 的默认值不同：如果哪天预演退化成"跟内存比"，
#: 这两项会让「没有变化」的用例当场失败，而不是静默通过。
ENV_SEED = (
    "INTERVIEW_NOTICE_REQUIRE_CONFIRM=true\n"
    "SUPERVISOR_BINDING_REQUIRE_HR_CONFIRM=true\n"
    "SEMANTIC_SHADOW=true\n"
    "BATCH_REJECT_CONFIRM_THRESHOLD=10\n"
    "INTERVIEW_CONFIRM_TIMEOUT_HOURS=12\n"
    "FOLLOWUP_POLL_MINUTES=5\n"
    "OUTBOUND_MAX_RETRY=2\n"
)

TOKEN_RE = re.compile(r'name="pending_token" value="([^"]+)"')


@pytest.fixture
def env_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """临时 ``.env``：配置台读写它，绝不碰仓库里那份（那是真密钥）。

    同时把备份目录指到 tmp —— 顺手验证"保存会留备份"，又不往 ``var/`` 里堆。
    """
    path = tmp_path / ".env"
    path.write_text(ENV_SEED, encoding="utf-8")
    monkeypatch.setattr(config_admin, "ENV_PATH", path)
    monkeypatch.setattr(config_admin, "BACKUP_DIR", tmp_path / "backup" / "env")
    return path


@pytest.fixture
async def sys_client(container, env_file: Path):
    """已登录的配置台客户端。

    口令直接写在容器的 settings 上：``is_configured`` / ``check_password`` 读的就是它。
    """
    from web import routes as web_routes

    container.settings.admin_password = PASSWORD
    # 状态带有 30 秒进程内缓存，用例之间会互相串味
    web_routes._STATUS_CACHE.clear()

    app = create_app(container.settings, container=container)
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.post("/admin/login", data={"password": PASSWORD})
        assert response.status_code == 303, "夹具自检：登录没成功"
        yield client

    # 确认保存会重建容器（真重建，不是打桩）：把换上去的那个也关掉，
    # 否则它的 engine 会挂在事件循环上一直到用例结束。
    current = get_container()
    if current is not container:
        await current.aclose()


def _current_form(settings) -> dict[str, object]:
    """按「磁盘上的当前值」拼一份原样表单。"""
    live = config_service.disk_settings(settings)
    data: dict[str, object] = {}
    for item in config_validate.SYSTEM_FIELDS:
        text = config_validate.current_text(item, live)
        if item.kind == "bool":
            # 模板的写法：hidden 先发 false，勾选后再发 true，取最后一个
            data[item.key] = ["false", "true"] if text == "true" else ["false"]
        else:
            data[item.key] = text
    return data


def _token(html: str) -> str:
    found = TOKEN_RE.search(html)
    assert found, "确认页里没有 pending_token"
    return found.group(1)


async def test_system_page_renders_fields_and_status_bar(sys_client) -> None:
    response = await sys_client.get("/admin/system")
    assert response.status_code == 200
    body = response.text
    # 七个开关都在页面上
    for item in config_validate.SYSTEM_FIELDS:
        assert item.label in body, f"字段「{item.label}」没有渲染出来"
    # 顶部状态带（三项灯 + 生效徽标），且没有单独的概览页
    assert "飞书/钉钉" in body and "邮箱" in body and "模型" in body
    assert "生效" in body


async def test_system_save_requires_reason(sys_client, env_file: Path) -> None:
    before = env_file.read_text(encoding="utf-8")
    data = _current_form(get_container().settings)
    data.update({"FOLLOWUP_POLL_MINUTES": "7", "reason": "太吵了"[:2]})

    response = await sys_client.post("/admin/system", data=data)
    assert response.status_code == 200
    assert "请填写改动原因" in response.text
    assert env_file.read_text(encoding="utf-8") == before, "校验没过就不许动文件"


async def test_system_save_rejects_out_of_range(sys_client, env_file: Path) -> None:
    before = env_file.read_text(encoding="utf-8")
    data = _current_form(get_container().settings)
    data.update({"OUTBOUND_MAX_RETRY": "99", "reason": "调大重试次数"})

    response = await sys_client.post("/admin/system", data=data)
    assert response.status_code == 200
    assert "不能大于 10" in response.text
    assert env_file.read_text(encoding="utf-8") == before


async def test_system_save_rejects_non_number(sys_client, env_file: Path) -> None:
    before = env_file.read_text(encoding="utf-8")
    data = _current_form(get_container().settings)
    data.update({"BATCH_REJECT_CONFIRM_THRESHOLD": "十", "reason": "手滑写成中文"})

    response = await sys_client.post("/admin/system", data=data)
    assert "得填整数" in response.text
    assert env_file.read_text(encoding="utf-8") == before


async def test_risk_field_needs_ack_before_preview(sys_client, env_file: Path) -> None:
    """关掉「面试通知需主管确认」= 群里一句话就能给真人发信，不勾确认不许走。"""
    before = env_file.read_text(encoding="utf-8")
    data = _current_form(get_container().settings)
    data.update(
        {
            "INTERVIEW_NOTICE_REQUIRE_CONFIRM": ["false"],
            "reason": "主管要求当天直发",
        }
    )

    blocked = await sys_client.post("/admin/system", data=data)
    assert blocked.status_code == 200
    assert "我知道后果" in blocked.text
    assert "面试通知需主管确认后才发" in blocked.text
    assert env_file.read_text(encoding="utf-8") == before

    data["ack_INTERVIEW_NOTICE_REQUIRE_CONFIRM"] = ["1"]
    preview = await sys_client.post("/admin/system", data=data)
    assert preview.status_code == 200
    assert "面试通知需主管确认后才发" in preview.text
    assert "变为" in preview.text or "→" in preview.text
    assert env_file.read_text(encoding="utf-8") == before, "预演不许落盘"
    token = _token(preview.text)

    confirmed = await sys_client.post(
        "/admin/system", data={"pending_token": token}, follow_redirects=False
    )
    assert confirmed.status_code == 303
    assert confirmed.headers["location"] == "/admin/system?saved=1"
    text = env_file.read_text(encoding="utf-8")
    assert "INTERVIEW_NOTICE_REQUIRE_CONFIRM=false" in text


async def test_saved_change_leaves_audit_and_takes_effect(sys_client, container, env_file: Path) -> None:
    """保存之后：审计留痕 + 新值真的进了内存里的 Settings（不只是文件）。"""
    data = _current_form(get_container().settings)
    data.update({"FOLLOWUP_POLL_MINUTES": "11", "reason": "把跟进间隔调稀一点"})

    preview = await sys_client.post("/admin/system", data=data)
    token = _token(preview.text)
    confirmed = await sys_client.post(
        "/admin/system", data={"pending_token": token}, follow_redirects=False
    )
    assert confirmed.status_code == 303

    live = get_container().settings
    assert live.followup_poll_minutes == 11, "保存成功但内存里还是旧值 = 假生效"

    async with container.session_factory() as session:
        rows = (
            await session.execute(
                select(ConfigAudit).where(ConfigAudit.section == "system").order_by(ConfigAudit.id)
            )
        ).scalars().all()
    assert len(rows) == 1
    assert rows[0].keys == ["FOLLOWUP_POLL_MINUTES"]
    assert rows[0].reason == "把跟进间隔调稀一点"
    assert rows[0].before_rev and rows[0].after_rev and rows[0].before_rev != rows[0].after_rev
    assert "11" in rows[0].detail


async def test_no_change_rejected(sys_client, env_file: Path) -> None:
    """原样再存一次 = 没有变化：不写盘、不记审计。"""
    before = env_file.read_text(encoding="utf-8")
    data = _current_form(get_container().settings)
    data["reason"] = "什么都没改"

    response = await sys_client.post("/admin/system", data=data)
    assert response.status_code == 200
    assert "没有变化" in response.text
    assert env_file.read_text(encoding="utf-8") == before


async def test_key_outside_whitelist_is_dropped(sys_client, container, env_file: Path) -> None:
    """表单里塞 ``DATABASE_URL`` 也写不进去——白名单是硬边界。"""
    data = _current_form(get_container().settings)
    data.update(
        {
            "FOLLOWUP_POLL_MINUTES": "9",
            "DATABASE_URL": "postgresql+asyncpg://evil@10.0.0.1:5432/nope",
            "ADMIN_PASSWORD": "hacked",
            "reason": "顺手改个无关配置试试",
        }
    )

    preview = await sys_client.post("/admin/system", data=data)
    assert "跟进任务间隔（分钟）" in preview.text, "合法的那一项应该进预演"
    assert "DATABASE_URL" not in preview.text and "evil" not in preview.text
    token = _token(preview.text)
    confirmed = await sys_client.post(
        "/admin/system", data={"pending_token": token}, follow_redirects=False
    )
    assert confirmed.status_code == 303

    text = env_file.read_text(encoding="utf-8")
    assert "FOLLOWUP_POLL_MINUTES=9" in text
    assert "evil" not in text and "hacked" not in text
    assert "DATABASE_URL" not in text
