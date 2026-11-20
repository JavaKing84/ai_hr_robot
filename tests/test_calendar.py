"""面试邀请 .ics（G-05）：可加入日历，并带 24h / 1h 提醒。"""

from __future__ import annotations

from datetime import datetime

from service.calendar import build_interview_ics


def _ics() -> str:
    return build_interview_ics(
        uid="candidate-1-20261125T0600@ai-hr",
        candidate_name="张明",
        candidate_email="zhangming@example.com",
        position_title="高级后端工程师",
        company_name="示例科技",
        start_utc=datetime(2026, 11, 25, 6, 0),
        location="北京市海淀区中关村大街1号 12 层会议室",
        hr_email="hr@example.com",
        hr_name="李静",
    )


def test_ics_contains_event_and_calendar_frame() -> None:
    text = _ics()
    assert text.startswith("BEGIN:VCALENDAR")
    assert "BEGIN:VEVENT" in text
    assert "DTSTART:20261125T060000Z" in text
    assert "DTEND:20261125T070000Z" in text
    assert "SUMMARY:" in text
    assert "END:VEVENT" in text
    assert text.rstrip().endswith("END:VCALENDAR")


def test_ics_has_two_valarms_and_attendee() -> None:
    text = _ics()
    assert text.count("BEGIN:VALARM") == 2
    assert "TRIGGER:-PT24H" in text
    assert "TRIGGER:-PT1H" in text
    assert "mailto:zhangming@example.com" in text
    assert "ORGANIZER" in text


def test_ics_escapes_commas_and_semicolons() -> None:
    text = build_interview_ics(
        uid="u@x",
        candidate_name="李四",
        candidate_email="lisi@example.com",
        position_title="产品经理",
        company_name="示例科技",
        start_utc=datetime(2026, 12, 1, 2, 0),
        location="A 座; 3 层, 会议室",
    )
    assert "LOCATION:A 座\\; 3 层\\, 会议室" in text
