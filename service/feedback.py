"""主管反馈解析：飞书自由文本、飞书卡片回调、原邮件回复三条入口汇到同一个用例。

两种回复路径（截图验收样例 + SKILL 要求）：
- 飞书里直接回复「我已经筛选审核完毕，请通知张三、李四，于下周三下午 14:00 来公司面试」
- 在收到的简历邮件上直接回复同样的内容

处理原则：
1. **只有主管给出明确结论（姓名 + 时间）才发通知邮件**；
2. 缺姓名或缺时间 → 回一条飞书消息问清楚，不猜、不发错邮件；
3. 候选人改期 → 先向主管确认新时间，确认后再补发确认邮件。
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any, Awaitable, Callable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import Settings
from client.llm import LLMClient
from core.logging import get_logger, log_extra
from core.timeparse import (
    format_interview_time,
    now_local,
    now_utc_naive,
    parse_chinese_datetime,
    to_utc_naive,
)
from model.candidate import Candidate, CandidateStatus
from model.event import Actor, Event
from model.message import Channel, Direction, Message
from model.position import Position
from model.supervisor import Supervisor, supervisor_from_position
from repository.candidate import CandidateRepository
from repository.event import EventRepository
from repository.message import MessageRepository
from repository.position import PositionRepository, SupervisorRepository
from schema.agent import AgentIntent, AgentPlan
from schema.config import CompanyInfo, MailboxConfig
from schema.extraction import InterviewScheduleSchema, SourceQuote
from schema.message import InboundMessage
from service.agent import AgentService
from service.email_threading import RESUME_ATTACHMENT_SUFFIXES
from service.extraction import ExtractionService
from service.ingestion import IngestOutcome, IngestionService
from service.notification import NotificationService

logger = get_logger(__name__)

_SCHEDULABLE_STATUSES = (
    CandidateStatus.DISPATCHED,
    # 待复核的人主管可以直接点名安排面试——这正是「人工复核」的出口，
    # 不然系统判他存疑、主管想见却约不了，等于换个名字继续淘汰他。
    CandidateStatus.NEEDS_REVIEW,
    CandidateStatus.SUPERVISOR_FEEDBACK,
    CandidateStatus.RESCHEDULE_PENDING,
    CandidateStatus.INTERVIEW_NOTIFIED,
)
#: 陌生人发言的「解释一次」冷却窗口（分钟）：够他看到，又不会刷屏。
_UNKNOWN_SENDER_COOLDOWN_MINUTES = 10
#: 飞书文件消息的硬上限：扫描件整本常常几十 MB，先挡住，不把大文件读进内存。
_MAX_FILE_BYTES = 20 * 1024 * 1024

#: 「绑定/认领」意图。故意写宽一点：上线时 HR 只跟主管说了一句「你在群里回一句绑定，
#: 带部门名」，人不会按模板说话——「认领一下技术部」「我是产品部主管」都得认。
_BIND_HINT_RE = re.compile(r"(绑定|认领|我是.*?(主管|负责人|leader))", re.IGNORECASE)
#: 「解绑」的几种说法。和绑定分开匹配：解绑是 HR 的权限，绑定是本人的动作。
_UNBIND_HINT_RE = re.compile(r"(解绑|解除绑定)", re.IGNORECASE)
#: 首次绑定的 HR 确认/拒绝（G-07）。必须带「绑定」二字，避免和面试通知的
#: 「确认 / 取消」互相抢占。
_BIND_APPROVE_RE = re.compile(r"(同意绑定|确认绑定|批准绑定|允许绑定)", re.IGNORECASE)
_BIND_REJECT_RE = re.compile(r"(拒绝绑定|不同意绑定|驳回绑定|取消绑定请求)", re.IGNORECASE)

_APPROVAL_WORDS = ("同意", "可以", "没问题", "行", "好的", "都行", "就这么定", "按这个时间")

#: 明显不是人名的词。主管一句话里同时有名单、时间、地点，模型偶尔把地点
#: 里的词也塞进 ``candidate_names``，回执就变成「会议室：我这边没有这个人」。
#: 实测（2026-11-14 全流程演练）：「…地点中关村星野大厦 12 层 1203 会议室」
#: 抽出的人名里多了一个「会议室」。
_NOT_A_PERSON_WORDS = (
    "会议室",
    "办公室",
    "大厦",
    "公司",
    "现场",
    "线上",
    "视频",
    "电话",
    "地点",
    "地址",
    "时间",
    "上午",
    "下午",
    "晚上",
    "今天",
    "明天",
    "后天",
    "面试",
    "简历",
    "楼层",
    # 句子里的连接成分：「…其它不变」「以上」「全部」被并列人名规则带出来时，
    # 回执会出现「其它不变：我这边没有这个人」。真实姓名不会含这些词。
    "其它",
    "其他",
    "不变",
    "以上",
    "以下",
    "全部",
    "这个",
    "那个",
    "顺便",
)


#: 支持「主管自助认领部门」的渠道。
#: 邮件是 2026-12-10 加入的：只用邮件、没有 IM 的公司，主管只能靠邮件说一句
#: 「绑定技术部」。下游（申请留痕、HR 确认、按渠道落 supervisor_bindings、
#: 解绑）本来就都按 ``inbound.channel`` 走，多一个渠道不需要改别处。
_BINDING_CHANNELS = (Channel.FEISHU, Channel.DINGTALK, Channel.EMAIL)


def _same_actor(expected: str, inbound: InboundMessage) -> bool:
    """判断这条消息是不是 ``expected`` 这个人发的。

    邮件渠道按小写比对：邮箱地址大小写由发信客户端决定，同一个人在 Outlook
    和网页邮箱里可能写成 ``Wang.Jing@corp.com`` 和 ``wang.jing@corp.com``，
    严格比对会把 HR 本人判成「不是 HR 本人」，审批、解绑全部走不通。
    """
    if not expected:
        return False
    actual = (inbound.sender_id or "").strip()
    if inbound.channel == Channel.EMAIL:
        return expected.strip().lower() == actual.lower()
    return expected == actual


def _im_label(channel: str) -> str:
    """面向用户的渠道称呼：钉钉 / 飞书 / 邮件。

    绑定类文案原来写死「飞书账号」，切到钉钉后主管会看到「绑定飞书账号」，
    以为自己还要再装一个飞书。文案跟着入站渠道走即可，逻辑不变。
    """
    if channel == Channel.DINGTALK:
        return "钉钉"
    if channel == Channel.EMAIL:
        return "邮件"
    return "飞书"


def _match_department(text: str, departments: list[str]) -> str | None:
    """从一句话里认出「哪个部门」。认不出返回 None。

    只做「子串命中 + 最长优先」：部门名是 HR 自己起的（技术部/产品部/市场部），
    不需要分词。去掉「部/部门」再比一次，这样「绑定技术」也能认。
    最长优先是为了「技术部」不被「技术」这种更短的别名抢先。
    """
    compact = "".join(str(text or "").split()).lower()
    best: str | None = None
    for name in departments:
        variants = {name.lower(), name.replace("部门", "").replace("部", "").lower()}
        for variant in variants:
            if variant and variant in compact:
                if best is None or len(name) > len(best):
                    best = name
                break
    return best


def _looks_like_place(token: str) -> bool:
    """判断一个「人名」其实是地点/时间词（不是人）。"""
    text = (token or "").strip()
    if not text or len(text) > 8:
        return False
    return any(word in text for word in _NOT_A_PERSON_WORDS)


def _years_label(candidate: Candidate) -> str:
    years = candidate.years_experience
    return f"{years} 年经验" if years not in (None, "", 0) else ""

# ---------------------------------------------------------------- 面试通知人工确认
# 机器人先把通知挂起，并在飞书里请示；HR 回复下面这些词才真正投递。
_CONFIRM_NOTICE_RE = re.compile(
    r"(确认发送|确认|确定|同意发送|同意|全部发送|都发|发送|发出去|发吧|可以发|send|approve)",
    re.IGNORECASE,
)
_CANCEL_NOTICE_RE = re.compile(
    r"(取消|不发|别发|先别发|不要发|作废|暂缓|cancel|reject)", re.IGNORECASE
)
# 带时间表达的回复说明是「安排面试」，不能当成对通知的确认
_TIME_EXPR_RE = re.compile(
    r"(\d{1,2}\s*[:：]\s*\d{2}|\d{1,2}\s*[点时]|周[一二三四五六日天]|星期[一二三四五六日天]"
    r"|明天|后天|今天|上午|下午|晚上|下周|本周)"
)

# ---------------------------------------------------------------- 岗位录入二次确认
# 「确认岗位 / 取消岗位」明确指岗位草稿；单独一个「确认」优先给面试通知（既有行为），
# 只有当时没有待发面试通知时才归岗位。详见 _handle_job_intake_decision。
_JOB_CONFIRM_RE = re.compile(
    r"(确认岗位|岗位确认|确认新增|确认修改|确认录入|录入吧|就这么录|就按这个来录)",
    re.IGNORECASE,
)
_JOB_CANCEL_RE = re.compile(
    r"(取消岗位|岗位取消|不录了|别录了|不要这个岗位|这个岗位算了|岗位作废)",
    re.IGNORECASE,
)

# ---------------------------------------------------------------- 新增部门
# 「确认部门」必须带「部门」两个字：单独一个「确认」优先给面试通知，
# 避免把 HR 的日常审批抢走。
_DEPARTMENT_CONFIRM_RE = re.compile(
    r"(确认部门|部门确认|创建部门|部门创建|确认新增部门|确认建部门)",
    re.IGNORECASE,
)
_DEPARTMENT_CANCEL_RE = re.compile(
    r"(取消部门|部门取消|撤销部门|部门作废|不建了|别建了)",
    re.IGNORECASE,
)



@dataclass
class FeedbackOutcome:
    handled: bool = False
    action: str = ""
    detail: dict[str, Any] = field(default_factory=dict)
    reply_text: str = ""


class FeedbackService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        extraction: ExtractionService,
        notification: NotificationService,
        company: CompanyInfo | None = None,
        mailbox_config: MailboxConfig | None = None,
        llm: LLMClient | None = None,
        ingestion: IngestionService | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.extraction = extraction
        self.notification = notification
        #: 主管在飞书里直接发来的简历文件走这里入库。可空：只做文本反馈的
        #: 调用方（脚本、历史测试）不构造入库服务，此时文件消息会被明确拒绝。
        self.ingestion = ingestion
        self.company = company or CompanyInfo()
        self.mailbox_config = mailbox_config or MailboxConfig()
        self.llm = llm
        self.candidates = CandidateRepository(session)
        self.positions = PositionRepository(session)
        self.events = EventRepository(session)
        self.messages = MessageRepository(session)
        #: 自然语言助手：LLM 不可用时 ``enabled=False``，所有路由调用直接返回 None，
        #: handle() 的行为与接入前完全一致（保持离线可用）。
        self.agent = AgentService(
            session,
            settings=settings,
            llm=llm,
            notification=notification,
            company=self.company,
            mailbox_config=self.mailbox_config,
        )

    # ------------------------------------------------------------------ 入口
    async def handle(
        self, inbound: InboundMessage, *, message_row: Message | None = None
    ) -> FeedbackOutcome:
        # 邮件渠道的域名策略：只约束“主管/HR 指令”，候选人的回信在
        # inbound_email 里已按候选人身份分流，不会走到这里。
        if (
            inbound.channel == Channel.EMAIL
            and not self.settings.email_domain_allowed(inbound.sender_id)
        ):
            logger.warning(
                "feedback.email_domain_rejected",
                extra=log_extra(sender=inbound.sender_id),
            )
            await self.events.record(
                "feedback.email_domain_rejected",
                actor=Actor.SYSTEM,
                object_type="message",
                object_id=message_row.id if message_row else None,
                detail={"sender": inbound.sender_id, "subject": (inbound.subject or "")[:80]},
                note="发件邮箱不在 MAIL_ALLOWED_DOMAINS 白名单内，未执行任何指令",
            )
            await self.session.commit()
            return FeedbackOutcome(
                handled=False,
                action="email_domain_rejected",
                detail={"reason": "发件邮箱不在允许域名内"},
            )

        # 「解绑xx」必须排在绑定之前：中文里「解除绑定」也含「绑定」两个字，
        # 先走绑定分支会被当成认领，回一句「你已经绑定了」。
        unbound = await self._try_unbind_supervisor(inbound)
        if unbound is not None:
            await self.session.commit()
            return unbound

        # 「同意绑定技术部 / 拒绝绑定技术部」：首次绑定要 HR 点头（G-07）。
        # 放在认人之前：HR 本人不一定登记在 supervisors 表里，认不出他就永远批不了。
        binding_decision = await self._handle_binding_decision(inbound)
        if binding_decision is not None:
            await self.session.commit()
            return binding_decision

        # 新增部门要排在认人之前：申请人往往还没绑定，认不出就永远建不了。
        department_intake = await self._try_new_department(inbound)
        if department_intake is not None:
            await self.session.commit()
            return department_intake

        supervisor = await self._resolve_supervisor(inbound)
        # HR 本人不一定登记在 supervisors 表里（表里通常只有部门主管）：
        # 只要 FEISHU_OPEN_ID 对得上 HR 配置，就借用任一有职位的主管身份，
        # 这样 HR 在群里问「现在有哪些候选人」也能被正常回答。
        if supervisor is None and _same_actor(self._hr_user_id(inbound), inbound):
            supervisor = await self._any_supervisor()
        if supervisor is None:
            # 第一步：是不是在认领身份（「绑定技术部」）。
            # 这是「上线后 HR 不用碰 open_id」的唯一入口，必须排在兜底回话之前，
            # 否则一句「绑定产品部」会被当成闲聊回一句「没认出您」，永远绑不上。
            bound = await self._try_bind_supervisor(inbound)
            if bound is not None:
                await self.session.commit()
                return bound
            reply_text = await self._reply_unknown_sender(inbound)
            await self.events.record(
                "feedback.supervisor_unknown",
                actor=Actor.SYSTEM,
                object_type="message",
                object_id=None,
                detail={"sender": inbound.sender_id, "channel": inbound.channel, "text": inbound.text[:200]},
                note=(
                    "收到无法识别为主管的消息：已回一句说明原因"
                    if reply_text
                    else "收到无法识别为主管的消息，冷却期内不重复回话"
                ),
            )
            await self.session.commit()
            return FeedbackOutcome(
                handled=False,
                action="supervisor_unknown",
                # 冷却期内什么都没发出去，reply_text 就必须是空：
                # 调用方（webhook / tick 脚本）看到非空会打印「已回话」，
                # 实际群里一个字都没有——这种「假回话」比不回更误导人。
                reply_text=reply_text,
                detail={
                    "replied": bool(reply_text),
                    "reason": "" if reply_text else "同一个人 10 分钟内已解释过，本次不重复回话",
                },
            )

        # 已经认出来的主管又说「绑定市场部」：拦住并解释，别让它掉进普通排期解析里
        # 变成一句「没看懂您的安排」——那会让人以为绑定失败，反复重试。
        rebind = await self._try_bind_supervisor(inbound, current=supervisor)
        if rebind is not None:
            await self.session.commit()
            return rebind

        positions = await self._positions_of(supervisor)
        if not positions:
            return FeedbackOutcome(handled=False, action="no_position", reply_text="该主管名下没有在招职位")

        if message_row is None:
            message_row = await self._record_inbound(inbound, supervisor)

        # 场景 0：HR 在飞书里回复「确认 / 确认 1,3 / 取消」，放行或作废挂起的面试通知。
        # 放在最前面：这类回复既没有候选人名单也没有时间，交给排期解析会误判。
        pending_notices = await self.notification.pending_interview_notices()
        approval = await self._handle_interview_approval(
            inbound, supervisor, message_row, pending=pending_notices
        )
        if approval is not None:
            await self.session.commit()
            return approval

        # 场景 0b：HR 在飞书里回复「确认岗位 / 取消岗位」，让上面暂存的岗位草稿生效或作废。
        # 紧跟在面试审批之后、模型路由之前：这是确定性关键词判断，不该消耗一次模型调用，
        # 也不能让路由把「确认」解释成别的意图。
        job_decision = await self._handle_job_intake_decision(
            inbound, supervisor, message_row, pending_notices=len(pending_notices)
        )
        if job_decision is not None:
            await self.session.commit()
            return job_decision

        # 场景 0c：HR 回复「确认部门 / 取消部门」，让新增部门草稿生效或作废。
        department_decision = await self._handle_department_decision(inbound, supervisor, message_row)
        if department_decision is not None:
            await self.session.commit()
            return department_decision

        # 批量淘汰的二次确认（G-07 高危动作）。确定性关键词处理，不经过模型路由：
        # 「确认淘汰」四个字如果被解释成查询或闲聊，名单就永远卡在待确认里。
        batch_reject = await self._handle_batch_reject_decision(
            inbound, supervisor, positions, message_row
        )
        if batch_reject is not None:
            await self.session.commit()
            return batch_reject

        active = await self.candidates.list_active_for_positions(
            [p.id for p in positions], statuses=list(_SCHEDULABLE_STATUSES)
        )
        pending = [c for c in active if c.status == CandidateStatus.RESCHEDULE_PENDING]

        # 自然语言路由：读类由助手检索作答，写类仍走下面的确定性代码（模型只给名单与时间）。
        plan = await self.agent.plan(
            inbound,
            positions=positions,
            roster=active,
            pending_notices=len(pending_notices),
            sender_title=supervisor.title or supervisor.name,
        )

        if plan is not None and (plan.is_read or plan.intent == AgentIntent.UNKNOWN):
            # 读类意图直接由助手作答；UNKNOWN 也交给它——比固定模板更有用
            # （模型可以说「你是想问 X 吗」，而不是甩一段格式说明）
            reply = await self.agent.answer(
                inbound, supervisor, plan, positions=positions, active=active
            )
            await self.session.commit()
            return FeedbackOutcome(
                handled=reply.handled,
                action=reply.action,
                detail=reply.detail,
                reply_text=reply.text,
            )

        if plan is not None and plan.intent == AgentIntent.JOB_POSTING:
            outcome = await self._handle_job_posting(inbound, supervisor)
            await self.session.commit()
            return outcome

        if plan is not None and plan.intent == AgentIntent.SCREEN_TOP:
            outcome = await self._handle_screen_top(inbound, supervisor, positions, plan, message_row)
            await self.session.commit()
            return outcome

        if plan is not None and plan.intent == AgentIntent.REJECT:
            outcome = await self._handle_reject(
                inbound, supervisor, active, plan, message_row, positions
            )
            await self.session.commit()
            return outcome

        # 场景 A：主管在回复“候选人改期”的请示
        if pending and (plan is None or plan.intent == AgentIntent.RESCHEDULE):
            if self._looks_like_reschedule_decision(inbound.text, pending):
                outcome = await self._handle_reschedule_decision(
                    inbound, supervisor, positions, pending, message_row
                )
                await self.session.commit()
                return outcome

        # 场景 B：主管给出面试名单 + 时间（模型已抽出槽位时直接用，省一次调用）
        # RESCHEDULE（「王耀国改到 11月15日上午十点」）同样是一次「名单+时间」写入，
        # 槽位已经由路由阶段抽好，没有理由再调一次模型去猜。
        prefilled = (
            self._schedule_from_plan(plan)
            if plan is not None
            and plan.intent in (AgentIntent.SCHEDULE, AgentIntent.RESCHEDULE)
            else None
        )
        outcome = await self._handle_schedule(
            inbound, supervisor, positions, active, message_row, prefilled=prefilled
        )
        await self.session.commit()
        return outcome

    # ------------------------------------------- 场景 0：确认/取消面试通知投递
    async def _handle_interview_approval(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        message_row: Message,
        *,
        pending: Sequence[Message] | None = None,
    ) -> FeedbackOutcome | None:
        """处理 HR 对「待确认面试通知」的确认/取消回复。

        返回 ``None`` 表示这条消息不是审批指令（可能是名单+时间），继续走排期解析。
        支持：「确认」「确认发送」「发送」「确认 1,3」「取消」「取消 2」。
        """
        text = (inbound.text or "").strip()
        if not text:
            return None

        pending = list(pending) if pending is not None else await self.notification.pending_interview_notices()
        if not pending:
            return None

        # 带时间/日期表达的回复是「安排面试」，不当成对通知的答复
        if _TIME_EXPR_RE.search(text):
            return None

        # 「确认岗位 / 取消岗位」明确在说岗位草稿，不是答复面试通知。
        # 不在这里让路的话，「确认岗位」会被 _CONFIRM_NOTICE_RE 里的「确认」
        # 命中，于是把待发的面试通知全发了——HR 以为自己确认的是岗位。
        if _JOB_CONFIRM_RE.search(text) or _JOB_CANCEL_RE.search(text):
            return None

        cancel = _CANCEL_NOTICE_RE.search(text)
        confirm = _CONFIRM_NOTICE_RE.search(text)
        if not cancel and not confirm:
            return None

        # 序号对应请示消息里的编号（与 pending_interview_notices 的 id 顺序一致）
        numbers = [int(n) for n in re.findall(r"\d+", text)]
        targets: list[Message] = []
        for n in numbers:
            if 1 <= n <= len(pending):
                targets.append(pending[n - 1])
        if not targets:
            targets = list(pending)
        target_ids = [row.id for row in targets]
        # 回执文案要说清「他是在哪儿确认的」：从邮件回「确认」的人，看到
        # 「已在飞书确认」会以为自己点错了地方，甚至再回一遍。
        # 非邮件渠道一律写「飞书」是旧假设，钉钉下会回「已按您在飞书里的确认」——
        # 他明明在钉钉里发的，只会以为自己说错了地方。
        source = "邮件" if inbound.channel == Channel.EMAIL else _im_label(inbound.channel)

        if cancel and not confirm:
            cancelled = await self.notification.cancel_pending_interview_notices(target_ids)
            reply = (
                f"已取消 {cancelled} 份待确认的面试通知，候选人不会收到任何邮件。\n"
                "需要重新安排的话，把名单和时间再发我一次即可。"
            )
            await self.notification.notify_supervisor(
                self._approval_open_id(supervisor),
                reply,
                kind="interview_approval_cancelled",
            )
            await self._reply_to_source(
                inbound, supervisor, reply, kind="interview_approval_cancelled"
            )
            await self.events.record(
                "interview.approval_cancelled",
                actor=Actor.HR,
                object_type="message",
                object_id=message_row.id,
                detail={
                    "cancelled": cancelled,
                    "message_ids": target_ids,
                    "text": text[:200],
                    "channel": inbound.channel,
                },
                note=f"HR 在{source}取消 {cancelled} 份面试通知（未投递）",
            )
            return FeedbackOutcome(
                handled=True,
                action="interview_notice_cancelled",
                detail={"cancelled": cancelled, "message_ids": target_ids},
                reply_text=reply,
            )

        results = await self.notification.confirm_pending_interview_notices(target_ids)
        ok = len([r for r in results if r.ok])
        failed = len(results) - ok
        # 演练模式（MAIL_MODE=mock）下邮件只写成 .eml 存本地，不会真的投递。
        # 此时若照旧回「已发送」，主管会以为候选人已经收到通知——这是最坏的一种
        # 假成功：库里状态是 interview_notified，候选人邮箱里却什么都没有。
        mocked = len([r for r in results if r.ok and getattr(r, "mode", "") == "mock"])
        if ok and mocked == ok:
            reply = (
                f"已处理 {ok} 份面试通知——当前是**演练模式**（MAIL_MODE=mock），"
                f"邮件只生成草稿存在 var/outbox/mail，**没有投递给候选人**。\n"
                "切回真实发送：把 .env 的 MAIL_MODE 改成 live 后重启服务。"
            )
        elif mocked:
            reply = (
                f"已发送 {ok} 份面试通知，其中 {mocked} 份为演练模式（仅存草稿、未投递）。"
            )
        else:
            reply = f"已按您在{source}里的确认，发送 {ok} 份面试通知。"
        if failed:
            reply += f"另有 {failed} 份发送失败，我会稍后重试。"
        await self.notification.notify_supervisor(
            self._approval_open_id(supervisor), reply, kind="interview_approval_sent"
        )
        await self._reply_to_source(inbound, supervisor, reply, kind="interview_approval_sent")
        await self.events.record(
            "interview.approval_confirmed",
            actor=Actor.HR,
            object_type="message",
            object_id=message_row.id,
            detail={
                "sent": ok,
                "failed": failed,
                "message_ids": target_ids,
                "text": text[:200],
                "channel": inbound.channel,
            },
            note=f"HR 在{source}确认发送面试通知：成功 {ok} 份、失败 {failed} 份",
        )
        return FeedbackOutcome(
            handled=True,
            action="interview_notice_confirmed",
            detail={"sent": ok, "failed": failed, "message_ids": target_ids},
            reply_text=reply,
        )

    def _target_user_id(self, supervisor: Supervisor) -> str:
        """当前渠道下该主管的接收 ID：绑定值优先，其次该渠道的预置值。"""
        return supervisor.effective_user_id(self.settings.chat_channel) or supervisor.effective_open_id

    def _approval_open_id(self, supervisor: Supervisor) -> str:
        """确认请示发给谁：配了 HR 本人账号就发他，否则发触发安排的岗位主管。"""
        return self.settings.hr_im_user_id or self._target_user_id(supervisor)

    def _hr_user_id(self, inbound: InboundMessage) -> str:
        """按当前入站渠道取 HR 的外部账号：飞书 open_id / 钉钉 userId / 邮箱地址。

        邮件渠道取 ``HR_MAILBOX`` 而不是 ``HR_FEISHU_OPEN_ID``：后者是 ``ou_`` 开头的
        应用内标识，永远不可能等于一个邮件发件人地址，拿出来比对只会得到「不是 HR」。
        """
        if inbound.channel == Channel.EMAIL:
            return (self.settings.hr_mailbox or "").strip().lower()
        return self.settings.hr_im_user_id

    async def _reply_to_source(
        self, inbound: InboundMessage, supervisor: Supervisor, text: str, *, kind: str
    ) -> None:
        """回执回到「他说话的那个渠道」。

        飞书那条由 ``notify_supervisor`` 照发（相当于给对方留一份摘要），
        邮件来的指令再补一封邮件——否则主管在邮箱里操作完，邮箱里一片安静。
        """
        if inbound.channel != Channel.EMAIL or not supervisor.email:
            return
        await self.notification.notify_supervisor_by_email(supervisor.email, text, kind=kind)

    # ------------------------------------------------------------ 场景 B：安排
    async def _handle_schedule(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        positions: Sequence[Position],
        active: Sequence[Candidate],
        message_row: Message,
        *,
        prefilled: InterviewScheduleSchema | None = None,
    ) -> FeedbackOutcome:
        # 可排期名单含「已通知 / 改期中」：否则主管说「某某改到某时」会被当成看不懂。
        # 已通知的人重排＝改期，状态回 SUPERVISOR_FEEDBACK 并重走确认闸门。
        roster = [
            c
            for c in active
            if c.status
            in (
                CandidateStatus.DISPATCHED,
                # 「待复核」也要能排：主管看过原件说「这个人可以见」，就是复核结论。
                # 不放进来等于系统替他做了决定，还让他觉得机器人不听话。
                CandidateStatus.NEEDS_REVIEW,
                CandidateStatus.SUPERVISOR_FEEDBACK,
                CandidateStatus.INTERVIEW_NOTIFIED,
                CandidateStatus.RESCHEDULE_PENDING,
            )
        ]
        roster_names = [c.name for c in roster if c.name]
        primary_position = self._primary_position(positions, roster)

        # 模型路由阶段已经抽好的槽位直接用，避免同一条消息调用两次大模型
        schedule = prefilled or self._schedule_from_card(inbound)
        if schedule is None:
            schedule = await self.extraction.extract_interview_schedule(
                inbound,
                roster=roster_names,
                position_title=primary_position.title if primary_position else "",
                location_default=self.mailbox_config.interview_location,
            )

        message_row.parsed = schedule.model_dump(mode="json")
        message_row.confidence = schedule.confidence
        await self.session.flush()

        names = [name for name in schedule.candidate_names if name in set(roster_names)]
        # 点名了但不在可排期名单里的人：绝不能静默丢掉。
        # 原来这里直接 filter，主管说「通知李四，下周三下午两点」而李四处于
        # screened_passed（还没发给主管）时，机器人既不排期、也不解释，
        # 主管以为安排好了——这是本项目最危险的一类「假成功」。
        requested = [name for name in schedule.candidate_names if name]
        if not requested:
            # 模型/规则都没抽出名字时，退一步在原文里找「主管名下确实存在的人名」。
            # 否则「名单里一个都没解析到」和「解析到了但不能排期」会被混成同一句
            # 通用格式提示，主管永远不知道问题出在人的状态上。
            requested = await self._names_mentioned(inbound.text, positions)
        else:
            # 模型只抽到一部分名字时（「【周涛，张三】」只抽出周涛），
            # 与它们并列、却没被抽出的词也要带出来——否则张三彻底消失，
            # 主管以为两个人都安排了。
            for extra in self._unknown_names_beside(inbound.text, requested):
                if extra not in requested:
                    requested.append(extra)
        # 地点/时间词不是人：模型把「1203 会议室」里的词当人名抽出来时，
        # 回执会让主管看到「会议室：我这边没有这个人」——把地点当成待确认人员，
        # 既噪音又不专业。真实姓名不会包含这些词，直接剔掉。
        requested = [name for name in requested if not _looks_like_place(name)]
        missing = [name for name in requested if name not in set(roster_names)]
        missing_pairs = await self._unschedulable_pairs(missing, positions) if missing else []
        missing_note = self._format_unschedulable(missing_pairs)

        if not names:
            text = self._format_hint(supervisor, roster)
            if missing_note:
                text = f"{missing_note}\n\n{text}"
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor),
                text,
                position_id=primary_position.id if primary_position else None,
                kind="feedback_unparsed",
            )
            await self.events.record(
                "feedback.unparsed",
                actor=Actor.SUPERVISOR,
                object_type="message",
                object_id=message_row.id,
                detail={
                    "text": inbound.text[:500],
                    "roster": roster_names,
                    "unschedulable": missing,
                },
                note="未识别出可排期的面试名单，已回消息说明原因（含不可排期人员）",
            )
            return FeedbackOutcome(
                handled=False,
                action="unparsed",
                reply_text=text,
                detail={"unschedulable": missing},
            )

        if schedule.interview_time is None:
            text = (
                f"{supervisor.title or supervisor.name}，收到名单：{'、'.join(names)}。\n"
                "还差一个面试时间，请回复具体时间，例如「下周三下午 14:00」，我马上发面试通知邮件。"
            )
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor), text, kind="feedback_missing_time"
            )
            await self.events.record(
                "feedback.missing_time",
                actor=Actor.SUPERVISOR,
                object_type="message",
                object_id=message_row.id,
                detail={"names": names},
                note="已向主管追要面试时间（不猜时间，不发错邮件）",
            )
            return FeedbackOutcome(handled=False, action="missing_time", reply_text=text)

        interview_time = to_utc_naive(schedule.interview_time)
        location = (
            schedule.location
            or self.mailbox_config.interview_location
            or "地点待定"
        )

        selected = [c for c in roster if c.name in set(names)]
        grouped: dict[int, list[Candidate]] = {}
        for candidate in selected:
            grouped.setdefault(candidate.position_id or 0, []).append(candidate)

        sent_total = 0
        pending_total = 0
        unchanged_names: list[str] = []
        summary_items: list[dict[str, object]] = []
        failed_items: list[dict[str, str]] = []
        for position_id, group in grouped.items():
            position = await self.session.get(Position, position_id)
            if position is None:
                continue
            deliver: list[Candidate] = []
            for candidate in group:
                from_state = candidate.status
                # 已通知过的候选人再次被排期 = 改期，事件里留痕以便回溯
                is_reschedule = from_state in (
                    CandidateStatus.INTERVIEW_NOTIFIED,
                    CandidateStatus.RESCHEDULE_PENDING,
                )
                # 排期冲突检测（P1-3）：同部门、同一时间点已经排了别人，就不能照排——
                # 冲突争的是主管的时间，所以按部门查；待确认的草稿也算占坑，
                # HR 一点「确认」它们就真发出去。本批次内部多人同一时间不算冲突
                # （主管一句话约一组人见是常态），只跟库里的既有安排对。
                # 撞上的不静默、不强排：列进回执的失败段，让主管换时间或先撤回对方。
                conflicts = await self.candidates.list_interview_conflicts(
                    position.department,
                    interview_time,
                    exclude_ids=[c.id for c in selected],
                )
                if conflicts:
                    clash_names = "、".join(c.name or "未命名" for c in conflicts)
                    when_text = format_interview_time(interview_time, self.settings.timezone)
                    failed_items.append(
                        {
                            "name": candidate.name or "未命名",
                            "reason": (
                                f"{when_text} 已约了 {clash_names}，时间冲突未安排；"
                                "要重叠请先撤回对方的面试，或给TA换个时间"
                            ),
                        }
                    )
                    await self.events.record(
                        "feedback.schedule_conflict",
                        actor=Actor.ROBOT,
                        object_type="candidate",
                        object_id=candidate.id,
                        from_state=from_state,
                        to_state=from_state,
                        detail={
                            "interview_time": interview_time.isoformat(),
                            "conflict_with": [c.id for c in conflicts],
                            "conflict_names": clash_names,
                            "message_id": message_row.id,
                        },
                        note="排期与既有面试冲突，未安排，已在回执中告知主管",
                    )
                    continue
                # 时间没变的重排 = 主管在重复确认，不是改期：不发第二封一样的通知。
                # 2026-11-14 实测：主管连说三遍「林浩然 25 号下午三点」，候选人收了 3 封。
                if is_reschedule and candidate.interview_time == interview_time:
                    unchanged_names.append(candidate.name or "未命名")
                    await self.events.record(
                        "feedback.schedule_unchanged",
                        actor=Actor.SUPERVISOR,
                        object_type="candidate",
                        object_id=candidate.id,
                        from_state=from_state,
                        to_state=from_state,
                        detail={
                            "interview_time": interview_time.isoformat(),
                            "message_id": message_row.id,
                        },
                        note="时间与已发通知一致，未重复发送",
                    )
                    continue
                candidate.status = CandidateStatus.SUPERVISOR_FEEDBACK
                await self.session.flush()
                await self.events.record(
                    "feedback.received",
                    actor=Actor.SUPERVISOR,
                    object_type="candidate",
                    object_id=candidate.id,
                    from_state=from_state,
                    to_state=CandidateStatus.SUPERVISOR_FEEDBACK,
                    detail={
                        "interview_time": interview_time.isoformat(),
                        "location": location,
                        "source": inbound.channel,
                        "message_id": message_row.id,
                        "reschedule": is_reschedule,
                    },
                    note="主管改期" if is_reschedule else "主管确认面试名单与时间",
                )
                deliver.append(candidate)

            if not deliver:
                continue
            results = await self.notification.send_interview_notices(
                deliver, position, interview_time=interview_time, location=location
            )
            for candidate, result in zip(deliver, results):
                if result.pending:
                    pending_total += 1
                elif result.ok:
                    sent_total += 1
                if not result.ok and not result.pending:
                    failed_items.append(
                        {"name": candidate.name or "未命名", "reason": result.detail or "发送失败"}
                    )
                    continue
                # 时间逐人对：candidate.interview_time 是这一位自己落库的时间，
                # 不能拿第一条的时间套给整批（周涛「今天 15:00」曾被写成 11-18）。
                when = candidate.interview_time or interview_time
                summary_items.append(
                    {
                        "name": candidate.name or "未命名",
                        "position_title": position.title,
                        "time": format_interview_time(when, self.settings.timezone),
                        "score": f"{candidate.score:.1f}" if candidate.score else "",
                    }
                )

        # 只有「确认闸门开着」时才需要再问一句；闸门关掉后这里恒为 0，
        # 主管说完就直接排，不再让他确认第二遍。
        if pending_total:
            approval_title = supervisor.title or supervisor.name
            # 指令从哪个渠道来，请示就回哪个渠道：主管在邮箱里发的指令，
            # 飞书那条请示他看不到，面试通知会一直挂成待确认，看着像机器人没反应。
            if inbound.channel == Channel.EMAIL and supervisor.email:
                await self.notification.request_interview_approval_by_email(
                    supervisor.email, supervisor_title=approval_title
                )
            else:
                await self.notification.request_interview_approval(
                    self._approval_open_id(supervisor), supervisor_title=approval_title
                )

        # 排不了的人也要出现在同一条回执里，别让主管以为全都安排了。
        for name, reason in missing_pairs:
            failed_items.append({"name": name, "reason": reason})

        # 一条消息说清所有人 + 各自时间 + 地点，不按岗位拆成多条。
        if summary_items or failed_items:
            await self.notification.send_schedule_summary(
                self._target_user_id(supervisor),
                # 称呼按「这些岗位的直属主管」取，而不是按 open_id 查回来的那条记录：
                # 多个部门共用一个 open_id 时，supervisors 表里只剩最后写入的那一位
                # （王强），技术部的回执就会管张伟叫「王总」。岗位行里存着各自的主管称呼。
                supervisor_title=(
                    getattr(primary_position, "supervisor_title", "")
                    or supervisor.title
                    or supervisor.name
                ),
                items=summary_items,
                location=location,
                draft_mode=pending_total > 0,
                pending_count=pending_total,
                failed=failed_items,
            )
        elif unchanged_names:
            # 全是「时间没变」的人：必须回一句，否则主管说完一片安静，
            # 他会以为指令没被识别，然后换个说法再说一遍——问题从这里开始放大。
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor),
                f"{'、'.join(unchanged_names)} 的面试时间没变（"
                f"{format_interview_time(interview_time, self.settings.timezone)}），"
                "已经发过通知了，这次没有再发一遍。\n要改时间直接说新时间即可。",
                position_id=primary_position.id if primary_position else None,
                kind="schedule_unchanged",
            )

        # 排不了的人已并进上面那条回执的 failed 段，不再单独补发第二条，
        # 否则主管一条指令收到两条消息、还得自己对哪条是结论。

        await self.events.record(
            "feedback.schedule_applied",
            actor=Actor.ROBOT,
            object_type="message",
            object_id=message_row.id,
            detail={
                "names": names,
                "interview_time": interview_time.isoformat(),
                "location": location,
                "notices_sent": sent_total,
                "notices_pending_confirm": pending_total,
                "notices_unchanged": unchanged_names,
                "source": inbound.channel,
            },
            note=(
                f"已按主管安排生成 {sent_total + pending_total} 份面试通知，"
                f"其中 {sent_total} 份已发送、{pending_total} 份待 HR 确认后发送"
                + (f"；{len(unchanged_names)} 人时间未变、未重复发送" if unchanged_names else "")
            ),
        )
        return FeedbackOutcome(
            handled=True,
            action="interview_scheduled",
            detail={
                "candidate_names": names,
                "interview_time": interview_time.isoformat(),
                "location": location,
                "notices_sent": sent_total,
                "notices_pending_confirm": pending_total,
                "notices_unchanged": unchanged_names,
                "unschedulable": missing,
            },
        )

    async def handle_image(self, inbound: InboundMessage, image: bytes) -> FeedbackOutcome:
        """飞书发来一张图（JD 截图）的入口：认人 → 落消息 → 走招聘需求解析。"""
        supervisor = await self._resolve_supervisor(inbound)
        if supervisor is None and _same_actor(self._hr_user_id(inbound), inbound):
            supervisor = await self._any_supervisor()
        if supervisor is None:
            # 发图的人同样需要一句解释（他可能是在发 JD），走同一个冷却逻辑
            reply_text = await self._reply_unknown_sender(inbound)
            return FeedbackOutcome(
                handled=False,
                action="supervisor_unknown",
                reply_text=reply_text,
                detail={"replied": bool(reply_text)},
            )
        await self._record_inbound(inbound, supervisor)
        outcome = await self._handle_job_posting(inbound, supervisor, image=image)
        await self.session.commit()
        return outcome

    #: 主管直接在飞书里发简历的入库来源标记。``_unschedulable_pairs`` 靠它把
    #: 「刚收的简历」解释成「已入库，下一轮派发后可约」，而不是笼统的状态说明。
    FEISHU_FILE_SOURCE = "feishu_file"

    async def handle_file_message(
        self,
        inbound: InboundMessage,
        *,
        file_key: str,
        filename: str,
        size: int = 0,
        download: Callable[[str, str], Awaitable[bytes]] | None = None,
    ) -> FeedbackOutcome:
        """文件消息的完整入口：校验 → 下载 → 入库。webhook 与主动拉群共用。

        校验放在下载之前：超限或格式不支持时只回一句话，不把几十 MB 读进内存。
        ``download`` 由调用方注入（webhook 用 ``FeishuClient.download_resource``，
        主动拉取复用同一个客户端），本服务不直接依赖渠道客户端。
        """
        problem = ""
        data = b""
        suffix = Path(filename).suffix.lower() if filename else ""

        if not file_key:
            problem = "没拿到文件标识，请重新发送"
        elif not filename:
            problem = "没拿到文件名，无法判断格式"
        elif suffix not in RESUME_ATTACHMENT_SUFFIXES:
            problem = f"不支持「{suffix or '无后缀'}」格式"
        elif size > _MAX_FILE_BYTES:
            problem = f"文件约 {size // (1024 * 1024)}MB，超过 20MB 上限"
        elif download is None:
            problem = "系统没有配置文件下载能力"
        else:
            try:
                received = await download(inbound.message_id, file_key)
                if len(received) > _MAX_FILE_BYTES:
                    # 声明大小缺失或说谎时，以实际字节数为准再挡一次。
                    problem = f"文件约 {len(received) // (1024 * 1024)}MB，超过 20MB 上限"
                else:
                    data = received
            except Exception as exc:  # noqa: BLE001 - 下载失败不能把回调打成 500
                logger.warning(
                    "feedback.feishu_file_download_failed",
                    extra=log_extra(
                        message_id=inbound.message_id, filename=filename, error=str(exc)
                    ),
                )
                problem = "文件下载失败，请重新发送"

        return await self.handle_file(inbound, data, filename, problem=problem)

    async def handle_file(
        self,
        inbound: InboundMessage,
        data: bytes,
        filename: str,
        *,
        problem: str = "",
    ) -> FeedbackOutcome:
        """飞书文件消息入口：认人 → 落消息 → 入库 → 回执（**绝不直接排期**）。

        硬约束：刚收到的简历不进入本轮排期池。主管习惯「发完简历顺口说通知张三面试」，
        但这份简历还没经过筛选、也没派发给他，直接排期等于跳过整条质量闸门；
        同条消息里点到刚入库的人时，只回「已入库，下一轮派发后可约」。
        """
        supervisor = await self._resolve_supervisor(inbound)
        if supervisor is None and _same_actor(self._hr_user_id(inbound), inbound):
            supervisor = await self._any_supervisor()
        if supervisor is None:
            # 发文件的人同样需要一句解释（他可能以为机器人会自动收简历）
            reply_text = await self._reply_unknown_sender(inbound)
            return FeedbackOutcome(
                handled=False,
                action="supervisor_unknown",
                reply_text=reply_text,
                detail={"replied": bool(reply_text)},
            )

        open_id = self._target_user_id(supervisor)
        message_row = await self._record_inbound(inbound, supervisor)

        if problem:
            return await self._reject_file(open_id, message_row, problem)
        if not data:
            return await self._reject_file(open_id, message_row, "文件是空的（0 字节）")
        if self.ingestion is None:
            return await self._reject_file(open_id, message_row, "系统没有配置简历入库服务")

        try:
            result = await self.ingestion.ingest_resume_bytes(
                data,
                filename,
                source=self.FEISHU_FILE_SOURCE,
                contact_hint={"sender": inbound.sender_id, "filename": filename},
            )
        except Exception as exc:  # noqa: BLE001 - 单份简历失败不能变成 500
            # 入库内部已经 commit/rollback 过若干次，失败后先把会话恢复到可用状态，
            # 否则紧接着回执写事件会再次抛错，主管那边一个字都收不到。
            await self.session.rollback()
            logger.warning(
                "feedback.feishu_file_ingest_failed",
                extra=log_extra(filename=filename, error=f"{type(exc).__name__}: {exc}"),
            )
            return await self._reject_file(
                open_id, None, f"入库失败（{type(exc).__name__}），请稍后重试或直接发给 HR"
            )

        candidate = result.candidate
        receipt = self._file_receipt(result)
        await self.notification.notify_supervisor(
            open_id,
            receipt,
            position_id=candidate.position_id if candidate else None,
            candidate_id=candidate.id if candidate else None,
            kind="resume_file_ingested",
        )
        await self.events.record(
            "feedback.resume_file_ingested",
            actor=Actor.SUPERVISOR,
            object_type="candidate",
            object_id=candidate.id if candidate else None,
            detail={
                "filename": filename,
                "duplicate": result.is_duplicate,
                "position_code": result.position_code,
                "note": result.note,
            },
            note="主管通过飞书发来简历，已入库（本轮不排期）",
        )
        await self.session.commit()

        text = (inbound.text or "").strip()
        if not text:
            return FeedbackOutcome(
                handled=True,
                action="resume_file_ingested",
                detail={
                    "filename": filename,
                    "duplicate": result.is_duplicate,
                    "position_code": result.position_code,
                },
                reply_text=receipt,
            )

        if result.created and candidate and candidate.name and candidate.name in text:
            # 这是本功能的红线：点名的是刚入库的新人 → 只入库，不排期。
            return FeedbackOutcome(
                handled=True,
                action="resume_file_ingested",
                detail={
                    "filename": filename,
                    "position_code": result.position_code,
                    "deferred": True,
                },
                reply_text=receipt,
            )

        # 同条消息还点了别人（或重复投递的老候选人）：按正常文本流程再走一遍，
        # 复用已记录的入站消息，避免同一条消息在库里出现两行。
        routed = await self.handle(inbound, message_row=message_row)
        merged = f"{receipt}\n\n{routed.reply_text}" if routed.reply_text else receipt
        return FeedbackOutcome(
            handled=routed.handled,
            action=routed.action,
            detail={
                **routed.detail,
                "resume_file": {
                    "filename": filename,
                    "duplicate": result.is_duplicate,
                    "position_code": result.position_code,
                },
            },
            reply_text=merged,
        )

    @staticmethod
    def _file_receipt(result: IngestOutcome) -> str:
        candidate = result.candidate
        if candidate is None:
            return "这份简历没读出来，请重新发一次，或直接发给 HR。"
        name = candidate.name or "这位候选人"
        if result.is_duplicate:
            return f"「{name}」之前已经收过这份简历，本次不重复入库。"
        place = (
            f"已归入职位「{result.position_code}」"
            if result.position_code
            else "已入库，但还没归到具体职位，HR 会人工分配"
        )
        return f"已收到「{name}」的简历，{place}。\n本轮名单不变；下一轮派发后可约面试。"

    async def _reject_file(
        self, open_id: str, message_row: Message | None, reason: str
    ) -> FeedbackOutcome:
        text = (
            f"这份简历没有收下：{reason}。\n"
            "请重发 PDF / Word / 文本格式的简历，单份不超过 20MB。"
        )
        await self.notification.notify_supervisor(open_id, text, kind="resume_file_rejected")
        await self.events.record(
            "feedback.resume_file_rejected",
            actor=Actor.SUPERVISOR,
            object_type="message",
            object_id=message_row.id if message_row else None,
            detail={"reason": reason},
            note="飞书发来的简历文件未入库，已回消息说明原因",
        )
        await self.session.commit()
        return FeedbackOutcome(
            handled=False,
            action="resume_file_rejected",
            detail={"reason": reason},
            reply_text=text,
        )

    # ------------------------------------------------- 场景 B0：新增部门
    async def _try_new_department(self, inbound: InboundMessage) -> FeedbackOutcome | None:
        """「新增部门：市场部，主管王芳，岗位……」→ 暂存部门草稿，等 HR 确认。

        排在认人之前：申请人通常还没绑定，先认人会被回一句「没认出您」，
        新部门永远建不出来。真正防止误建的是后面的 HR 确认，不是身份识别。
        """
        from service.department_intake import DepartmentIntakeError, DepartmentIntakeService

        text = (inbound.text or "").strip()
        if not text or "部门" not in text:
            return None
        if not any(word in text for word in ("新增", "新建", "创建", "添加", "开个", "开一个", "新部门")):
            return None

        intake = DepartmentIntakeService(settings=self.settings, llm=self.llm)
        try:
            draft = await intake.parse(text)
        except DepartmentIntakeError as exc:
            reply = str(exc)
            await self.notification.notify_supervisor(
                inbound.sender_id, reply, chat_id=inbound.thread_id, kind="department_intake_failed"
            )
            return FeedbackOutcome(
                handled=False, action="department_intake_failed", reply_text=reply
            )

        if any(d.name == draft.name for d in self.settings.load_company_config().departments):
            reply = (
                f"「{draft.name}」已经存在。要新增岗位请直接说：\n"
                f"「新增岗位：<岗位名>，{draft.name}，要求……」"
            )
            await self.notification.notify_supervisor(
                inbound.sender_id, reply, chat_id=inbound.thread_id, kind="department_exists"
            )
            return FeedbackOutcome(handled=False, action="department_exists", reply_text=reply)

        # 一个飞书号只能管一个部门：申请人已经绑在别的部门时，先拦住，
        # 否则确认阶段会撞唯一索引，整次操作回滚。
        holder = await self.session.execute(
            select(Supervisor).where(Supervisor.bound_open_id == inbound.sender_id).limit(1)
        )
        current = holder.scalars().first()
        if current is not None and current.code != draft.name:
            reply = (
                f"你已经绑定{current.department or current.code}，一个账号只能管一个部门。\n"
                "请先解绑原部门，或换一位新部门主管来发起。"
            )
            await self.notification.notify_supervisor(
                inbound.sender_id, reply, chat_id=inbound.thread_id, kind="department_bind_conflict"
            )
            return FeedbackOutcome(
                handled=False, action="department_bind_conflict", reply_text=reply
            )

        hr_open_id = self._hr_user_id(inbound)
        draft.applicant_open_id = inbound.sender_id or ""
        draft.chat_id = inbound.thread_id or ""
        draft.applicant_is_hr = bool(hr_open_id and _same_actor(hr_open_id, inbound))
        try:
            path = intake.stage(draft)
        except OSError as exc:
            reply = f"{draft.name}创建失败：部门草稿保存异常（{exc}）。现有配置没有改动。"
            await self.notification.notify_supervisor(
                inbound.sender_id, reply, chat_id=inbound.thread_id, kind="department_intake_failed"
            )
            return FeedbackOutcome(
                handled=False, action="department_intake_failed", reply_text=reply
            )

        reply = intake.describe_pending(draft)
        await self.notification.notify_supervisor(
            inbound.sender_id, reply, chat_id=draft.chat_id, kind="department_intake_confirm"
        )
        if hr_open_id:
            await self.notification.notify_supervisor(
                hr_open_id,
                intake.describe_for_hr(draft),
                kind="department_intake_confirm",
            )
        await self.events.record(
            "department.intake_staged",
            actor=Actor.HR if draft.applicant_is_hr else Actor.SUPERVISOR,
            object_type="department",
            object_id=None,
            detail={
                "name": draft.name,
                "supervisor": draft.supervisor_name,
                "position": draft.position.code,
                "file": str(path),
                "chat_id": draft.chat_id,
            },
            note=f"收到新增部门申请，已暂存待 HR 确认：{draft.name}",
        )
        return FeedbackOutcome(
            handled=True,
            action="department_intake_staged",
            detail={"name": draft.name, "file": str(path)},
            reply_text=reply,
        )

    async def _handle_department_decision(
        self, inbound: InboundMessage, supervisor: Supervisor, message_row: Message
    ) -> FeedbackOutcome | None:
        """HR 回复「确认部门 / 取消部门」，让新增部门草稿生效或作废。"""
        from service.department_intake import DepartmentIntakeService

        text = (inbound.text or "").strip()
        if not text:
            return None
        confirm = bool(_DEPARTMENT_CONFIRM_RE.search(text))
        cancel = bool(_DEPARTMENT_CANCEL_RE.search(text))
        if not confirm and not cancel:
            return None

        intake = DepartmentIntakeService(settings=self.settings, llm=self.llm)
        if not intake.staged_codes():
            return None  # 没有部门草稿，不抢别的「确认」

        hr_open_id = self._hr_user_id(inbound)
        if not hr_open_id or not _same_actor(hr_open_id, inbound):
            reply = "只有 HR 可以确认新增部门。"
            await self.notification.notify_supervisor(
                inbound.sender_id, reply, chat_id=inbound.thread_id, kind="department_decision_forbidden"
            )
            return FeedbackOutcome(
                handled=False, action="department_decision_forbidden", reply_text=reply
            )

        code = intake.latest_staged_code()
        draft = intake.load_staged(code) if code else None
        if draft is None:
            reply = "那份待确认的新增部门我找不到了（可能已经处理过）。请重新发一次部门信息。"
            await self.notification.notify_supervisor(
                hr_open_id, reply, kind="department_decision_missing"
            )
            return FeedbackOutcome(
                handled=False, action="department_decision_missing", reply_text=reply
            )

        if cancel:
            intake.discard(code)
            reply = f"已取消，{draft.name}没有创建，现有部门和岗位都没动。"
            await self.notification.notify_supervisor(
                hr_open_id, reply, kind="department_intake_discarded"
            )
            await self.events.record(
                "department.intake_discarded",
                actor=Actor.HR,
                object_type="message",
                object_id=message_row.id,
                detail={"name": draft.name},
                note=f"HR 作废了新增部门草稿：{draft.name}",
            )
            return FeedbackOutcome(
                handled=True, action="department_intake_discarded", reply_text=reply
            )

        # 确认前再查一次：从暂存到确认之间，申请人可能已经绑到别的部门。
        holder = await self.session.execute(
            select(Supervisor)
            .where(Supervisor.bound_open_id == draft.applicant_open_id)
            .limit(1)
        )
        current = holder.scalars().first()
        if (
            draft.applicant_open_id
            and not draft.applicant_is_hr
            and current is not None
            and current.code != draft.name
        ):
            reply = (
                f"创建失败：{draft.supervisor_name}已经绑定"
                f"{current.department or current.code}，一个账号只能管一个部门。"
            )
            await self.notification.notify_supervisor(
                hr_open_id, reply, kind="department_bind_conflict"
            )
            return FeedbackOutcome(
                handled=False, action="department_bind_conflict", reply_text=reply
            )

        try:
            path = intake.commit(draft)
        except OSError as exc:
            reply = f"{draft.name}创建失败：配置文件写入异常（{exc}）。现有配置没有改动。"
            await self.notification.notify_supervisor(
                hr_open_id, reply, kind="department_created_failed"
            )
            return FeedbackOutcome(
                handled=False, action="department_created_failed", reply_text=reply
            )
        await self.positions.sync_from_config(
            self.settings.load_company_config(), channel=self.settings.chat_channel
        )
        row = await self.session.execute(
            select(Supervisor).where(Supervisor.code == draft.name).limit(1)
        )
        supervisor_row = row.scalars().first()
        # 申请人是主管本人时，当前群就是部门群；HR 发起时当前群是 HR 群，
        # 不能把它当部门群记下来，仍由被点名的主管在部门群完成绑定。
        bound = not draft.applicant_is_hr
        if supervisor_row is not None:
            supervisor_row.name = draft.supervisor_name
            supervisor_row.title = draft.supervisor_title or draft.supervisor_name
            supervisor_row.department = draft.name
            if draft.supervisor_email:
                supervisor_row.email = draft.supervisor_email
            if draft.chat_id and bound:
                supervisor_row.chat_id = draft.chat_id
            # 申请人不是 HR 时，把他直接绑成新部门主管；HR 发起时留空，
            # 由被点名的主管在本群说「绑定<部门>」完成。
            if draft.applicant_open_id and bound:
                supervisor_row.bound_open_id = draft.applicant_open_id
            await self.session.flush()

        created_text = intake.describe_created(draft, bound=bound)
        if bound:
            await self.notification.notify_supervisor(
                supervisor_row.effective_open_id if supervisor_row is not None else "",
                created_text,
                chat_id=draft.chat_id,
                kind="department_created",
            )
        await self.notification.notify_supervisor(
            hr_open_id,
            created_text
            if not bound
            else (
                f"{draft.name}已创建。主管：{draft.supervisor_name}；"
                f"岗位：{draft.position.title}；群：{draft.chat_id or '未记录'}。"
            ),
            kind="department_created",
        )
        await self.events.record(
            "department.created",
            actor=Actor.HR,
            object_type="department",
            object_id=None,
            detail={
                "name": draft.name,
                "supervisor": draft.supervisor_name,
                "position": draft.position.code,
                "file": str(path),
                "chat_id": draft.chat_id,
            },
            note=f"HR 确认新增部门：{draft.name}",
        )
        return FeedbackOutcome(
            handled=True,
            action="department_created",
            detail={"name": draft.name, "file": str(path)},
            reply_text=created_text,
        )

    # ------------------------------------------------- 场景 B1：主管发招聘需求
    async def _handle_job_posting(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        image: bytes | None = None,
    ) -> FeedbackOutcome:
        """主管发 JD（文字或截图）→ 解析成岗位配置，**先暂存**，等主管确认再生效。

        为什么不在这一步直接生效（2026-11-14 加）：模型偶尔会把「五年经验」抽成
        一条奇怪的硬条件，或把「改要求」抽成一个新岗位；直接落盘的话下一轮收简历
        就按错的规则筛，而 HR 以为自己只是「随口说了一句」。多一步确认，
        错的成本从「筛错一整批」降到「回一句取消」。
        """
        from service.job_intake import JobIntakeError, JobIntakeService, describe_pending

        intake = JobIntakeService(settings=self.settings, llm=self.llm)
        try:
            position = (
                await intake.parse_image(image)
                if image is not None
                else await intake.parse(inbound.text)
            )
        except JobIntakeError as exc:
            text = str(exc)
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor), text, kind="job_intake_failed"
            )
            return FeedbackOutcome(handled=False, action="job_intake_failed", reply_text=text)

        # 同 code 说明这是在改一个已有的岗位，确认文案要说「修改」而不是「新增」，
        # 否则主管会以为多了一个岗位，确认后发现旧的不见了。
        exists = any(p.code == position.code for p in self.settings.load_company_config().positions)
        path = intake.stage(position)
        # 模型偶发失败时结果是规则拼的，确认文案要如实说明（intake.last_source）
        text = describe_pending(position, exists=exists, source=intake.last_source)
        await self.notification.notify_supervisor(
            supervisor.effective_open_id, text, kind="job_intake_confirm"
        )
        await self.events.record(
            "position.intake_staged",
            actor=Actor.SUPERVISOR,
            object_type="position",
            object_id=None,
            detail={
                "code": position.code,
                "title": position.title,
                "file": str(path),
                "replaces_existing": exists,
                "source": intake.last_source,
            },
            note=f"主管发来招聘需求，已暂存待确认：{position.title}",
        )
        return FeedbackOutcome(
            handled=True,
            action="job_intake_staged",
            detail={
                "code": position.code,
                "file": str(path),
                "replaces_existing": exists,
                "source": intake.last_source,
            },
            reply_text=text,
        )

    # --------------------------------------- 场景 B1b：岗位草稿的确认 / 作废
    async def _handle_job_intake_decision(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        message_row: Message,
        *,
        pending_notices: int = 0,
    ) -> FeedbackOutcome | None:
        """HR 回复「确认岗位 / 取消岗位」时，让暂存的草稿生效或作废。

        返回 ``None`` 表示这条消息不是岗位确认，交回原有流程。

        关键词优先级（刻意这样排，避免和面试通知的「确认」打架）：
        - 带「岗位」二字（确认岗位 / 取消岗位）→ 一律归岗位，优先级最高；
        - 单独一个「确认」→ 只有**当前没有待发面试通知**时才归岗位，
          否则保持既有行为（归面试通知），不动已跑通的审批路径。
        """
        from service.job_intake import JobIntakeService, describe

        text = (inbound.text or "").strip()
        if not text:
            return None

        intake = JobIntakeService(settings=self.settings, llm=self.llm)
        if not intake.staged_codes():
            return None  # 没有待确认的岗位，别抢别人的「确认」

        explicit_confirm = bool(_JOB_CONFIRM_RE.search(text))
        explicit_cancel = bool(_JOB_CANCEL_RE.search(text))
        if explicit_confirm:
            decision = "confirm"
        elif explicit_cancel:
            decision = "cancel"
        elif _CANCEL_NOTICE_RE.search(text):
            decision = "cancel"
        elif _CONFIRM_NOTICE_RE.search(text) and not pending_notices:
            decision = "confirm"
        else:
            return None

        # 待确认可能不止一份：只取最近一次录入的那份（HR 说「确认」时脑子里就是它）
        code = intake.latest_staged_code()
        position = intake.load_staged(code)
        if position is None:
            text = "那份待确认的岗位草稿我找不到了（可能已经处理过）。把要求再发我一遍，我重新确认一次。"
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor), text, kind="job_intake_missing"
            )
            return FeedbackOutcome(handled=False, action="job_intake_missing", reply_text=text)

        if decision == "cancel":
            intake.discard(code)
            text = f"已作废「{position.title}」，现有在招岗位一个都没动。"
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor), text, kind="job_intake_discarded"
            )
            await self.events.record(
                "position.intake_discarded",
                actor=Actor.HR,
                object_type="message",
                object_id=message_row.id,
                detail={"code": code, "title": position.title, "text": text[:200]},
                note=f"HR 作废了待确认的岗位草稿：{position.title}",
            )
            return FeedbackOutcome(
                handled=True, action="job_intake_discarded", detail={"code": code}, reply_text=text
            )

        # 确认：写正式草稿 → 立刻同步进数据库（HR 不用等下一轮才在职位列表里看到）
        path = intake.commit(position)
        await self.positions.sync_from_config(
            self.settings.load_company_config(), channel=self.settings.chat_channel
        )
        text = describe(position)
        await self.notification.notify_supervisor(
            supervisor.effective_open_id, text, kind="job_intake"
        )
        await self.events.record(
            "position.intaken",
            actor=Actor.HR,
            object_type="position",
            object_id=None,
            detail={"code": position.code, "title": position.title, "file": str(path)},
            note=f"HR 确认录入岗位：{position.title}",
        )
        return FeedbackOutcome(
            handled=True,
            action="job_intake",
            detail={"code": position.code, "file": str(path)},
            reply_text=text,
        )

    # ------------------------------------------------- 场景 B2：筛选前 N 份
    async def _handle_screen_top(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        positions: Sequence[Position],
        plan: AgentPlan,
        message_row: Message,
    ) -> FeedbackOutcome:
        """「筛 5 份」：按分数取前 N 份，回一份带简历链接的短名单。"""
        limit = min(max(plan.count or 5, 1), 20)
        # 已派发给主管的也算「可筛」：HR 常说「先给我挑 5 份」，此时简历早已发出去
        rows = await self.candidates.list_active_for_positions(
            [p.id for p in positions],
            statuses=[
                CandidateStatus.RECEIVED,
                CandidateStatus.SCREENED_PASSED,
                CandidateStatus.DISPATCHED,
                CandidateStatus.SUPERVISOR_FEEDBACK,
            ],
        )
        rows = sorted(rows, key=lambda c: c.score or 0, reverse=True)[:limit]

        if not rows:
            text = "现在没有待筛的简历，最近一批已经发给你了。"
            await self.notification.notify_supervisor(supervisor.effective_open_id, text, kind="screen_empty")
            return FeedbackOutcome(handled=True, action="screen_empty", reply_text=text)

        base = self.settings.public_base_url.rstrip("/")
        lines = [f"挑出 {len(rows)} 份（按分数）："]
        for index, candidate in enumerate(rows, start=1):
            bits = "·".join(
                x for x in (candidate.education_level, candidate.school, _years_label(candidate)) if x
            )
            lines.append(f"{index}. {candidate.name} {round(candidate.score or 0, 1)}｜{bits}")
            lines.append(f"   {base}/api/v1/recruitment/candidates/{candidate.id}/resume")
        lines.append("看中谁，直接说「通知张三、李四，下周三下午两点」。")
        text = "\n".join(lines)

        for candidate in rows:
            if candidate.status == CandidateStatus.RECEIVED:
                candidate.status = CandidateStatus.SCREENED_PASSED
                await self.events.record(
                    "candidate.screened_on_demand",
                    actor=Actor.SUPERVISOR,
                    object_type="candidate",
                    object_id=candidate.id,
                    from_state=CandidateStatus.RECEIVED,
                    to_state=CandidateStatus.SCREENED_PASSED,
                    detail={"limit": limit, "source": inbound.channel},
                    note=f"按主管要求挑出前 {limit} 份",
                )
        await self.notification.notify_supervisor(
            supervisor.effective_open_id, text, kind="screen_top"
        )
        return FeedbackOutcome(
            handled=True,
            action="screen_top",
            detail={"count": len(rows), "candidate_ids": [c.id for c in rows]},
            reply_text=text,
        )

    # ------------------------------------------------------- 场景 C：淘汰（自然语言）
    async def _pending_batch_reject(self, sender: str) -> Event | None:
        """找这个人最近一条尚未处理的「批量淘汰待确认」事件。"""
        rows = (
            await self.session.execute(
                select(Event)
                .where(Event.action == "feedback.reject_confirm_required")
                .order_by(Event.id.desc())
                .limit(20)
            )
        ).scalars().all()
        decisions = (
            await self.session.execute(
                select(Event).where(
                    Event.action.in_(
                        ("feedback.reject_applied", "feedback.reject_cancelled")
                    )
                )
            )
        ).scalars().all()
        decided = {int((event.detail or {}).get("request_event_id") or 0) for event in decisions}
        for event in rows:
            detail = event.detail or {}
            if str(detail.get("sender") or "") != sender:
                continue
            if event.id in decided:
                continue
            return event
        return None

    async def _apply_reject(
        self,
        names: Sequence[str],
        positions: Sequence[Position],
        inbound: InboundMessage,
        message_row: Message,
        *,
        request_event_id: int | None = None,
    ) -> list[str]:
        """按姓名把该主管职位下的人标记为淘汰；不触发任何外发。"""
        pool: dict[int, Candidate] = {}
        for position in positions:
            for candidate in await self.candidates.list_by_position(position.id):
                pool[candidate.id] = candidate

        rejected: list[str] = []
        for candidate in pool.values():
            if candidate.name not in names:
                continue
            if candidate.status == CandidateStatus.SCREENED_REJECTED:
                continue
            from_state = candidate.status
            candidate.status = CandidateStatus.SCREENED_REJECTED
            await self.session.flush()
            await self.events.record(
                "candidate.rejected",
                actor=Actor.SUPERVISOR,
                object_type="candidate",
                object_id=candidate.id,
                from_state=from_state,
                to_state=CandidateStatus.SCREENED_REJECTED,
                detail={
                    "by": inbound.sender_id,
                    "channel": inbound.channel,
                    "text": inbound.text[:200],
                    "request_event_id": request_event_id,
                },
                note="主管判定不合适，已从流程中移除（未通知候选人）",
            )
            rejected.append(candidate.name)

        await self.events.record(
            "feedback.reject_applied",
            actor=Actor.ROBOT,
            object_type="message",
            object_id=message_row.id,
            detail={"rejected": rejected, "request_event_id": request_event_id},
            note=f"按主管指令淘汰 {len(rejected)} 人",
        )
        return rejected

    async def _handle_batch_reject_decision(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        positions: Sequence[Position],
        message_row: Message,
    ) -> FeedbackOutcome | None:
        """主管回复「确认淘汰 / 取消淘汰」，处理批量淘汰的二次确认。"""
        text = (inbound.text or "").strip()
        confirm = "确认淘汰" in text
        cancel = "取消淘汰" in text
        if not confirm and not cancel:
            return None

        request_event = await self._pending_batch_reject(inbound.sender_id)
        if request_event is None:
            return None

        detail = request_event.detail or {}
        names = [str(name) for name in (detail.get("names") or []) if str(name).strip()]
        if cancel and not confirm:
            await self.events.record(
                "feedback.reject_cancelled",
                actor=Actor.SUPERVISOR,
                object_type="message",
                object_id=message_row.id,
                detail={"request_event_id": request_event.id, "names": names},
                note="主管取消批量淘汰",
            )
            reply = f"已取消，{'、'.join(names)} 仍保留在流程中。"
            await self.notification.notify_supervisor(
                supervisor.effective_open_id or inbound.sender_id, reply, kind="reject_cancelled"
            )
            return FeedbackOutcome(
                handled=True, action="reject_cancelled", detail={"names": names}, reply_text=reply
            )

        rejected = await self._apply_reject(
            names, positions, inbound, message_row, request_event_id=request_event.id
        )
        reply = (
            f"已把 {'、'.join(rejected) or '（名单已变化）'} 标记为淘汰，不会再进入面试安排。\n"
            "按项目口径，系统不会给候选人发任何淘汰通知。"
        )
        await self.notification.notify_supervisor(
            supervisor.effective_open_id or inbound.sender_id, reply, kind="reject_applied"
        )
        return FeedbackOutcome(
            handled=True, action="candidate_rejected", detail={"rejected": rejected}, reply_text=reply
        )

    async def _handle_reject(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        active: Sequence[Candidate],
        plan: AgentPlan,
        message_row: Message,
        positions: Sequence[Position] = (),
    ) -> FeedbackOutcome:
        """主管说「张三不要了」——只改状态、记事件，不给候选人发任何邮件。

        产品口径：本项目不发感谢信/淘汰通知，所以这里绝不触发外发。
        「淘汰」可能针对刚筛选通过、还没发主管的人，所以候选池要覆盖
        该主管职位下所有未被淘汰的人，而不只是可排期状态。
        """
        pool: dict[int, Candidate] = {c.id: c for c in active}
        for position in positions:
            for candidate in await self.candidates.list_by_position(position.id):
                pool[candidate.id] = candidate
        candidates = [
            c for c in pool.values() if c.status != CandidateStatus.SCREENED_REJECTED
        ]
        known = {c.name for c in candidates if c.name}
        names = [name for name in plan.names if name in known]
        if not names:
            listing = "、".join(c.name for c in candidates[:8]) or "（当前没有候选人）"
            text = (
                f"{supervisor.title or supervisor.name}，要淘汰哪位？\n"
                f"当前未淘汰的候选人：{listing}\n"
                "直接回「淘汰张三」就行。"
            )
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor), text, kind="reject_need_name"
            )
            await self.events.record(
                "feedback.reject_unparsed",
                actor=Actor.SUPERVISOR,
                object_type="message",
                object_id=message_row.id,
                detail={"text": inbound.text[:200], "roster": sorted(known)},
                note="淘汰指令里没有匹配到名单内的人",
            )
            return FeedbackOutcome(handled=False, action="reject_need_name", reply_text=text)

        # G-07 高危动作二次确认：一次淘汰达到阈值时，先回一条确认请求。
        threshold = max(1, int(self.settings.batch_reject_confirm_threshold or 1))
        if threshold > 1 and len(names) >= threshold and "确认淘汰" not in inbound.text:
            request = await self.events.record(
                "feedback.reject_confirm_required",
                actor=Actor.SUPERVISOR,
                object_type="message",
                object_id=message_row.id,
                detail={"names": names, "sender": inbound.sender_id, "text": inbound.text[:200]},
                note="批量淘汰达到阈值，等待主管二次确认",
            )
            text = (
                f"将一次性淘汰 {len(names)} 人：{'、'.join(names)}。\n"
                "这是不可自动恢复的操作（HR 仍可人工捞回）。\n"
                "确认请回复「确认淘汰」，取消请回复「取消淘汰」。"
            )
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor), text, kind="reject_confirm_required"
            )
            return FeedbackOutcome(
                handled=True,
                action="reject_confirm_required",
                detail={"names": names, "request_event_id": request.id},
                reply_text=text,
            )

        rejected = await self._apply_reject(names, positions, inbound, message_row)
        reply = (
            f"已把 {'、'.join(rejected) or '（名单已变化）'} 标记为淘汰，不会再进入面试安排。\n"
            "按项目口径，系统不会给候选人发任何淘汰通知。"
        )
        await self.notification.notify_supervisor(
            supervisor.effective_open_id, reply, kind="reject_applied"
        )
        return FeedbackOutcome(
            handled=True,
            action="candidate_rejected",
            detail={"rejected": rejected},
            reply_text=reply,
        )

    def _schedule_from_plan(self, plan: AgentPlan) -> InterviewScheduleSchema | None:
        """把路由阶段抽到的槽位转成排期结构。

        时间原样交给 ``parse_chinese_datetime`` 解析（模型只负责抄原文，不换算日期）；
        解析不出来时 ``interview_time`` 为 None，下游会追问时间而不是瞎猜。
        """
        if not plan.names:
            return None
        parsed = (
            parse_chinese_datetime(
                plan.time_text, now=now_local(self.settings.timezone), tz=self.settings.timezone
            )
            if plan.time_text
            else None
        )
        return InterviewScheduleSchema(
            candidate_names=list(plan.names),
            interview_time=parsed,
            location=plan.location,
            confidence=plan.confidence or 0.6,
            method="llm",
            source_quotes=[
                SourceQuote(
                    field="candidate_names",
                    quote=plan.time_text or "、".join(plan.names),
                )
            ],
        )

    # ------------------------------------------------------------ 场景 A：改期
    def _looks_like_reschedule_decision(self, text: str, pending: Sequence[Candidate]) -> bool:
        names = [c.name for c in pending if c.name]
        if any(name in text for name in names):
            return True
        if parse_chinese_datetime(text, now=now_local(self.settings.timezone), tz=self.settings.timezone):
            return True
        return any(word in text for word in _APPROVAL_WORDS)

    async def _handle_reschedule_decision(
        self,
        inbound: InboundMessage,
        supervisor: Supervisor,
        positions: Sequence[Position],
        pending: Sequence[Candidate],
        message_row: Message,
    ) -> FeedbackOutcome:
        named = [c for c in pending if c.name and c.name in inbound.text]
        targets = named or list(pending)
        proposed = parse_chinese_datetime(
            inbound.text, now=now_local(self.settings.timezone), tz=self.settings.timezone
        )
        approved = any(word in inbound.text for word in _APPROVAL_WORDS)

        if proposed is None and not approved:
            text = (
                f"{supervisor.title or supervisor.name}，候选人 "
                f"{'、'.join(c.name for c in targets)} 申请改期。\n"
                "请直接回复新的时间（例如「改到周四下午 3 点」）或回复「同意」按候选人提议的时间安排。"
            )
            await self.notification.notify_supervisor(
                self._target_user_id(supervisor), text, kind="reschedule_need_decision"
            )
            return FeedbackOutcome(handled=False, action="reschedule_need_decision", reply_text=text)

        confirmed = 0
        applied: list[datetime] = []
        receipt_title = supervisor.title or supervisor.name
        for candidate in targets:
            new_time = to_utc_naive(proposed) if proposed else await self._proposed_time(candidate)
            if new_time is None:
                continue
            applied.append(new_time)
            position = await self.session.get(Position, candidate.position_id)
            if position is None:
                continue
            # 称呼跟着岗位走：共用 open_id 时 supervisors 表里只剩一位，会叫错人
            receipt_title = getattr(position, "supervisor_title", "") or receipt_title
            old_time = candidate.interview_time
            result = await self.notification.send_reschedule_confirmation(
                candidate,
                position,
                new_time=new_time,
                old_time=old_time,
                location=candidate.interview_location or self.mailbox_config.interview_location,
            )
            if result.ok:
                confirmed += 1
            await self.events.record(
                "candidate.reschedule_confirmed",
                actor=Actor.ROBOT,
                object_type="candidate",
                object_id=candidate.id,
                from_state=CandidateStatus.RESCHEDULE_PENDING,
                to_state=CandidateStatus.INTERVIEW_NOTIFIED,
                detail={
                    "new_time": new_time.isoformat(),
                    "old_time": old_time.isoformat() if old_time else None,
                    "approved_by_supervisor": True,
                },
                note="主管确认改期，已补发确认邮件",
            )

        await self.notification.notify_supervisor(
            supervisor.effective_open_id,
            (
                f"{receipt_title}，已按您的时间调整并通知候选人："
                f"{'、'.join(c.name for c in targets)}"
                f"（{format_interview_time(applied[0] if applied else None, self.settings.timezone)}）。"
            ),
            kind="reschedule_confirmed_receipt",
        )
        return FeedbackOutcome(
            handled=True,
            action="reschedule_confirmed",
            detail={"candidates": [c.name for c in targets], "confirmed": confirmed},
        )

    # ------------------------------------------------------------------ 工具
    async def _proposed_time(self, candidate: Candidate) -> datetime | None:
        events = await self.events.list_for_object("candidate", candidate.id)
        for event in reversed(events):
            if event.action == "candidate.reply.reschedule":
                raw = (event.detail or {}).get("proposed_time")
                if raw:
                    try:
                        return datetime.fromisoformat(raw)
                    except ValueError:
                        continue
        return None

    def _schedule_from_card(self, inbound: InboundMessage) -> InterviewScheduleSchema | None:
        if inbound.kind != "card_action" or not inbound.action:
            return None
        names = inbound.action.get("candidate_names") or inbound.action.get("names") or []
        if isinstance(names, str):
            names = [chunk for chunk in names.replace("，", ",").split(",") if chunk]
        raw_time = inbound.action.get("interview_time") or inbound.action.get("time")
        parsed_time = (
            parse_chinese_datetime(str(raw_time), now=now_local(self.settings.timezone), tz=self.settings.timezone)
            if raw_time
            else None
        )
        if not names and not parsed_time:
            return None
        return InterviewScheduleSchema(
            candidate_names=[str(name) for name in names],
            interview_time=parsed_time,
            location=str(inbound.action.get("location") or ""),
            confidence=0.95,
            source_quotes=[SourceQuote(field="card_action", quote=str(inbound.action)[:200])],
            method="rule",
        )

    async def _names_mentioned(
        self, text: str, positions: Sequence[Position]
    ) -> list[str]:
        """从主管原话里找人名：库里认得的 + 与他并列但库里没有的。

        只在模型与规则都没抽出结构化名单时才兜底：主管写「把李四挪到下周」
        这类没有标准句式的句子时，也要能用真实姓名把「他为什么排不了」
        讲清楚，而不是回一句通用格式提示让人自己猜。

        第二个来源（``_unknown_names_beside``）是 2026-11-14 补的：主管写
        「【周涛，张三】今天下午 3 点」时，模型只抽出周涛，张三就彻底消失——
        主管以为两个都安排了。与已识别人名**并列出现**的词要带出来，
        让上层回一句「张三我这边没有这个人」。
        """
        if not text:
            return []
        position_ids = [p.id for p in positions if p.id]
        if not position_ids:
            return []
        result = await self.session.execute(
            select(Candidate.name).where(
                Candidate.position_id.in_(position_ids), Candidate.name != ""
            )
        )
        known = {name for name in result.scalars().all() if name}
        if not known:
            return []
        # 长名字优先：「张三丰」命中后不再重复计一个「张三」
        hits = [name for name in sorted(known, key=len, reverse=True) if name in text]
        if not hits:
            return []
        return hits + self._unknown_names_beside(text, hits)

    #: 并列片段里出现这些词时不算人名（避免把「下午三点」当成候选人）
    _NOT_A_NAME = frozenset(
        {
            "今天", "明天", "后天", "昨天", "下周", "本周", "这周", "下月",
            "上午", "下午", "晚上", "中午", "早上", "时间", "地点", "面试",
            "通知", "安排", "可以", "即可", "我们", "他们", "你们", "简历",
            "候选", "名单", "麻烦", "辛苦", "谢谢", "收到",
        }
    )

    #: 剥掉已知人名后，残留词只要含这些字就判定不是姓名（多为动词/介词）
    _NON_NAME_CHARS = frozenset("请于在把给让和跟到来去的了就还再又都也才被将对于与及或但是")

    #: 四字姓名基本只出现在复姓里（欧阳/司马/上官…）。用来挡「其它不变」这种
    #: 四字短语被当成姓名：宁可罕见地漏掉一个四字姓名，也不要每天给主管
    #: 回一句「其它不变：我这边没有这个人」。
    _COMPOUND_SURNAMES = (
        "欧阳", "司马", "上官", "诸葛", "东方", "皇甫", "尉迟", "公孙", "慕容",
        "司徒", "令狐", "宇文", "长孙", "轩辕", "夏侯", "闻人", "赫连", "澹台",
        "公冶", "濮阳", "淳于", "单于", "太叔", "申屠", "仲孙", "钟离", "拓跋",
        "百里", "呼延", "东郭", "南门", "西门", "南宫", "第五", "梁丘", "左丘",
    )

    @classmethod
    def _unknown_names_beside(cls, text: str, known_hits: Sequence[str]) -> list[str]:
        """找出与已识别人名并列、但库里没有的姓名片段。

        只收「同一并列组里已经有认得的人」这种高置信场景：
        「【周涛，张三】」→ 周涛认得 → 张三收录；
        「通知赵敏，陈静下周三下午两点」→ 剥掉赵敏后剩「通知」，不是人名，丢弃。
        """
        if not text or not known_hits:
            return []

        # 1) 括号里的并列名单最可靠，先处理
        groups: list[list[str]] = []
        for inner in re.findall(r"[【\[（(]([^】\]）)]+)[】\]）)]", text):
            groups.append(re.split(r"[，,、/和及与\s]+", inner))
        # 2) 整句按并列分隔符切；**不按空格切**。
        # 按空格切会把「26 号上午 10 点」切成「26 / 号上午 / 10 / 点」，
        # 其中「号上午」正好是 3 个汉字，被当成了一位候选人（2026-11-14 实测）。
        groups.append(re.split(r"[，,、/和及与]+", text))

        extras: list[str] = []
        for segments in groups:
            cleaned = [seg.strip(" 　.。:：;；!！?？【】[]（）()") for seg in segments]
            if not any(
                any(name in seg for name in known_hits) for seg in cleaned if seg
            ):
                # 这一组里没有认得的人，说明不是并列名单，不敢猜
                continue
            for seg in cleaned:
                if not seg:
                    continue
                # 和已知人名同处一段的剩余字，多半是动词或修饰语：
                # 「林浩然最终定」剥掉姓名后剩「最终定」，不是第二个并列的人。
                # 真正的并列名单会被上面的分隔符切开，各自成段。
                if any(name in seg for name in known_hits):
                    continue
                rest = seg
                for name in known_hits:
                    rest = rest.replace(name, "")
                rest = rest.strip(" 　.。:：;；!！?？")
                if not (2 <= len(rest) <= 4) or not re.fullmatch(r"[\u4e00-\u9fa5]{2,4}", rest):
                    continue
                if len(rest) == 4 and not rest.startswith(cls._COMPOUND_SURNAMES):
                    continue
                if rest in cls._NOT_A_NAME or rest in extras:
                    continue
                if cls._NON_NAME_CHARS & set(rest):
                    continue
                extras.append(rest)
        return extras

    async def _unschedulable_pairs(
        self, names: Sequence[str], positions: Sequence[Position]
    ) -> list[tuple[str, str]]:
        """点名的人不在可排期名单里时，逐人给出（姓名, 原因）。

        查库范围是**该主管名下全部职位**（不限状态），所以能覆盖：
        刚筛选通过还没发主管、已淘汰、已放弃、已确认参加等情况；
        库里完全没有这个名字时也明说，而不是当作没看见。

        返回结构化而不是拼好的段落：调用方要把它并进「一条回执」的失败段，
        自己拼字符串就只能再发第二条消息。
        """
        if not names:
            return []
        position_ids = [p.id for p in positions if p.id]
        found: dict[str, Candidate] = {}
        if position_ids:
            rows = await self.candidates.list_by_names(names, position_ids)
            for candidate in rows:
                if candidate.name:
                    found.setdefault(candidate.name, candidate)

        # 名字不在自己部门，但在别的部门：这不是「没有这个人」，而是越权指令。
        # 明确说清「他在哪个部门、你没权限」，否则主管会反复重试同一个名字。
        elsewhere: dict[str, Candidate] = {}
        missing = [name for name in names if name not in found]
        if missing:
            for candidate in await self.candidates.list_by_names_any(missing):
                if candidate.name and (candidate.position_id or 0) not in position_ids:
                    elsewhere.setdefault(candidate.name, candidate)

        reasons = {
            CandidateStatus.RECEIVED: "刚收到、还没筛选，暂时不能排期",
            CandidateStatus.PARSED: "刚解析完、还没筛选，暂时不能排期",
            CandidateStatus.SCREENED_PASSED: "筛选通过但还没发给主管，暂时不能排期",
            CandidateStatus.SCREENED_REJECTED: "已被判定不合适（已淘汰）",
            CandidateStatus.DECLINED: "已放弃面试",
            CandidateStatus.COMPLETED: "已确认参加，如需改期请直接说新时间",
            CandidateStatus.INTERVIEW_PENDING_CONFIRM: "面试通知待 HR 确认，暂不重复安排",
        }

        pairs: list[tuple[str, str]] = []
        for name in names:
            candidate = found.get(name)
            if candidate is None:
                other = elsewhere.get(name)
                if other is not None:
                    department = other.department or "其他部门"
                    pairs.append(
                        (
                            name,
                            f"属于「{department}」，不在您的权限范围（跨部门指令已拒绝）",
                        )
                    )
                else:
                    pairs.append(
                        (name, "我这边没有这个人（请确认姓名，或该候选人不在您名下职位）")
                    )
                continue
            # 主管刚通过飞书发来的简历：已入库但还没走到派发，说清「下一轮可约」
            # 比笼统的「当前状态不可排期」有用，也能避免他以为简历丢了。
            if candidate.source == self.FEISHU_FILE_SOURCE and candidate.status in (
                CandidateStatus.RECEIVED,
                CandidateStatus.PARSED,
                CandidateStatus.SCREENED_PASSED,
            ):
                pairs.append((name, "已入库，下一轮派发后可约"))
                continue
            state = CandidateStatus.LABELS.get(candidate.status, candidate.status)
            reason = reasons.get(candidate.status, "当前状态不可排期")
            pairs.append((name, f"{state}——{reason}"))
        return pairs

    @staticmethod
    def _format_unschedulable(pairs: Sequence[tuple[str, str]]) -> str:
        if not pairs:
            return ""
        return "这几位这次没能安排：" + "\n" + "\n".join(f"· {n}：{r}" for n, r in pairs)

    async def _explain_unschedulable(
        self, names: Sequence[str], positions: Sequence[Position]
    ) -> str:
        """（兼容入口）返回拼好的说明段落。新代码请用 ``_unschedulable_pairs``。"""
        return self._format_unschedulable(await self._unschedulable_pairs(names, positions))

    async def _pending_bind_requests(self) -> list[Event]:
        """还没被 HR 处理的绑定申请（每个部门只保留最新一条）。"""
        rows = (
            await self.session.execute(
                select(Event)
                .where(Event.action == "supervisor.bind_requested")
                .order_by(Event.id.desc())
                .limit(50)
            )
        ).scalars().all()
        decisions = (
            await self.session.execute(
                select(Event).where(
                    Event.action.in_(("supervisor.bound", "supervisor.bind_rejected"))
                )
            )
        ).scalars().all()
        decided = {int((event.detail or {}).get("request_event_id") or 0) for event in decisions}
        pending: list[Event] = []
        seen_codes: set[str] = set()
        for event in rows:
            if event.id in decided:
                continue
            code = str((event.detail or {}).get("code") or "")
            if not code or code in seen_codes:
                continue
            seen_codes.add(code)
            pending.append(event)
        return pending

    async def _handle_binding_decision(self, inbound: InboundMessage) -> FeedbackOutcome | None:
        """HR 回复「同意绑定技术部 / 拒绝绑定技术部」，处理首次绑定申请（G-07）。

        只有 HR 本人能批：绑定等于决定「谁的简历发到谁手里」，不能让群里任何人
        自说自话完成。没配 HR 飞书号时，``_try_bind_supervisor`` 会退回「绑定即生效」，
        本方法也就没有待处理申请。
        """
        if inbound.channel not in _BINDING_CHANNELS:
            return None
        text = (inbound.text or "").strip()
        if not text:
            return None
        approve = _BIND_APPROVE_RE.search(text)
        reject = _BIND_REJECT_RE.search(text)
        if not approve and not reject:
            return None

        pending = await self._pending_bind_requests()
        if not pending:
            return None

        hr_open_id = self._hr_user_id(inbound)
        if not hr_open_id or not _same_actor(hr_open_id, inbound):
            notice = "绑定申请只能由 HR 本人确认或拒绝。"
            await self.notification.notify_supervisor(
                inbound.sender_id, notice, kind="bind_decision_denied"
            )
            await self.events.record(
                "supervisor.bind_decision_denied",
                actor=Actor.SUPERVISOR,
                object_type="supervisor",
                object_id=None,
                detail={"sender": inbound.sender_id, "text": text[:200]},
                note="非 HR 试图处理主管绑定申请",
            )
            return FeedbackOutcome(handled=True, action="bind_decision_denied", reply_text=notice)

        departments = [str((event.detail or {}).get("department") or "") for event in pending]
        target = _match_department(text, departments)
        if target:
            request_event = next(
                event
                for event in pending
                if (event.detail or {}).get("department") == target
            )
        elif len(pending) == 1:
            request_event = pending[0]
        else:
            listing = "、".join(
                f"「{event.detail.get('department')}」" for event in pending
            )
            notice = f"有多条绑定申请，请指定部门：{listing}。例如「同意绑定{listing.split('、')[0]}」。"
            await self.notification.notify_supervisor(hr_open_id, notice, kind="bind_decision_help")
            return FeedbackOutcome(handled=True, action="bind_decision_help", reply_text=notice)

        detail = request_event.detail or {}
        code = str(detail.get("code") or "")
        department = str(detail.get("department") or code)
        requested_open_id = str(detail.get("open_id") or "")
        chat_id = str(detail.get("chat_id") or "")
        channel = str(detail.get("channel") or Channel.FEISHU)

        if reject and not approve:
            await self.events.record(
                "supervisor.bind_rejected",
                actor=Actor.HR,
                object_type="supervisor",
                object_id=request_event.object_id,
                detail={"code": code, "department": department, "open_id": requested_open_id,
                        "request_event_id": request_event.id},
                note="HR 拒绝主管绑定申请",
            )
            requester_notice = f"你申请绑定「{department}」没有被 HR 通过，请联系 HR 确认后再试。"
            if requested_open_id:
                await self.notification.notify_supervisor(
                    requested_open_id, requester_notice, kind="bind_rejected"
                )
            notice = f"已拒绝「{department}」的绑定申请，申请人不会收到派发消息。"
            await self.notification.notify_supervisor(hr_open_id, notice, kind="bind_rejected_hr")
            return FeedbackOutcome(
                handled=True, action="bind_rejected", detail={"department": department},
                reply_text=notice,
            )

        repository = SupervisorRepository(self.session)
        supervisor = await repository.get_by_code(code)
        if supervisor is None:
            return None
        if supervisor.bound_open_id and supervisor.bound_open_id != requested_open_id:
            notice = f"「{department}」已经由 {supervisor.name} 绑定了，不能再批给别人。"
            await self.notification.notify_supervisor(hr_open_id, notice, kind="bind_taken")
            return FeedbackOutcome(handled=True, action="bind_taken", reply_text=notice)
        if not requested_open_id:
            return None

        positions, reply = await self._apply_binding(
            supervisor,
            requested_open_id,
            chat_id,
            source="hr_approval",
            channel=channel,
            request_event_id=request_event.id,
        )
        await self.notification.notify_supervisor(
            requested_open_id,
            f"HR 已确认你绑定「{department}」。之后直接跟我说「通知某某，某天某点面试」就行。",
            kind="bind_approved",
        )
        await self.notification.notify_supervisor(
            hr_open_id,
            f"已确认「{department}」的主管绑定（{supervisor.name}，…{requested_open_id[-6:]}）。",
            kind="bind_approved_hr",
        )
        logger.info(
            "supervisor.bind_approved",
            extra=log_extra(code=code, open_id=requested_open_id[-8:], positions=len(positions)),
        )
        return FeedbackOutcome(
            handled=True,
            action="supervisor_bound",
            detail={"department": department, "positions": len(positions), "approved_by": "hr"},
            reply_text=reply,
        )

    async def _apply_binding(
        self,
        supervisor: Supervisor,
        open_id: str,
        chat_id: str,
        *,
        source: str,
        channel: str = Channel.FEISHU,
        request_event_id: int | None = None,
    ) -> tuple[list[Position], str]:
        """把外部账号落到渠道级绑定与职位快照上，并写留痕；返回（职位, 给主管的回话）。"""
        from_state = supervisor.code
        repository = SupervisorRepository(self.session)
        await repository.upsert_binding(
            supervisor,
            channel=channel,
            external_user_id=open_id,
            chat_id=chat_id,
        )
        await self.session.flush()

        # 职位行上的 supervisor_open_id 是冗余字段（历史代码靠它做邮件回信匹配），
        # 只对飞书投影：钉钉 userId 写进去会让后续按邮箱回信的主管匹配失败。
        positions = await self._positions_of(supervisor)
        if channel == Channel.FEISHU:
            for position in positions:
                position.supervisor_open_id = open_id
        await self.session.flush()

        await self.events.record(
            "supervisor.bound",
            actor=Actor.SUPERVISOR if source == "im_group_claim" else Actor.HR,
            object_type="supervisor",
            object_id=supervisor.id,
            detail={
                "code": from_state,
                "department": supervisor.department,
                "open_id": open_id,
                "chat_id": chat_id,
                "channel": channel,
                "positions": [p.code for p in positions],
                "source": source,
                "request_event_id": request_event_id,
            },
            note=(
                f"主管在群里自助绑定{_im_label(channel)}账号"
                # im_group_claim 是当前实际传的 source（两个平台共用），
                # feishu_group_claim 是历史写法，两者都算自助绑定。
                if source in ("im_group_claim", "feishu_group_claim")
                else "HR 确认绑定申请后生效"
            ),
        )

        reply = (
            f"已绑定：{supervisor.department}主管（{supervisor.title or supervisor.name}）。\n"
            f"名下在招职位 {len(positions)} 个"
            + (f"：{'、'.join(p.title for p in positions)}" if positions else "")
            + "。之后直接跟我说「通知某某，某天某点面试」就行。"
        )
        return positions, reply

    async def _try_bind_supervisor(
        self, inbound: InboundMessage, *, current: Supervisor | None = None
    ) -> FeedbackOutcome | None:
        """陌生人说「绑定技术部」时，把他的 IM 账号认领到该部门。

        为什么走这条路而不是让 HR 填 open_id：
        ``sender.sender_id.open_id`` 由飞书服务端签发、客户端伪造不了，还能自动适配
        任何一个租户/应用；而人工抄一列 ``ou_xxx`` 既容易抄错，也容易抄成另一个应用的视角。

        安全边界（都是实测踩过的）：
        - 一个 open_id 只能绑一个部门（否则同一个人说话，两个部门都以为在跟自己说）；
        - 一个部门只能被绑一次（后到的人不能把先到的人顶掉，否则是静默夺权）；
        - 绑定成功要通知 HR 一句（群里谁都能发这句话，得有人看得见）。
        """
        # 2026-12-04：原先这里只放行飞书（``!= Channel.FEISHU`` 直接 return None），
        # 钉钉里 @机器人 说「绑定技术部」会毫无反应。下游整条链路（申请留痕、
        # HR 确认、按渠道落 supervisor_bindings、解绑）本来就都支持钉钉，
        # 只差这个入口；放行后两个平台的绑定行为一致。
        if inbound.channel not in _BINDING_CHANNELS:
            return None
        text = (inbound.text or "").strip()
        if not text or not _BIND_HINT_RE.search(text):
            return None

        label = _im_label(inbound.channel)
        departments = await self._bindable_departments()
        if not departments:
            return None

        target = _match_department(text, departments)
        if target is None and current is not None:
            # 已登记的主管说了「绑定」但没说部门：不用回话，交回正常流程
            return None
        if target is None:
            # 邮件渠道不追着回澄清信。邮件的发件人地址可以伪造，收件人可能是任何
            # 陌生人（包括招聘平台的自动通知地址）；对「没认出部门」的邮件回信，
            # 等于把机器人变成一个「正文带绑定字样就回一封」的自动应答器，碰上
            # 对方邮箱的自动回复还会来回循环。他没写清部门就当他没发过，
            # 真要用的人会再发一封写明部门全名的邮件。
            if inbound.channel == Channel.EMAIL:
                return None
            # 提示里只列「还能绑的」：把已经有人认领的部门列出来，会让人以为还能抢。
            free = await self._unbound_departments()
            if free:
                listing = "、".join(f"「绑定{name}」" for name in free[:6])
                notice = (
                    f"我需要知道是哪个部门。现在可以绑定的是：{listing}。\n"
                    f"例如直接回一句「绑定{free[0]}」。"
                )
            else:
                notice = (
                    "各部门都已经有人认领了，不用再绑。\n"
                    f"如果你确实要接管某个部门，让 HR 在{label}里跟我说一句「解绑部门名」。"
                )
            await self.notification.notify_supervisor(
                inbound.sender_id,
                notice,
                thread_key=f"unknown-sender:{inbound.sender_id}",
                kind="bind_help",
            )
            # reply_text 与真正发出去的文案保持一致，避免调用方看到「已提示…」这种
            # 与实际回话无关的摘要，排查时对不上用户看到的那句。
            return FeedbackOutcome(handled=True, action="bind_help", reply_text=notice)

        if current is not None:
            if current.department == target:
                notice = f"你已经是「{current.department}」的主管了，不用再绑一次。"
                await self.notification.notify_supervisor(
                    current.effective_open_id or inbound.sender_id,
                    notice,
                    thread_key=f"bind:{inbound.sender_id}",
                    kind="bind_repeat",
                )
                return FeedbackOutcome(handled=True, action="bind_repeat", reply_text=notice)
            # 一个账号只能管一个部门：否则同一个人说「通知张三」，两个部门都以为在跟自己说。
            notice = (
                f"你的{label}账号已经绑定到「{current.department}」了，一个号只能管一个部门。\n"
                "要换部门请先让 HR 跟我说一句「解绑" + current.department + "」。"
            )
            await self.notification.notify_supervisor(
                current.effective_open_id or inbound.sender_id,
                notice,
                thread_key=f"bind:{inbound.sender_id}",
                kind="bind_conflict",
            )
            return FeedbackOutcome(handled=True, action="bind_conflict", reply_text=notice)

        repository = SupervisorRepository(self.session)
        supervisor = await repository.get_by_code(target)
        if supervisor is None:
            return None

        open_id = inbound.sender_id
        if supervisor.bound_open_id == open_id:
            notice = f"你已经是「{supervisor.department}」的主管了，不用再绑一次。"
            await self.notification.notify_supervisor(
                open_id,
                notice,
                thread_key=f"bind:{open_id}",
                kind="bind_repeat",
            )
            return FeedbackOutcome(handled=True, action="bind_repeat", reply_text=notice)
        if supervisor.bound_open_id:
            notice = (
                f"「{supervisor.department}」已经由 {supervisor.name} 绑定了"
                f"（{supervisor.title or '主管'}）。\n"
                f"如果确实要换人，请 HR 在{label}里跟我说一句「解绑" + supervisor.department + "」。"
            )
            await self.notification.notify_supervisor(
                open_id,
                notice,
                thread_key=f"bind:{open_id}",
                kind="bind_taken",
            )
            return FeedbackOutcome(handled=True, action="bind_taken", reply_text=notice)

        other = await self.session.execute(
            select(Supervisor).where(
                Supervisor.bound_open_id == open_id, Supervisor.id != supervisor.id
            )
        )
        claimed = other.scalars().first()
        if claimed is not None:
            notice = (
                f"你的{label}账号已经绑定到「{claimed.department}」了，一个号只能管一个部门。\n"
                "要换部门请先联系 HR 解绑。"
            )
            await self.notification.notify_supervisor(
                open_id,
                notice,
                thread_key=f"bind:{open_id}",
                kind="bind_conflict",
            )
            return FeedbackOutcome(handled=True, action="bind_conflict", reply_text=notice)

        hr_open_id = self._hr_user_id(inbound)

        # G-07：首次绑定默认要 HR 确认。确认前**不写** bound_open_id：
        # 申请人仍是被 `_resolve_supervisor` 认不出的陌生人，说任何排期指令都会被拒绝。
        if self.settings.supervisor_binding_require_hr_confirm and hr_open_id:
            existing = await self._pending_bind_requests()
            already = next(
                (
                    event
                    for event in existing
                    if str((event.detail or {}).get("code") or "") == supervisor.code
                    and str((event.detail or {}).get("open_id") or "") == open_id
                ),
                None,
            )
            if already is not None:
                notice = f"你申请绑定「{supervisor.department}」已经提交，请等 HR 确认。"
                await self.notification.notify_supervisor(open_id, notice, kind="bind_pending_repeat")
                return FeedbackOutcome(
                    handled=True,
                    action="bind_pending",
                    detail={"department": supervisor.department, "pending": True},
                    reply_text=notice,
                )

            request = await self.events.record(
                "supervisor.bind_requested",
                actor=Actor.SUPERVISOR,
                object_type="supervisor",
                object_id=supervisor.id,
                detail={
                    "code": supervisor.code,
                    "department": supervisor.department,
                    "open_id": open_id,
                    "chat_id": inbound.thread_id or "",
                    "channel": inbound.channel,
                },
                note="主管申请自助绑定，等待 HR 确认",
            )
            notice = (
                f"收到，你申请绑定「{supervisor.department}」。\n"
                "需要 HR 确认后才生效（确认前不会收到简历，也不会执行排期）。"
            )
            await self.notification.notify_supervisor(open_id, notice, kind="bind_pending")
            await self.notification.notify_supervisor(
                hr_open_id,
                f"「{supervisor.department}」有人申请绑定{label}账号（{supervisor.name}，…{open_id[-6:]}）。\n"
                f"确认请回复「同意绑定{supervisor.department}」，"
                f"不同意请回复「拒绝绑定{supervisor.department}」。",
                kind="bind_request_hr",
            )
            logger.info(
                "supervisor.bind_requested",
                extra=log_extra(code=supervisor.code, open_id=open_id[-8:], request_event_id=request.id),
            )
            return FeedbackOutcome(
                handled=True,
                action="bind_pending",
                detail={
                    "department": supervisor.department,
                    "pending": True,
                    "request_event_id": request.id,
                },
                reply_text=notice,
            )

        positions, reply = await self._apply_binding(
            supervisor,
            open_id,
            inbound.thread_id or "",
            source="im_group_claim",
            channel=inbound.channel,
        )
        await self.notification.notify_supervisor(
            open_id, reply, thread_key=f"bind:{open_id}", kind="bind_ok"
        )
        # 没开确认闸门时（未配 HR 或显式关闭），绑错也得让 HR 事后看得见。
        if hr_open_id and hr_open_id != open_id:
            await self.notification.notify_supervisor(
                hr_open_id,
                f"「{supervisor.department}」的主管已绑定{label}账号（{supervisor.name}，…{open_id[-6:]}）。\n"
                f"如果这不是你们安排的人，回「解绑{supervisor.department}」即可。",
                kind="bind_notice_hr",
            )
        logger.info(
            "supervisor.bound",
            extra=log_extra(code=supervisor.code, open_id=open_id[-8:], positions=len(positions)),
        )
        return FeedbackOutcome(
            handled=True,
            action="supervisor_bound",
            detail={"department": supervisor.department, "positions": len(positions)},
            reply_text=reply,
        )

    async def _try_unbind_supervisor(self, inbound: InboundMessage) -> FeedbackOutcome | None:
        """HR 说「解绑市场部」时，把该部门已认领的飞书号清掉。

        为什么必须有这条：绑定失败的三条回话里都写着「让 HR 跟我说一句『解绑xx』」，
        之前只有这句话、没有对应实现——用户照着做，机器人回「没看懂您的安排」。
        这种「指引指向一个不存在的功能」比不给指引更糟。

        权限：只认 ``HR_FEISHU_OPEN_ID`` 本人。绑错部门等于把简历发给了错误的人，
        解绑必须是 HR 的动作，不能谁在群里说一句就把别人的号摘掉。
        """
        if inbound.channel not in _BINDING_CHANNELS:
            return None
        text = (inbound.text or "").strip()
        if not text or not _UNBIND_HINT_RE.search(text):
            return None

        departments = await self._bindable_departments()
        if not departments:
            return None
        target = _match_department(text, departments)
        if target is None:
            listing = "、".join(f"「解绑{name}」" for name in departments[:6])
            notice = f"要解绑哪个部门？可以这样说：{listing}。"
            await self.notification.notify_supervisor(
                inbound.sender_id,
                notice,
                thread_key=f"unbind:{inbound.sender_id}",
                kind="unbind_help",
            )
            return FeedbackOutcome(handled=True, action="unbind_help", reply_text=notice)

        hr_open_id = self._hr_user_id(inbound)
        if not hr_open_id or not _same_actor(hr_open_id, inbound):
            notice = (
                f"解绑只能由 HR 操作。现在说的是「{target}」，"
                "请 HR 本人在群里回一句同样的命令。"
            )
            await self.notification.notify_supervisor(
                inbound.sender_id,
                notice,
                thread_key=f"unbind:{inbound.sender_id}",
                kind="unbind_denied",
            )
            await self.events.record(
                "supervisor.unbind_denied",
                actor=Actor.SUPERVISOR,
                object_type="supervisor",
                object_id=None,
                detail={"department": target, "sender": inbound.sender_id},
                note="非 HR 试图解绑主管",
            )
            return FeedbackOutcome(handled=True, action="unbind_denied", reply_text=notice)

        repository = SupervisorRepository(self.session)
        supervisor = await repository.get_by_code(target)
        if supervisor is None:
            return None
        if not supervisor.effective_open_id:
            notice = f"「{target}」本来就没有人绑定，不用解。"
            await self.notification.notify_supervisor(
                hr_open_id, notice, thread_key=f"unbind:{target}", kind="unbind_noop"
            )
            return FeedbackOutcome(handled=True, action="unbind_noop", reply_text=notice)

        had = supervisor.effective_open_id
        await repository.delete_binding(supervisor, channel=inbound.channel)
        # 职位快照回到「配置里的号」（可能为空）——留着旧号会让下一轮派发继续发给他。
        positions = await self._positions_of(supervisor)
        for position in positions:
            position.supervisor_open_id = supervisor.effective_open_id
        await self.session.flush()

        await self.events.record(
            "supervisor.unbound",
            actor=Actor.HR,
            object_type="supervisor",
            object_id=supervisor.id,
            detail={
                "department": supervisor.department,
                "open_id": had,
                "positions": [p.code for p in positions],
                "by": inbound.sender_id,
                "channel": inbound.channel,
            },
            note="HR 在群里解绑该部门主管的 IM 账号",
        )
        notice = (
            f"已解绑「{supervisor.department}」（原绑定 …{had[-6:]}）。\n"
            f"该部门现在没人收派发消息；让接手的负责人回一句「绑定{supervisor.department}」即可。"
        )
        await self.notification.notify_supervisor(
            hr_open_id, notice, thread_key=f"unbind:{target}", kind="unbind_ok"
        )
        return FeedbackOutcome(
            handled=True,
            action="supervisor_unbound",
            detail={"department": supervisor.department, "open_id": had},
            reply_text=notice,
        )

    async def _bindable_departments(self) -> list[str]:
        """可绑定的部门名：取在招职位上的部门（配置同步过，一定有值）。"""
        result = await self.session.execute(
            select(Position.department).where(Position.active.is_(True)).distinct()
        )
        return sorted({row for row in result.scalars().all() if row})

    async def _unbound_departments(self) -> list[str]:
        """还没被人认领的部门（没有任何 open_id 指向它）。"""
        result = await self.session.execute(
            select(Supervisor).where(Supervisor.bound_open_id.is_(None))
        )
        rows = result.scalars().all()
        # feishu_open_id 是配置里预先填的那个号：只要它还在，说明该部门已经有人收消息了，
        # 但它不阻止别人来认领——所以只有连配置号都没有的才算「空着」。
        return sorted({r.department for r in rows if r.department and not (r.feishu_open_id or "").strip()})

    async def _reply_unknown_sender(self, inbound: InboundMessage) -> str:
        """陌生人在群里说话时回一句，别装作没看见。

        2026-11-14 实测：机器人刚在群里说「回复『筛选5份』我先给你挑出来」，
        另一位同事回了「筛选5份」，机器人一个字都没回——他会以为机器人坏了，
        而不是以为「自己没登记」。

        代价控制：同一个人 10 分钟内只解释一次。群里闲聊的人不会每句话都收到骚扰，
        但真想用的人一定拿得到下一步该干什么。
        """
        # 2026-12-04：原先只对飞书生效，钉钉里陌生同事说错话时机器人完全不吭声，
        # 会被当成「机器人坏了」。两个平台都回，文案里的渠道名跟着入站渠道走。
        if inbound.channel not in (Channel.FEISHU, Channel.DINGTALK) or not inbound.sender_id:
            return ""
        open_id = inbound.sender_id
        thread_key = f"unknown-sender:{open_id}"
        cooldown = now_utc_naive() - timedelta(minutes=_UNKNOWN_SENDER_COOLDOWN_MINUTES)
        history = await self.messages.list_by_thread(thread_key)
        if any(
            row.direction == Direction.OUTBOUND and row.sent_at and row.sent_at > cooldown
            for row in history
        ):
            return ""

        depts = await self._bindable_departments()
        if depts:
            how = f"如果你是我们登记过的主管，回一句「绑定{depts[0]}」就能认领（部门名换成你自己的）。"
        else:
            how = f"如果你是我们登记过的主管，请联系 HR 登记你的{_im_label(inbound.channel)}账号。"
        text = f"我这边没认出您的身份，这条消息没有处理。\n{how}"
        await self.notification.notify_supervisor(open_id, text, thread_key=thread_key, kind="unknown_sender")
        logger.info("feedback.unknown_sender_replied", extra=log_extra(open_id=open_id[-8:]))
        return text

    async def _resolve_supervisor(self, inbound: InboundMessage) -> Supervisor | None:
        """飞书按 open_id 认人，邮件按发件地址认人——两条路径都落到同一张 supervisors 表。"""
        if inbound.channel in (Channel.FEISHU, Channel.DINGTALK):
            return await self._supervisor_by_open_id(inbound.sender_id)
        return await self._supervisor_by_email(inbound.sender_id)

    async def _supervisor_by_open_id(self, open_id: str) -> Supervisor | None:
        """先按「他自己绑定的号」找，再按配置预置的号找。

        两个字段都要查：刚上线时配置里预置了 open_id 的主管还没走过绑定流程，
        只查 ``bound_open_id`` 会把他判成陌生人。
        """
        value = (open_id or "").strip()
        if not value:
            return None
        result = await self.session.execute(
            select(Supervisor).where(Supervisor.bound_open_id == value)
        )
        found = result.scalars().first()
        if found is not None:
            return found
        result = await self.session.execute(
            select(Supervisor).where(Supervisor.feishu_open_id == value)
        )
        return result.scalars().first()

    async def _supervisor_by_email(self, email: str) -> Supervisor | None:
        address = (email or "").strip().lower()
        if not address:
            return None
        result = await self.session.execute(
            select(Supervisor).where(Supervisor.email.ilike(address))
        )
        found = result.scalars().first()
        if found is not None:
            return found
        # 兜底：supervisors 表按飞书号存人，多个主管共用同一个飞书号时会被挤成一行，
        # 表里只剩最后同步的那位。邮件认人因此必须回落到职位配置——否则张伟/李娜
        # 从自己邮箱回复，走到这里就被判成「不是已登记的主管」，回信静默消失。
        rows = await self.session.execute(
            select(Position)
            .where(Position.supervisor_email.ilike(address), Position.active.is_(True))
            .order_by(Position.id)
        )
        position = rows.scalars().first()
        if position is None:
            return None
        logger.info(
            "feedback.supervisor_from_position",
            extra=log_extra(email=address, position=position.code, name=position.supervisor_name),
        )
        return supervisor_from_position(position)

    async def _positions_of(self, supervisor: Supervisor) -> list[Position]:
        """这个主管负责哪些在招职位。

        按**部门**匹配，不再按 open_id：主管可以自己绑定、也可能还没绑定，
        但「哪个部门归谁」是配置里写死的。open_id 只是通道，不是归属。
        """
        if supervisor.department:
            result = await self.session.execute(
                select(Position).where(
                    Position.department == supervisor.department, Position.active.is_(True)
                )
            )
            positions = list(result.scalars().all())
            if positions:
                return positions
        open_id = supervisor.effective_open_id
        if not open_id:
            return []
        result = await self.session.execute(
            select(Position).where(
                Position.supervisor_open_id == open_id, Position.active.is_(True)
            )
        )
        return list(result.scalars().all())

    async def _any_supervisor(self) -> Supervisor | None:
        """取一个名下有在招职位的主管，作为「HR 本人未登记」时的审批身份。"""
        result = await self.session.execute(select(Supervisor).order_by(Supervisor.id))
        for candidate_supervisor in result.scalars().all():
            if await self._positions_of(candidate_supervisor):
                return candidate_supervisor
        return None

    @staticmethod
    def _primary_position(positions: Sequence[Position], roster: Sequence[Candidate]) -> Position | None:
        if len(positions) == 1:
            return positions[0]
        if roster:
            position_id = roster[0].position_id
            for position in positions:
                if position.id == position_id:
                    return position
        return positions[0] if positions else None

    def _format_hint(self, supervisor: Supervisor, roster: Sequence[Candidate]) -> str:
        names = "、".join(c.name for c in roster[:8]) or "（本轮没有待反馈的候选人）"
        return (
            f"{supervisor.title or supervisor.name}，我还没看懂您的安排，请按下面任一种格式回复我：\n"
            f"「请通知张三、李四，下周三下午 14:00 来公司面试」\n\n"
            f"本轮待您反馈的候选人：{names}\n"
            "如果全部通过，直接回复「全部通过，下周三下午 14:00 面试」也可以。"
        )

    async def _record_inbound(self, inbound: InboundMessage, supervisor: Supervisor) -> Message:
        channel = inbound.channel
        message = await self.messages.add(
            Message(
                channel=channel,
                direction=Direction.INBOUND,
                sender=inbound.sender_id,
                recipient="ai-hr-robot" if channel != Channel.EMAIL else self.settings.hr_mailbox,
                subject=inbound.subject,
                body=inbound.text,
                external_id=inbound.message_id,
                thread_key=inbound.thread_id,
                supervisor_id=supervisor.id,
                status="received",
                received_at=inbound.received_at,
                raw={"kind": inbound.kind, "action": inbound.action},
            )
        )
        return message


__all__ = ["FeedbackOutcome", "FeedbackService"]
