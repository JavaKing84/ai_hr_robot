"""Email-only：没有 IM 时不产生 IM 失败噪声，邮件通道独立完成分发。"""

from __future__ import annotations

from sqlalchemy import select

from model.candidate import CandidateStatus
from model.message import Message
from tests.test_feishu_routing import _seed


async def test_email_only_dispatch_uses_mail_and_no_im_records(
    services, session, container, settings
) -> None:
    settings.im_channel = "email"
    settings.mail_mode = "mock"
    settings.mail_provider = "smtp"
    position, candidate = await _seed(services, session, container, bind=False)

    results = await services.notification.dispatch_cycle(202611200900)
    assert results and results[0].ok is True

    await session.refresh(candidate)
    assert candidate.status == CandidateStatus.DISPATCHED

    messages = (
        await session.execute(
            select(Message).where(
                Message.channel == "email", Message.recipient == position.supervisor_email
            )
        )
    ).scalars().all()
    assert messages, "邮件分发应留下出站记录"
    assert all(message.channel == "email" for message in messages), (
        "纯邮件模式不应生成飞书/钉钉消息记录"
    )


async def test_email_only_unbound_does_not_emit_im_alert_event(
    services, session, container, settings
) -> None:
    from model.event import Event

    settings.im_channel = "email"
    settings.mail_mode = "mock"
    await _seed(services, session, container, bind=False)
    await services.notification.dispatch_cycle(202611200901)

    events = (
        await session.execute(
            select(Event).where(Event.action == "dispatch.supervisor_unbound")
        )
    ).scalars().all()
    assert events == [], "纯邮件模式不应把“主管未绑定 IM”写成失败事件"


async def test_alert_hr_falls_back_to_email(services, settings, monkeypatch) -> None:
    """没有 IM 身份时，HR 告警不能只写日志，必须发 HR 邮箱。"""
    from service.notification import NoticeResult

    settings.im_channel = "email"
    settings.hr_mailbox = "hr@example.com"
    settings.hr_dingtalk_user_id = ""

    calls: list[tuple[str, str]] = []

    async def fake_email(to: str, text: str, **kwargs) -> NoticeResult:
        calls.append((to, text))
        return NoticeResult(ok=True, message_id="mock-mail")

    monkeypatch.setattr(services.notification, "notify_supervisor_by_email", fake_email)
    result = await services.notification.alert_hr("发送失败，请处理")
    assert result.ok is True
    assert calls and calls[0][0] == "hr@example.com"
    assert "发送失败" in calls[0][1]


async def test_doctor_resend_inbound_does_not_require_imap_poll(settings) -> None:
    """Resend 收信不需要 IMAP 轮询；体检不能因此报「收不到回信」。"""
    from service.config_doctor import run_checks

    settings.im_channel = "email"
    settings.mail_inbound_provider = "resend"
    settings.inbound_poll_seconds = 0
    settings.mail_mode = "live"
    settings.resend_webhook_secret = "whsec_test"

    checks = await run_checks(settings, with_db=False)
    inbound = next(c for c in checks if c.key == "inbound")
    assert inbound.level == "ok"


async def test_doctor_warns_email_only_without_domain_whitelist(settings) -> None:
    """纯邮件模式只有邮件一个指令入口：没设白名单要提示风险。"""
    from service.config_doctor import run_checks

    settings.im_channel = "email"
    settings.mail_allowed_domains = ""
    checks = await run_checks(settings, with_db=False)
    check = next(c for c in checks if c.key == "mail_domains")
    assert check.level == "warn"

    settings.mail_allowed_domains = "example.com"
    checks = await run_checks(settings, with_db=False)
    check = next(c for c in checks if c.key == "mail_domains")
    assert check.level == "ok"
