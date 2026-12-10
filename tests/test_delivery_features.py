"""交付新增能力：渠道身份、email-only、公司覆盖层、岗位编辑、配置 API。"""

from __future__ import annotations

from pathlib import Path

import pytest

from config.settings import Settings
from service.config_admin import ConfigError, SupervisorDraft, validate_supervisor


def test_dingtalk_user_id_is_not_validated_as_feishu_open_id() -> None:
    """钉钉 userId 是纯数字/工号，不能套用 ou_ 规则。"""
    item = validate_supervisor(
        SupervisorDraft(name="张伟", dingtalk_user_id="4146441703955694"),
        department="技术部",
        channel="dingtalk",
    )
    assert item.dingtalk_user_id == "4146441703955694"
    assert item.feishu_open_id == ""


def test_feishu_open_id_still_checked_when_feishu_channel() -> None:
    with pytest.raises(ConfigError):
        validate_supervisor(
            SupervisorDraft(name="张伟", feishu_open_id="4146441703955694"),
            department="技术部",
            channel="feishu",
        )


def test_both_platform_ids_are_kept_separately() -> None:
    item = validate_supervisor(
        SupervisorDraft(
            name="张伟",
            feishu_open_id="ou_abc",
            dingtalk_user_id="10086",
            feishu_chat_id="oc_group",
            dingtalk_chat_id="cid_group",
        ),
        department="技术部",
        channel="dingtalk",
    )
    assert item.feishu_open_id == "ou_abc"
    assert item.dingtalk_user_id == "10086"
    assert item.feishu_chat_id == "oc_group"
    assert item.dingtalk_chat_id == "cid_group"


def test_email_only_settings_have_no_im_identity() -> None:
    settings = Settings(_env_file=None, im_channel="email", hr_mailbox="hr@example.com")
    assert settings.im_enabled is False
    assert settings.hr_im_user_id == ""
    assert settings.chat_channel == "email"
    assert settings.default_chat_id == ""


def test_mail_domain_allowlist_matches_subdomains() -> None:
    settings = Settings(
        _env_file=None,
        mail_allowed_domains="corp.example.com, other.com",
    )
    assert settings.email_domain_allowed("zhang@corp.example.com")
    assert settings.email_domain_allowed("zhang@hr.corp.example.com")
    assert settings.email_domain_allowed("zhang@other.com")
    assert not settings.email_domain_allowed("zhang@gmail.com")


async def test_email_only_doctor_does_not_require_im_credentials() -> None:
    from service import config_doctor

    settings = Settings(
        _env_file=None,
        im_channel="email",
        mail_mode="live",
        hr_mailbox="hr@example.com",
        smtp_host="smtp.example.com",
        smtp_user="hr@example.com",
        smtp_password="secret",
        imap_inbox="INBOX",
    )
    checks = await config_doctor.run_checks(settings, with_db=False)
    im_checks = {c.key: c for c in checks}
    assert im_checks["im_cred"].level == "ok"
    assert "纯邮件" in im_checks["im_cred"].detail


def test_company_overlay_overrides_positions_yaml(tmp_path: Path) -> None:
    from service import config_admin

    config_path = tmp_path / "positions.yaml"
    config_path.write_text(
        "company:\n  name: 旧公司\n  hr_name: 旧HR\n"
        "mailbox:\n  address: old@example.com\n"
        "departments: []\n",
        encoding="utf-8",
    )
    config_admin.write_company_overlay(
        {
            "company": {"name": "新公司", "hr_name": "新HR", "hr_title": "招聘", "hr_contact": ""},
            "mailbox": {
                "address": "new@example.com",
                "sender_name": "新HR",
                "interview_location": "会议室",
                "meeting_link": "",
                "reply_token_domain": "example.com",
            },
        },
        config_path=config_path,
    )
    loaded = Settings(_env_file=None, config_path=config_path).load_company_config()
    assert loaded.company.name == "新公司"
    assert loaded.mailbox.address == "new@example.com"


@pytest.fixture
def overlay_dirs(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    from service import config_admin

    drafts = tmp_path / "departments.d"
    positions = tmp_path / "positions.d"
    monkeypatch.setattr(config_admin, "default_draft_dir", lambda *_a, **_k: drafts)
    monkeypatch.setattr(config_admin, "default_positions_dir", lambda *_a, **_k: positions)
    return drafts, positions


async def test_org_new_route_creates_department_draft(config_console, overlay_dirs) -> None:
    drafts, _ = overlay_dirs
    response = await config_console.post(
        "/admin/org/new",
        data={
            "dept_name": "测试部",
            "sup_name": "测试主管",
            "sup_title": "测试总",
            "sup_email": "test@example.com",
            "sup_dingtalk_id": "10086",
            "sup_dingtalk_group": "cid_test",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    files = list(drafts.glob("*.yaml"))
    assert files, "新增部门应写入 departments.d 草稿"
    assert "dingtalk_user_id" in files[0].read_text(encoding="utf-8")


async def test_positions_route_updates_screening(config_console, overlay_dirs) -> None:
    _, positions = overlay_dirs
    response = await config_console.post(
        "/admin/positions",
        data={
            "code": "backend_senior",
            "title": "高级后端工程师",
            "department": "技术部",
            "headcount": "2",
            "keywords": "后端,Python",
            "threshold": "70",
            "description": "",
            "screening_json": '{"hard_conditions": [], "weighted": [], "semantic_weight": 0, "always_pass_names": []}',
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    files = list(positions.glob("*.yaml"))
    assert files
    assert "threshold: 70" in files[0].read_text(encoding="utf-8")


async def test_company_page_saves_overlay(config_console, tmp_path: Path, monkeypatch) -> None:
    from service import config_admin

    target = tmp_path / "company.d"
    monkeypatch.setattr(config_admin, "default_company_dir", lambda *_a, **_k: target)
    response = await config_console.post(
        "/admin/company",
        data={
            "company_name": "配置台公司",
            "hr_name": "HR",
            "hr_title": "招聘",
            "hr_contact": "",
            "mailbox_address": "hr@example.com",
            "sender_name": "HR",
            "interview_location": "会议室",
            "meeting_link": "",
            "reply_token_domain": "example.com",
            "schedule_cron": "0 9 * * *",
            "schedule_timezone": "Asia/Shanghai",
            "lookback_hours": "24",
            "max_resumes_per_cycle": "500",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303, response.text
    assert (target / "company.yaml").exists()


async def test_setup_wizard_renders(config_console) -> None:
    body = (await config_console.get("/admin/setup")).text
    assert "安装向导" in body
    assert "去配置" in body


async def test_config_api_read_and_preview(config_console, config_env: Path) -> None:
    read = await config_console.get("/admin/api/config/email")
    assert read.status_code == 200, read.text
    keys = {item["key"] for item in read.json()["items"]}
    assert "MAIL_ALLOWED_DOMAINS" in keys
    # 密钥只给状态/掩码
    mail_key = next(item for item in read.json()["items"] if item["key"] == "RESEND_API_KEY")
    assert mail_key["secret"] is True

    preview = await config_console.put(
        "/admin/api/config/email",
        json={"values": {"MAIL_ALLOWED_DOMAINS": "corp.example.com"}, "confirm": False},
    )
    assert preview.status_code == 200, preview.text
    assert preview.json()["preview"]
    assert preview.json()["changed"] is False

    saved = await config_console.put(
        "/admin/api/config/email",
        json={
            "values": {"MAIL_ALLOWED_DOMAINS": "corp.example.com"},
            "confirm": True,
            "base_rev": preview.json()["base_rev"],
        },
    )
    assert saved.status_code == 200, saved.text
    assert saved.json()["changed"] is True
    assert "MAIL_ALLOWED_DOMAINS=corp.example.com" in config_env.read_text(encoding="utf-8")


async def test_org_company_positions_api_read(config_console) -> None:
    org = await config_console.get("/admin/api/org")
    assert org.status_code == 200
    assert org.json()["departments"]

    company = await config_console.get("/admin/api/company")
    assert company.status_code == 200
    assert company.json()["company"]["name"]

    positions = await config_console.get("/admin/api/positions")
    assert positions.status_code == 200
    assert positions.json()["items"]


async def test_org_api_preview_accepts_dingtalk_id(config_console) -> None:
    response = await config_console.put(
        "/admin/api/org/技术部",
        json={
            "name": "张伟",
            "dingtalk_user_id": "10086",
            "confirm": False,
        },
    )
    assert response.status_code == 200, response.text
    assert response.json()["preview"]


async def test_repository_sync_keeps_dingtalk_identity(container) -> None:
    from sqlalchemy import select

    from model.position import Position
    from model.supervisor import Supervisor
    from repository.position import PositionRepository
    from schema.config import (
        CompanyConfig,
        DepartmentConfig,
        PositionConfig,
        SupervisorConfig,
    )

    config = CompanyConfig(
        departments=[
            DepartmentConfig(
                name="钉钉部",
                supervisor=SupervisorConfig(
                    name="钉钉主管",
                    title="主管",
                    dingtalk_user_id="123456",
                    dingtalk_chat_id="cid_dept_group",
                    email="ding@example.com",
                ),
                positions=[PositionConfig(code="dd_role", title="钉钉岗")],
            )
        ]
    )
    async with container.session_factory() as session:
        stats = await PositionRepository(session).sync_from_config(config, channel="dingtalk")
        await session.commit()
        supervisor = (
            await session.execute(select(Supervisor).where(Supervisor.code == "钉钉部"))
        ).scalars().one()
        position = (
            await session.execute(select(Position).where(Position.code == "dd_role"))
        ).scalars().one()
    assert stats["supervisors_created"] == 1
    assert supervisor.dingtalk_user_id == "123456"
    assert supervisor.dingtalk_chat_id == "cid_dept_group"
    assert position.supervisor_dingtalk_id == "123456"
    assert position.supervisor_open_id == "123456"


async def test_preset_department_group_is_used_when_no_binding(
    services, session, container, settings
) -> None:
    from sqlalchemy import select

    from model.position import Position
    from model.supervisor import Supervisor
    from repository.position import PositionRepository

    await PositionRepository(session).sync_from_config(
        container.company_config, channel="dingtalk"
    )
    supervisor = (
        await session.execute(select(Supervisor).where(Supervisor.code == "技术部"))
    ).scalars().one()
    supervisor.chat_id = ""
    supervisor.dingtalk_chat_id = "cid_tech_preset"
    await session.commit()
    position = (
        await session.execute(select(Position).where(Position.code == "backend_senior"))
    ).scalars().one()
    settings.im_channel = "dingtalk"
    chat = await services.notification._bound_chat_id(position)
    assert chat == "cid_tech_preset"
