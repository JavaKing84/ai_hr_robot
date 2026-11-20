"""退信识别与面试提醒窗口（G-05 / G-08）的纯函数测试。"""

from __future__ import annotations

from client.mailbox import InboundEmail
from service.inbound_email import _bounce_recipients, _is_bounce
from service.orchestrator import reminder_window_hours


def _email(**overrides) -> InboundEmail:
    values = dict(
        message_id="<bounce-1@mx>",
        subject="Undelivered Mail Returned to Sender",
        from_address="MAILER-DAEMON@mx.example.com",
        body_text="",
    )
    values.update(overrides)
    return InboundEmail(**values)


def test_detects_daemon_sender() -> None:
    assert _is_bounce(_email())


def test_detects_chinese_bounce_subject() -> None:
    assert _is_bounce(_email(from_address="hr@example.com", subject="退信：无法投递"))


def test_normal_candidate_reply_is_not_bounce() -> None:
    assert not _is_bounce(
        _email(
            from_address="candidate@example.com",
            subject="Re: 面试通知 | 示例科技",
            body_text="我确认参加。",
        )
    )


def test_extracts_final_recipient_and_skips_self() -> None:
    email = _email(
        body_text=(
            "Final-Recipient: rfc822; zhangming@example.com\n"
            "Original-Recipient: rfc822; old@example.com\n"
            "From: MAILER-DAEMON@mx.example.com\n"
        )
    )
    recipients = _bounce_recipients(email, own_address="hr@example.com")
    assert recipients == ["zhangming@example.com", "old@example.com"]


def test_reminder_windows() -> None:
    assert reminder_window_hours(24.0) == 24
    assert reminder_window_hours(23.2) == 24
    assert reminder_window_hours(1.0) == 1
    assert reminder_window_hours(0.6) == 1
    assert reminder_window_hours(12.0) is None
    assert reminder_window_hours(-1.0) is None
