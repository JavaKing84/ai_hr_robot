"""生成面试邀请的 iCalendar（``.ics``）附件（对应产品文档 G-05）。

候选人收到面试邮件后，通常不会手工把时间抄进日历；附一份 ``.ics``，
点一下即可加入日历，同时在日历里带 24 小时 / 1 小时两次提醒。
这是「候选人忘面试」最便宜的解法——不需要接任何日历系统。

实现遵循 RFC 5545 的最小子集：UTC 时间、文本转义、75 字节折行。
不引入第三方依赖：一个 VEVENT 用几十行拼出来比装一个库更可控。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone


def _escape(value: str) -> str:
    """RFC 5545 文本转义：反斜杠、分号、逗号、换行。"""
    return (
        str(value or "")
        .replace("\\", "\\\\")
        .replace(";", "\\;")
        .replace(",", "\\,")
        .replace("\r\n", "\\n")
        .replace("\n", "\\n")
    )


def _fold(line: str, limit: int = 75) -> str:
    """按字节折行（续行以空格开头）。中文按 UTF-8 字节算。"""
    if len(line.encode("utf-8")) <= limit:
        return line
    chunks: list[str] = []
    current = ""
    for char in line:
        if len((current + char).encode("utf-8")) > limit:
            chunks.append(current)
            current = char
        else:
            current += char
    if current:
        chunks.append(current)
    return "\r\n ".join(chunks)


def _utc_stamp(value: datetime) -> str:
    """统一输出 ``YYYYMMDDTHHMMSSZ``。naive 时间按 UTC 处理（库里的面试时间就是 UTC naive）。"""
    if value.tzinfo is not None:
        value = value.astimezone(timezone.utc).replace(tzinfo=None)
    return value.strftime("%Y%m%dT%H%M%SZ")


def build_interview_ics(
    *,
    uid: str,
    candidate_name: str,
    candidate_email: str,
    position_title: str,
    company_name: str,
    start_utc: datetime,
    location: str = "",
    duration_minutes: int = 60,
    hr_email: str = "",
    hr_name: str = "HR",
    description: str = "",
    now_utc: datetime | None = None,
) -> str:
    """返回一份带 24h / 1h 提醒的面试邀请 ``.ics`` 文本。"""
    end_utc = start_utc + timedelta(minutes=max(15, int(duration_minutes)))
    stamp = _utc_stamp(now_utc or datetime.utcnow())
    summary = f"面试：{company_name} - {position_title}"
    details = description or (
        f"{candidate_name} 您好，这是 {company_name}「{position_title}」岗位的面试邀请。"
        f"如时间不合适，请直接回复面试邮件改期。"
    )

    lines = [
        "BEGIN:VCALENDAR",
        "VERSION:2.0",
        "PRODID:-//ai-hr//recruitment-bot//CN",
        "CALSCALE:GREGORIAN",
        "METHOD:REQUEST",
        "BEGIN:VEVENT",
        f"UID:{_escape(uid)}",
        f"DTSTAMP:{stamp}",
        f"DTSTART:{_utc_stamp(start_utc)}",
        f"DTEND:{_utc_stamp(end_utc)}",
        f"SUMMARY:{_escape(summary)}",
        f"DESCRIPTION:{_escape(details)}",
        f"LOCATION:{_escape(location or '地点待定')}",
        "STATUS:CONFIRMED",
        "SEQUENCE:0",
    ]
    if hr_email:
        lines.append(f"ORGANIZER;CN={_escape(hr_name)}:mailto:{hr_email}")
    if candidate_email:
        lines.append(
            f"ATTENDEE;CN={_escape(candidate_name)};RSVP=TRUE:mailto:{candidate_email}"
        )
    for trigger in ("-PT24H", "-PT1H"):
        lines += [
            "BEGIN:VALARM",
            "ACTION:DISPLAY",
            f"DESCRIPTION:{_escape('面试提醒：' + summary)}",
            f"TRIGGER:{trigger}",
            "END:VALARM",
        ]
    lines += ["END:VEVENT", "END:VCALENDAR"]
    return "\r\n".join(_fold(line) for line in lines) + "\r\n"


__all__ = ["build_interview_ics"]
