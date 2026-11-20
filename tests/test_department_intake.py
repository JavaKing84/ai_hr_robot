"""新增部门：解析、草稿、确认、配置合并与飞书回执。"""

from __future__ import annotations

import shutil
import uuid
from pathlib import Path

import pytest
import yaml

from sqlalchemy import select

from client.feishu import FeishuSendResult
from model.supervisor import Supervisor
from schema.config import DepartmentConfig, PositionConfig
from schema.message import InboundMessage
from service import department_intake
from service.department_intake import DepartmentIntakeService
from core.timeparse import now_utc_naive


TEXT = (
    "新增部门：市场部\n"
    "主管：王芳\n"
    "岗位：市场运营专员，招 1 人\n"
    "要求：本科以上，3 年市场运营经验，会活动策划、渠道投放、数据分析"
)

# 测试配置里已经有市场部，集成用例换一个不存在的部门，才能真正走创建流程。
NEW_TEXT = (
    "新增部门：设计部\n"
    "主管：赵敏\n"
    "岗位：视觉设计师，招 1 人\n"
    "要求：本科以上，3 年设计经验，会 Figma、品牌视觉、设计规范"
)


def _ok() -> FeishuSendResult:
    return FeishuSendResult(ok=True, mode="mock", message_id=f"mock-{uuid.uuid4().hex[:8]}")


def _inbound(sender: str, text: str, thread: str) -> InboundMessage:
    return InboundMessage(
        channel="feishu",
        sender_id=sender,
        text=text,
        thread_id=thread,
        message_id=f"m-{sender}-{abs(hash(text))}",
        received_at=now_utc_naive(),
    )


async def test_parse_stage_commit(settings, monkeypatch, tmp_path: Path) -> None:
    monkeypatch.setattr(department_intake, "DEPT_DRAFT_DIR", tmp_path / "departments.d")
    intake = DepartmentIntakeService(settings=settings, llm=None)

    draft = await intake.parse(TEXT)
    assert draft.name == "市场部"
    assert draft.supervisor_name == "王芳"
    assert draft.position.department == "市场部"
    assert "市场" in draft.position.title

    path = intake.stage(draft)
    assert path.is_file()
    loaded = intake.load_staged(draft.code)
    assert loaded is not None and loaded.name == "市场部"

    formal = intake.commit(draft)
    assert formal.is_file()
    assert not path.exists()
    payload = yaml.safe_load(formal.read_text(encoding="utf-8"))
    department = DepartmentConfig.model_validate(payload)
    assert department.name == "市场部"
    assert department.supervisor.name == "王芳"
    assert department.positions[0].department == "市场部"


def test_merge_draft_departments(tmp_path: Path) -> None:
    from config.settings import _merge_draft_departments
    from schema.config import CompanyConfig, SupervisorConfig

    existing = DepartmentConfig(
        name="技术部",
        supervisor=SupervisorConfig(name="张伟", title="张总"),
        positions=[PositionConfig(code="backend", title="后端")],
    )
    config = CompanyConfig(departments=[existing])

    draft = {
        "name": "市场部",
        "supervisor": {"name": "王芳", "title": "王芳"},
        "positions": [{"code": "marketing", "title": "市场运营", "department": "市场部"}],
    }
    (tmp_path / "market.yaml").write_text(yaml.safe_dump(draft, allow_unicode=True), encoding="utf-8")
    # 坏文件不应影响其他草稿
    (tmp_path / "broken.yaml").write_text("name: [", encoding="utf-8")

    _merge_draft_departments(config, tmp_path)

    names = [d.name for d in config.departments]
    assert names == ["技术部", "市场部"]
    assert config.departments[1].positions[0].department == "市场部"

    # 再并一次不会重复
    _merge_draft_departments(config, tmp_path)
    assert [d.name for d in config.departments] == ["技术部", "市场部"]


@pytest.mark.asyncio
async def test_feishu_new_department_then_hr_confirm(
    services, settings, monkeypatch, tmp_path: Path
) -> None:
    # 让配置读取和草稿写入都落在临时目录，避免污染仓库。
    config_copy = tmp_path / "positions.yaml"
    shutil.copy(settings.config_path, config_copy)
    settings.config_path = config_copy
    settings.hr_feishu_open_id = "ou_hr"
    monkeypatch.setattr(department_intake, "DEPT_DRAFT_DIR", tmp_path / "departments.d")

    sent: list[tuple[str, str]] = []

    async def fake_text(chat_id: str, text: str) -> FeishuSendResult:
        sent.append((chat_id, text))
        return _ok()

    monkeypatch.setattr(services.notification.feishu, "push_text_to_chat", fake_text)
    monkeypatch.setattr(services.notification.feishu, "push_text", fake_text)

    staged = await services.feedback.handle(_inbound("ou_zhao", NEW_TEXT, "oc_design"))
    assert staged.action == "department_intake_staged"

    confirmed = await services.feedback.handle(_inbound("ou_hr", "确认部门", "oc_hr"))
    assert confirmed.action == "department_created"

    config = settings.load_company_config()
    assert any(d.name == "设计部" for d in config.departments)

    row = (
        await services.session.execute(select(Supervisor).where(Supervisor.code == "设计部"))
    ).scalars().first()
    assert row is not None
    assert row.chat_id == "oc_design"
    assert row.bound_open_id == "ou_zhao"

    # 确认回执发到了新部门群，而不是只回 HR
    assert any(chat == "oc_design" and "设计部已创建" in text for chat, text in sent)
