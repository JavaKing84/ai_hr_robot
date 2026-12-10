"""邮件渠道的主管自助绑定 / 解绑（2026-12-10，B1）的回归测试。

要保护的不变量：

1. **陌生邮箱也能申请**。飞书/钉钉里任何人 @机器人都能进 ``feedback``；邮件不一样，
   没在配置里登记过的发件人会落到 ``inbound.unmatched`` 被静默丢弃。只用邮件、
   没有 IM 的公司，主管说的「绑定技术部」正是这种情况。
2. **HR 能批**，而且邮箱大小写不影响判定（``HR@Corp.com`` 也是本人）。
3. **解绑只认 HR**：别人发「解绑部门」必须被拒，绑定关系不能被动。
4. **不误伤**：正文过长、或带简历附件的邮件，不能被当成绑定指令吃掉。

全部用例都不走 IMAP/SMTP：邮件构造后直接调 ``handle_email``，投递写本地 outbox，
只有数据库是真的 PostgreSQL。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timezone

import pytest
from sqlalchemy import select

from client.mailbox import InboundEmail, MailAttachment
from model.event import Event
from model.supervisor import Supervisor
from tests.conftest import read_outbox, resume_text

#: 夹具配置 ``tests/fixtures/positions.test.yaml`` 里的机器人 / HR 邮箱
HR_EMAIL = "hr@xingye-test.com"
#: 配置里没有这个邮箱 —— 模拟「刚入职的主管」，只有邮箱、系统里查不到他
STRANGER_EMAIL = "newcomer@xingye-test.com"
TECH = "技术部"


@pytest.fixture(autouse=True)
def hr_mailbox(settings):
    """邮件渠道的 HR 身份取 ``HR_MAILBOX``，这里对齐到夹具里的机器人邮箱。

    ``Settings`` 默认值是 ``hr@example.com``，与测试配置不一致；不覆盖的话
    「HR 用邮箱同意绑定」会被判成「不是 HR 本人」，用例看起来像功能坏了。
    """
    settings.hr_mailbox = HR_EMAIL
    return HR_EMAIL


def _mail(
    *,
    sender: str,
    body: str,
    attachments: list[MailAttachment] | None = None,
    subject: str = "部门绑定",
) -> InboundEmail:
    return InboundEmail(
        message_id=f"<{uuid.uuid4().hex}@example.com>",
        subject=subject,
        from_address=sender,
        from_name="",
        to_addresses=[HR_EMAIL],
        in_reply_to="",
        body_text=body,
        received_at=datetime.now(timezone.utc).replace(tzinfo=None),
        attachments=attachments or [],
    )


def _resume_attachment() -> MailAttachment:
    return MailAttachment(
        filename="张三-后端工程师.txt",
        content_type="text/plain",
        data=resume_text(name="张三", email="zhangsan@example.com").encode("utf-8"),
    )


async def _supervisor(services, code: str = TECH) -> Supervisor:
    return (
        await services.session.execute(select(Supervisor).where(Supervisor.code == code))
    ).scalars().one()


async def _free(services, code: str = TECH) -> Supervisor:
    """把部门改成「没人认领」。

    配置里预置的 ``feishu_open_id`` 也要清掉：``effective_open_id`` 是
    ``bound_open_id or feishu_open_id``，留着它这个部门就算已被认领，
    后面的「绑定」会被当成「已经有人绑了」而中止。
    """
    row = await _supervisor(services, code)
    row.feishu_open_id = None
    row.bound_open_id = None
    row.chat_id = ""
    await services.session.flush()
    return row


async def _actions(services) -> list[str]:
    rows = await services.session.execute(select(Event.action).order_by(Event.id))
    return list(rows.scalars().all())


def _mails_to(settings, address: str) -> list[InboundEmail]:
    return [m for m in read_outbox(settings) if address in m.to_addresses]


# ------------------------------------------------- 陌生人用邮箱申请认领部门


async def test_stranger_can_request_binding_by_email(services, settings) -> None:
    """配置里查不到的邮箱，发一句「绑定技术部」也要被受理并留下申请。"""
    await _free(services)

    outcome = await services.inbound.handle_email(_mail(sender=STRANGER_EMAIL, body="绑定技术部"))

    assert outcome.kind == "supervisor_binding", outcome.detail
    assert outcome.handled is True, outcome.detail
    assert "supervisor.bind_requested" in await _actions(services)
    replies = _mails_to(settings, STRANGER_EMAIL)
    assert replies, "申请人应该收到一封确认回执（否则他以为没发出去）"
    assert "确认" in replies[0].body_text


async def test_request_email_says_hr_must_confirm(services, settings) -> None:
    """回执必须写明「要等 HR 确认」，不能让人以为已经生效。"""
    await _free(services)
    await services.inbound.handle_email(_mail(sender=STRANGER_EMAIL, body="绑定技术部"))

    body = _mails_to(settings, STRANGER_EMAIL)[0].body_text
    assert "HR" in body
    assert "「技术部」" in body


# ----------------------------------------------------------- HR 用邮箱审批


async def test_hr_approves_by_email(services, settings) -> None:
    await _free(services)
    await services.inbound.handle_email(_mail(sender=STRANGER_EMAIL, body="绑定技术部"))

    outcome = await services.inbound.handle_email(_mail(sender=HR_EMAIL, body="同意绑定技术部"))

    assert outcome.handled is True, outcome.detail
    assert (await _supervisor(services)).bound_open_id == STRANGER_EMAIL
    # 事件名是 ``supervisor.bound``（批准、落库、写绑定表是同一步）；
    # ``supervisor.bind_approved`` 只是日志消息名，别拿它当事件断言。
    assert "supervisor.bound" in await _actions(services)
    assert _mails_to(settings, STRANGER_EMAIL), "绑定成功后要回一封给申请人"


async def test_hr_rejects_by_email(services) -> None:
    await _free(services)
    await services.inbound.handle_email(_mail(sender=STRANGER_EMAIL, body="绑定技术部"))

    await services.inbound.handle_email(_mail(sender=HR_EMAIL, body="拒绝绑定技术部"))

    assert not (await _supervisor(services)).bound_open_id
    assert "supervisor.bind_rejected" in await _actions(services)


async def test_hr_email_matching_is_case_insensitive(services) -> None:
    """邮箱地址大小写不该影响「是不是 HR 本人」的判定。

    发信客户端会把地址写成 ``HR@XingYe-Test.COM``，严格比对会把 HR 判成陌生人，
    审批永远走不通——这正是今晚 ``HR_FEISHU_OPEN_ID`` 踩过的同一类坑。
    """
    await _free(services)
    await services.inbound.handle_email(_mail(sender=STRANGER_EMAIL, body="绑定技术部"))

    outcome = await services.inbound.handle_email(
        _mail(sender="HR@XingYe-Test.COM", body="同意绑定技术部")
    )

    assert outcome.handled is True, outcome.detail
    assert (await _supervisor(services)).bound_open_id == STRANGER_EMAIL


# --------------------------------------------------------------- 解绑


async def test_non_hr_cannot_unbind_by_email(services) -> None:
    """别人发「解绑部门」必须被拒：摘掉别人的号等于截走他的简历。"""
    row = await _free(services)
    row.bound_open_id = STRANGER_EMAIL
    await services.session.flush()

    outcome = await services.inbound.handle_email(
        _mail(sender="other@xingye-test.com", body="解绑技术部")
    )

    assert outcome.detail.get("action") == "unbind_denied", outcome.detail
    assert (await _supervisor(services)).bound_open_id == STRANGER_EMAIL
    assert "supervisor.unbind_denied" in await _actions(services)


async def test_hr_unbinds_by_email(services, settings) -> None:
    row = await _free(services)
    row.bound_open_id = STRANGER_EMAIL
    await services.session.flush()

    outcome = await services.inbound.handle_email(_mail(sender=HR_EMAIL, body="解绑技术部"))

    assert outcome.handled is True, outcome.detail
    assert not (await _supervisor(services)).bound_open_id
    assert "supervisor.unbound" in await _actions(services)


# ------------------------------------------------------- 不误伤（防吞邮件）


async def test_long_email_with_binding_word_is_not_a_command(services) -> None:
    """正文超过 400 字就不当指令：那更像是转发、个人陈述，而不是一句命令。"""
    await _free(services)
    body = "绑定" + "这是一段很长的说明文字，用来把正文撑过长度上限。" * 20
    assert len(body) > 400

    outcome = await services.inbound.handle_email(_mail(sender=STRANGER_EMAIL, body=body))

    assert outcome.kind != "supervisor_binding", outcome.detail
    assert "supervisor.bind_requested" not in await _actions(services)


async def test_email_with_resume_attachment_is_not_swallowed(services) -> None:
    """带简历附件的邮件必须走简历入库，不能被「绑定」两个字抢走。"""
    await _free(services)

    outcome = await services.inbound.handle_email(
        _mail(sender=STRANGER_EMAIL, body="绑定技术部", attachments=[_resume_attachment()])
    )

    assert outcome.kind != "supervisor_binding", outcome.detail
    assert "supervisor.bind_requested" not in await _actions(services)


async def test_unknown_email_without_command_is_still_ignored(services) -> None:
    """不含指令的陌生邮件照旧记 unmatched，行为没有变化。"""
    outcome = await services.inbound.handle_email(
        _mail(sender=STRANGER_EMAIL, body="你好，请问你们还招人吗？")
    )

    assert outcome.kind == "unmatched", outcome.detail
