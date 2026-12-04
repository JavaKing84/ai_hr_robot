"""钉钉侧主管自助绑定（2026-12-04 放开渠道限制）。

要保护的不变量：

1. 钉钉里 @机器人 说「绑定技术部」不再被静默丢弃。改前 ``_try_bind_supervisor``
   开头是 ``channel != Channel.FEISHU: return None``，用户看到的现象是
   「机器人完全没反应」，很容易被当成机器人坏了；
2. 绑定申请留痕里的 ``channel`` 必须是 ``dingtalk``——HR 事后复核时靠它区分
   是哪个人在哪个平台认领的；
3. HR 在钉钉里回「同意绑定产品部」后，落的是**钉钉渠道**的绑定行，
   而 ``positions.supervisor_open_id``（邮件回信匹配用的飞书投影）不能被钉钉
   staffId 污染；
4. 面向用户的文案跟着入站渠道走：钉钉主管不该看到「绑定飞书账号」；
5. 钉钉的**排期 → 草稿 → 确认发送**整条通路可用（2026-12-04 之前只覆盖了绑定，
   排期路径没有任何用例，回归只能靠真机发现）。
"""

from __future__ import annotations

from datetime import datetime

import pytest
from sqlalchemy import select

from client.dingtalk import DingTalkClient
from model.candidate import Candidate, CandidateStatus
from model.event import Event
from model.message import Message
from model.position import Position
from model.supervisor import Supervisor
from model.supervisor_binding import SupervisorBinding
from repository.position import PositionRepository
from schema.message import InboundMessage
from service.feedback import FeedbackService
from service.notification import NotificationService

STAFF_ID = "manager8899"
HR_STAFF_ID = "hr0001"
GROUP_ID = "cid_test_group"


def _inbound(text: str, *, sender_id: str = STAFF_ID, message_id: str) -> InboundMessage:
    """造一条钉钉群消息。thread_id 就是群 conversationId，绑定时会记下来。"""
    return InboundMessage(
        channel="dingtalk",
        sender_id=sender_id,
        text=text,
        thread_id=GROUP_ID,
        message_id=message_id,
        received_at=datetime(2026, 12, 4, 12, 0, 0),
    )


@pytest.fixture
async def dingtalk_feedback(session, container, services):
    """一个「配置成钉钉」的反馈服务。

    不复用 ``services.feedback``：那份是用 container 的飞书配置装出来的，
    ``im_is_dingtalk`` 为假，测不到钉钉分支。这里复制一份 Settings 改渠道，
    只换客户端与通知服务，其余（抽取 / 入库）复用同一套实例。
    """
    settings = container.settings.model_copy(
        update={
            "im_channel": "dingtalk",
            "dingtalk_mode": "mock",
            "hr_dingtalk_user_id": HR_STAFF_ID,
            "supervisor_binding_require_hr_confirm": True,
            "dingtalk_push_target": "group",
            # 排期路径必须开着确认闸门，否则测试 1 会直接投递、看不出「只挂草稿」
            "interview_notice_require_confirm": True,
        }
    )
    notification = NotificationService(
        session,
        settings=settings,
        feishu=DingTalkClient(settings),
        mailbox=container.mailbox,
        company=container.company_config.company,
        mailbox_config=container.company_config.mailbox,
    )
    return FeedbackService(
        session,
        settings=settings,
        extraction=services.extraction,
        notification=notification,
        company=container.company_config.company,
        mailbox_config=container.company_config.mailbox,
        ingestion=services.ingestion,
    )


async def _unbind(session, code: str) -> None:
    """把某个部门改成「没人绑定」，模拟刚上线的状态。"""
    row = (
        await session.execute(select(Supervisor).where(Supervisor.code == code))
    ).scalars().one()
    row.feishu_open_id = None
    row.bound_open_id = None
    row.chat_id = ""
    await session.commit()


async def _supervisor(session, code: str) -> Supervisor:
    return (
        await session.execute(select(Supervisor).where(Supervisor.code == code))
    ).scalars().one()


async def test_dingtalk_bind_request_is_not_dropped(
    session, dingtalk_feedback: FeedbackService
) -> None:
    """钉钉里说「绑定产品部」→ 生成待 HR 确认的申请（改前是彻底没反应）。"""
    await _unbind(session, "产品部")

    outcome = await dingtalk_feedback.handle(_inbound("绑定产品部", message_id="dt_bind_1"))

    assert outcome.action == "bind_pending"
    # HR 确认前不写 bound_open_id：否则等于「绑定即生效」，谁先说谁拿走部门。
    await session.commit()
    assert (await _supervisor(session, "产品部")).bound_open_id is None

    events = (
        await session.execute(
            select(Event).where(Event.action == "supervisor.bind_requested")
        )
    ).scalars().all()
    assert events, "钉钉的绑定申请没有留痕"
    assert events[-1].detail["channel"] == "dingtalk"


async def test_dingtalk_hr_notice_uses_channel_wording(
    session, dingtalk_feedback: FeedbackService
) -> None:
    """给 HR 的申请通知里说的是「钉钉账号」，不是「飞书账号」。"""
    await _unbind(session, "产品部")
    await dingtalk_feedback.handle(_inbound("绑定产品部", message_id="dt_bind_2"))
    await session.commit()

    from model.message import Message

    bodies = [
        row.body or ""
        for row in (
            await session.execute(select(Message).order_by(Message.id))
        ).scalars().all()
    ]
    notice = next((body for body in bodies if "有人申请绑定" in body), "")
    assert notice, "没给 HR 发申请通知"
    assert "钉钉账号" in notice
    assert "飞书账号" not in notice


async def test_dingtalk_hr_approval_writes_dingtalk_binding(
    session, dingtalk_feedback: FeedbackService
) -> None:
    """HR 在钉钉里回「同意绑定产品部」→ 落钉钉渠道绑定，不污染飞书投影。"""
    await _unbind(session, "产品部")
    positions_before = {
        p.code: (p.supervisor_open_id or "")
        for p in await PositionRepository(session).list_active()
    }

    await dingtalk_feedback.handle(_inbound("绑定产品部", message_id="dt_bind_3"))
    outcome = await dingtalk_feedback.handle(
        _inbound("同意绑定产品部", sender_id=HR_STAFF_ID, message_id="dt_bind_4")
    )

    assert outcome.action == "supervisor_bound"
    await session.commit()

    supervisor = await _supervisor(session, "产品部")
    assert supervisor.bound_open_id == STAFF_ID
    assert supervisor.chat_id == GROUP_ID

    bindings = (
        await session.execute(
            select(SupervisorBinding).where(SupervisorBinding.channel == "dingtalk")
        )
    ).scalars().all()
    assert [row.external_user_id for row in bindings] == [STAFF_ID]

    # 邮件回信靠 position.supervisor_open_id（飞书投影）认人，钉钉 staffId
    # 写进去会让后续按邮箱回信的主管匹配失败。
    positions_after = {
        p.code: (p.supervisor_open_id or "")
        for p in await PositionRepository(session).list_active()
    }
    assert positions_after == positions_before


# ----------------------------------------------- 钉钉排期通路（指令 → 草稿 → 确认）

BACKEND_DEPARTMENT = "技术部"


async def _bind_backend_supervisor(session) -> Supervisor:
    """把技术部主管绑到 STAFF_ID，模拟他已经在钉钉里完成绑定。"""
    supervisor = await _supervisor(session, BACKEND_DEPARTMENT)
    supervisor.bound_open_id = STAFF_ID
    supervisor.chat_id = GROUP_ID
    await session.commit()
    return supervisor


async def _dispatched_candidate(session) -> tuple[Candidate, Position]:
    """造一个已分发、带邮箱的候选人；岗位指向已绑定的钉钉主管。"""
    position = (
        await session.execute(select(Position).where(Position.code == "backend_senior"))
    ).scalars().one()
    position.supervisor_open_id = STAFF_ID
    candidate = Candidate(
        name="王耀国",
        email="wangyaoguo@example.com",
        phone="13900003333",
        education_level="本科",
        school="测试大学",
        major="计算机科学与技术",
        years_experience=6.0,
        position_id=position.id,
        position_code=position.code,
        status=CandidateStatus.DISPATCHED,
        score=100.0,
    )
    session.add(candidate)
    await session.flush()
    return candidate, position


async def _email_rows(session) -> list[Message]:
    rows = await session.execute(
        select(Message)
        .where(Message.channel == "email", Message.direction == "outbound")
        .order_by(Message.id)
    )
    return list(rows.scalars().all())


async def test_dingtalk_schedule_command_parks_notice(
    session, dingtalk_feedback: FeedbackService
) -> None:
    """钉钉里发排期指令 → 只生成待确认草稿，候选人邮箱里什么都没发。

    这是 2026-12-04 之前完全没有覆盖的路径：钉钉的排期指令虽然能被解析，
    但「请示」与「回执」当时仍按飞书写死，回归时只有真机才能发现。
    """
    await _bind_backend_supervisor(session)
    candidate, _ = await _dispatched_candidate(session)

    outcome = await dingtalk_feedback.handle(
        _inbound("请通知王耀国，下周三下午14:00来公司面试", message_id="dt_sched_1")
    )

    assert outcome.action == "interview_scheduled", outcome.detail
    await session.commit()

    assert candidate.status == CandidateStatus.INTERVIEW_PENDING_CONFIRM
    pending = await dingtalk_feedback.notification.pending_interview_notices()
    assert len(pending) == 1, "钉钉的排期指令必须生成待确认草稿"
    assert pending[0].recipient == "wangyaoguo@example.com"
    assert pending[0].status == "pending_approval"
    # 闸门开启时不允许任何邮件出站
    assert all(row.status == "pending_approval" for row in await _email_rows(session))


async def test_dingtalk_confirm_sends_and_names_dingtalk(
    session, dingtalk_feedback: FeedbackService
) -> None:
    """钉钉里回「确认」→ 草稿真正发出，且回执说「钉钉」而不是「飞书」。"""
    await _bind_backend_supervisor(session)
    candidate, _ = await _dispatched_candidate(session)
    await dingtalk_feedback.handle(
        _inbound("请通知王耀国，下周三下午14:00来公司面试", message_id="dt_sched_2")
    )
    await session.commit()

    outcome = await dingtalk_feedback.handle(_inbound("确认", message_id="dt_confirm_1"))

    assert outcome.action == "interview_notice_confirmed", outcome.detail
    await session.commit()

    assert candidate.status == CandidateStatus.INTERVIEW_NOTIFIED
    assert await dingtalk_feedback.notification.pending_interview_notices() == []
    sent = [row for row in await _email_rows(session) if row.status in ("sent", "mocked")]
    assert len(sent) == 1, "确认后必须恰好投递一封面试通知"

    # 回执/留痕要说清「他在钉钉里确认的」：写成飞书会让他以为自己点错了地方。
    events = (
        await session.execute(
            select(Event).where(Event.action == "interview.approval_confirmed")
        )
    ).scalars().all()
    assert events, "确认动作没有留痕"
    note = events[-1].note or ""
    assert "钉钉" in note
    assert "飞书" not in note
