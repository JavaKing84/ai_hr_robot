"""每日闭环编排：收简历 → 解析筛选 → 飞书发主管 → 等反馈 → 邮件通知 → 处理回复。

产品文档第 3 节的执行顺序就是本文件 ``run_daily_cycle`` 的顺序；
任何一步失败都不阻断后续可完成的部分（单职位失败只影响该职位）。
"""

from __future__ import annotations

from datetime import datetime, timedelta
from typing import Any

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import Settings
from core.exceptions import ConflictError, NotFoundError
from core.logging import get_logger, log_extra
from core.timeparse import format_interview_time, now_local, now_utc_naive
from model.candidate import Candidate, CandidateStatus
from model.event import Actor
from model.message import Channel, Direction, Message
from model.position import Position
from repository.candidate import CandidateRepository
from repository.event import EventRepository
from repository.position import PositionRepository
from schema.candidate import EmailPollResponse, RunCycleResponse
from schema.config import CompanyConfig
from service.inbound_email import InboundEmailService
from service.ingestion import IngestionService
from service.notification import NotificationService

logger = get_logger(__name__)


def reminder_window_hours(remaining_hours: float) -> int | None:
    """还剩多少小时 → 该发哪个提醒窗口（24h / 1h），都不匹配返回 None。

    窗口取「约」而不是精确相等：定时任务每 15 分钟跑一次，
    精确相等会让提醒永远错过。
    """
    if 23.0 <= remaining_hours <= 25.0:
        return 24
    if 0.5 <= remaining_hours <= 1.5:
        return 1
    return None


class Orchestrator:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        company_config: CompanyConfig,
        ingestion: IngestionService,
        notification: NotificationService,
        inbound: InboundEmailService,
        container: Any = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.company_config = company_config
        self.ingestion = ingestion
        self.notification = notification
        self.inbound = inbound
        self.container = container
        self.candidates = CandidateRepository(session)
        self.positions = PositionRepository(session)
        self.events = EventRepository(session)

    def _new_cycle_id(self) -> int:
        return int(now_local(self.settings.timezone).strftime("%Y%m%d%H%M"))

    async def sync_config(self) -> dict[str, int]:
        """从磁盘重新读取 YAML 并同步进数据库：HR 改完配置，本轮立即生效（无需重启）。"""
        fresh = self.settings.load_company_config()
        self.company_config = fresh
        if self.container is not None:
            self.container.company_config = fresh
        # 本轮已构造的协作对象也换成新配置（公司信息、面试地点等）
        if self.notification is not None:
            self.notification.company = fresh.company
            self.notification.mailbox_config = fresh.mailbox

        stats = await self.positions.sync_from_config(fresh, channel=self.settings.chat_channel)
        await self.session.commit()
        logger.info("config.synced", extra=log_extra(**stats))
        return stats

    async def run_daily_cycle(self) -> RunCycleResponse:
        """一轮完整闭环（定时任务入口）。"""
        cycle_id = self._new_cycle_id()
        triggered_at = now_utc_naive()
        errors: list[str] = []

        await self.events.record(
            "cycle.started",
            actor=Actor.SYSTEM,
            object_type="cycle",
            object_id=cycle_id,
            detail={"cron": self.settings.schedule_cron or self.company_config.schedule.cron},
        )

        try:
            await self.sync_config()
        except Exception as exc:  # noqa: BLE001 - 配置同步失败时用库里已有职位继续
            logger.exception("cycle.sync_failed", extra=log_extra(cycle_id=cycle_id))
            errors.append(f"配置同步失败：{exc}")

        # 1) 收简历 + 处理已到达的邮件回复（同一个轮询，避免互相吞邮件）
        try:
            poll = await self.inbound.poll_once(cycle_id=cycle_id)
            errors.extend(poll.errors)
        except Exception as exc:  # noqa: BLE001
            logger.exception("cycle.poll_failed", extra=log_extra(cycle_id=cycle_id))
            poll = EmailPollResponse(errors=[str(exc)])
            errors.append(f"邮箱轮询失败：{exc}")

        candidates = await self.candidates.list_by_cycle(cycle_id)
        passed = self._count_status(candidates, CandidateStatus.SCREENED_PASSED)
        rejected = self._count_status(candidates, CandidateStatus.SCREENED_REJECTED)
        review = self._count_status(candidates, CandidateStatus.NEEDS_REVIEW)
        duplicates = sum(
            int(detail.get("duplicates", 0) or 0)
            for detail in (poll.details or [])
            if detail.get("kind") == "resume"
        )

        # 2) 按职位打包发给主管（飞书 + 邮件副本）
        packages = []
        try:
            packages = await self.notification.dispatch_cycle(cycle_id)
        except Exception as exc:  # noqa: BLE001
            logger.exception("cycle.dispatch_failed", extra=log_extra(cycle_id=cycle_id))
            errors.append(f"分发给主管失败：{exc}")

        # 2.5) 给 HR 报一句今天的量，HR 才知道要不要说「筛选 N 份」
        if self._hr_open_id:
            await self._notify_hr_summary(
                ingested=len(candidates), passed=passed, rejected=rejected, review=review
            )

        # 3) 幂等补发上一轮失败的出站消息（§4-A.1b：按幂等键查重后安全补发，不产生重复消息）
        try:
            notice_results = await self.notification.retry_failed_interview_notices()
            feishu_resent = await self.notification.retry_failed_feishu_messages()
            logger.info(
                "cycle.notice_retry",
                extra=log_extra(
                    cycle_id=cycle_id,
                    email_retried=len(notice_results),
                    email_ok=len([r for r in notice_results if r.ok]),
                    feishu_resent=feishu_resent,
                ),
            )
        except Exception as exc:  # noqa: BLE001 - 补发失败不影响本轮主流程
            logger.exception("cycle.notice_retry_failed", extra=log_extra(cycle_id=cycle_id))
            errors.append(f"补发失败消息异常：{exc}")

        response = RunCycleResponse(
            cycle_id=cycle_id,
            triggered_at=triggered_at,
            ingested=len(candidates),
            parsed=len([c for c in candidates if c.status != CandidateStatus.RECEIVED]),
            screened_passed=passed,
            screened_rejected=rejected,
            needs_review=review,
            duplicates=duplicates,
            packages=packages,
            errors=errors,
        )

        await self.events.record(
            "cycle.completed",
            actor=Actor.SYSTEM,
            object_type="cycle",
            object_id=cycle_id,
            detail=response.model_dump(mode="json"),
            note="本轮任务完成：简历已筛选并分发给主管，等待主管反馈后发面试邮件",
        )
        await self.session.commit()
        elapsed_ms = int((now_utc_naive() - triggered_at).total_seconds() * 1000)
        payload = response.model_dump(mode="json")
        payload["elapsed_ms"] = elapsed_ms
        logger.info("cycle.completed", extra=log_extra(**payload))
        return response

    @property
    def _hr_open_id(self) -> str:
        return self.settings.hr_im_user_id

    async def _notify_hr_summary(
        self, *, ingested: int, passed: int, rejected: int, review: int = 0
    ) -> None:
        """每天一句：收到多少、通过多少、还差哪一步。HR 看到数字才好下「筛选 N 份」这种指令。

        2026-11-14 增加「待确认 / 失败」两个数：这两个数不为 0 说明流程卡在人工环节
        或者投递出了问题，比「今天收到几份」更值得 HR 先看。
        """
        if ingested == 0:
            text = "今天还没有新简历。"
        else:
            text = (
                f"今天收到 {ingested} 份简历，通过 {passed} 份、未通过 {rejected} 份。"
            )
            if review:
                # 「待复核」= 系统拿不准、等人点头的，数字必须出现，否则这些人等于消失
                text += f"另有 {review} 份硬性条件存疑，已转人工复核。"
            text += "回复「筛选5份」我先给你挑出来。"
        try:
            pending = len(await self.notification.pending_interview_notices())
            failed = len(await self.notification.messages.list_failed_outbound(channel="email"))
            if pending or failed:
                text += f"\n待你确认的面试通知 {pending} 份；发送失败待补发 {failed} 封。"
            await self.notification.notify_supervisor(self._hr_open_id, text, kind="hr_daily_summary")
        except Exception as exc:  # noqa: BLE001 - 报数失败不影响闭环
            logger.warning("cycle.hr_summary_failed", extra=log_extra(error=str(exc)))

    # ------------------------------------------------- 人工纠错：捞回误杀
    async def reconsider_candidate(self, candidate_id: int, *, reason: str = "") -> Candidate:
        """把「淘汰 / 待复核」的候选人放回通过，下一轮派发时进主管的简历包。

        为什么要有这条路径：淘汰者原来既不进简历包、也没有任何入口可以改判，
        HR 只能进库手改一行 status——而库里改错一个人，就是别人收到他的简历。

        只改状态 + 留事件，**不在这里触发发送**：发给主管仍由下一轮
        ``dispatch_cycle`` 统一做（它按状态取待派发的人），避免出现第二条发送路径。
        """
        candidate = await self.session.get(Candidate, candidate_id)
        if candidate is None:
            raise NotFoundError(f"候选人 {candidate_id} 不存在")

        allowed = {CandidateStatus.SCREENED_REJECTED, CandidateStatus.NEEDS_REVIEW}
        if candidate.status not in allowed:
            raise ConflictError(
                f"只有「未通过」或「待人工复核」可以捞回，当前状态是 {candidate.status}"
            )

        from_state = candidate.status
        candidate.status = CandidateStatus.SCREENED_PASSED
        await self.session.flush()
        await self.events.record(
            "candidate.reconsidered",
            actor=Actor.HR,
            object_type="candidate",
            object_id=candidate.id,
            from_state=from_state,
            to_state=CandidateStatus.SCREENED_PASSED,
            detail={"reason": reason[:200], "score": candidate.score},
            note="HR 人工改判：放回通过名单，下一轮随简历包发给主管",
        )
        await self.session.commit()
        logger.info(
            "candidate.reconsidered",
            extra=log_extra(candidate_id=candidate.id, from_state=from_state, reason=reason[:100]),
        )
        return candidate

    async def withdraw_interview_notice(self, candidate_id: int, *, reason: str = "") -> Candidate:
        """撤回面试通知：草稿直接作废；已发出的补一封撤销邮件（SMTP 没有真撤回）。

        两种情形：
        - 草稿（``interview_pending_confirm``）：还没投递，作废草稿、清掉排期，
          候选人退回「已发主管」，全程候选人无感知；
        - 已通知（``interview_notified``）：邮件收不回，只能补发一封撤销通知
          （同线程，见 ``send_interview_withdrawal``），发成功后状态回到
          「主管已反馈」等重新安排；撤销邮件没发出去则**保持原状态**——
          候选人以为面试有效、系统却当他没约，是最坏的不一致。
        """
        candidate = await self.session.get(Candidate, candidate_id)
        if candidate is None:
            raise NotFoundError(f"候选人 {candidate_id} 不存在")

        from_state = candidate.status
        old_time = candidate.interview_time

        if from_state == CandidateStatus.INTERVIEW_PENDING_CONFIRM:
            drafts = await self.session.execute(
                select(Message).where(
                    Message.candidate_id == candidate.id,
                    Message.channel == Channel.EMAIL,
                    Message.direction == Direction.OUTBOUND,
                    Message.status == "pending_approval",
                )
            )
            for record in drafts.scalars().all():
                record.status = "cancelled"
            # 回「主管已反馈」而不是「已发主管」：主管说过「谁几点面试」这句话，
            # 这是已发生的反馈，撤回草稿只撤销我们对这句话的执行，不抹掉他发过话。
            candidate.status = CandidateStatus.SUPERVISOR_FEEDBACK
            candidate.interview_time = None
            candidate.interview_location = ""
            await self.session.flush()
            await self.events.record(
                "interview.notice_withdrawn",
                actor=Actor.HR,
                object_type="candidate",
                object_id=candidate.id,
                from_state=from_state,
                to_state=candidate.status,
                detail={
                    "reason": reason[:200],
                    "was_draft": True,
                    "interview_time": old_time.isoformat() if old_time else None,
                },
                note="面试通知草稿撤回：未投递，候选人无感知",
            )
        elif from_state == CandidateStatus.INTERVIEW_NOTIFIED:
            position = (
                await self.session.get(Position, candidate.position_id)
                if candidate.position_id
                else None
            )
            if position is None:
                raise ConflictError(f"候选人 {candidate_id} 未归位职位，无法生成撤销通知")
            result = await self.notification.send_interview_withdrawal(
                candidate, position, reason=reason
            )
            if not result.ok:
                raise ConflictError(
                    f"撤销邮件发送失败（{result.detail}），状态保持「已通知」；"
                    "候选人仍认为面试有效，请人工联系或稍后重试"
                )
            candidate.status = CandidateStatus.SUPERVISOR_FEEDBACK
            candidate.interview_time = None
            candidate.interview_location = ""
            await self.session.flush()
            await self.events.record(
                "interview.notice_withdrawn",
                actor=Actor.HR,
                object_type="candidate",
                object_id=candidate.id,
                from_state=from_state,
                to_state=candidate.status,
                detail={
                    "reason": reason[:200],
                    "was_draft": False,
                    "interview_time": old_time.isoformat() if old_time else None,
                    "message_id": result.message_id,
                },
                note="已发出面试通知的撤回：撤销邮件已补发，等主管重新安排",
            )
        else:
            raise ConflictError(
                f"只有「待确认草稿」或「已通知」可以撤回，当前状态是 {from_state}"
            )

        await self.session.commit()
        logger.info(
            "interview.notice_withdrawn",
            extra=log_extra(candidate_id=candidate.id, from_state=from_state, reason=reason[:100]),
        )
        return candidate

    async def poll_inbound(self) -> EmailPollResponse:
        """高频入站轮询（主管反馈 / 候选人回信）。"""
        response = await self.inbound.poll_once()
        logger.info(
            "inbound.polled",
            extra=log_extra(processed=response.processed, ignored=response.ignored, failed=response.failed),
        )
        return response

    # --------------------------------------- 待确认超时提醒（G-03 / P0-D）
    async def remind_stale_pending_notices(self, *, now: datetime | None = None) -> int:
        """扫描挂起超过阈值的面试通知，在飞书提醒 HR 一次（同一条只提醒一次）。

        为什么需要：``interview_pending_confirm`` 是个「等人」的状态，
        HR 漏看一次，候选人就永远卡在「面试通知待确认」——没有超时提醒时，
        系统看起来一切正常，实际上一个面试都没发出去。
        """
        timeout_hours = float(self.settings.interview_confirm_timeout_hours or 0)
        if timeout_hours <= 0:
            return 0
        now_utc = now or now_utc_naive()
        cutoff = now_utc - timedelta(hours=timeout_hours)

        pending = await self.notification.pending_interview_notices()
        reminded = 0
        for record in pending:
            created = record.created_at or record.sent_at
            if created is None or created > cutoff:
                continue
            if record.candidate_id is None:
                continue
            candidate = await self.session.get(Candidate, record.candidate_id)
            if candidate is None:
                continue

            # 幂等：同一条草稿（external_id）只提醒一次。
            events = await self.events.list_for_object("candidate", candidate.id)
            already = any(
                event.action == "interview.pending_timeout_reminded"
                and str((event.detail or {}).get("message_id") or "") == record.external_id
                for event in events
            )
            if already:
                continue

            position = (
                await self.session.get(Position, record.position_id)
                if record.position_id
                else None
            )
            when = (
                format_interview_time(candidate.interview_time, self.settings.timezone)
                if candidate.interview_time
                else "时间待定"
            )
            waited = (now_utc - created).total_seconds() / 3600
            text = (
                f"面试通知已挂起 {waited:.1f} 小时未确认：\n"
                f"- 候选人：{candidate.name or '未命名'}（{candidate.email or '缺邮箱'}）\n"
                f"- 岗位：{position.title if position else '（未归位）'}\n"
                f"- 面试时间：{when}\n"
                "回复「确认」发送，或回复「取消」作废。超过 2 小时未处理的会在这里提醒你。"
            )
            await self.notification.alert_hr(
                text,
                kind="interview_confirm_timeout",
                candidate_id=candidate.id,
                position_id=position.id if position else None,
            )
            await self.events.record(
                "interview.pending_timeout_reminded",
                actor=Actor.SYSTEM,
                object_type="candidate",
                object_id=candidate.id,
                from_state=candidate.status,
                to_state=candidate.status,
                detail={
                    "message_id": record.external_id,
                    "waited_hours": round(waited, 2),
                    "threshold_hours": timeout_hours,
                },
                note="待确认面试通知超时：已提醒 HR，同一条不再重复提醒",
            )
            reminded += 1
        await self.session.commit()
        if reminded:
            logger.info("interview.pending_timeout_reminded", extra=log_extra(count=reminded))
        return reminded

    # --------------------------------------- 面试提醒（G-05 / P1-D）
    async def send_interview_reminders(self, *, now: datetime | None = None) -> int:
        """面试前 24h / 1h 给候选人发邮件提醒，同一场面试每个窗口只发一次。"""
        now_utc = now or now_utc_naive()
        sent = 0
        for candidate in await self.candidates.list_interview_scheduled():
            if (
                candidate.status != CandidateStatus.INTERVIEW_NOTIFIED
                or candidate.interview_time is None
                or not candidate.position_id
                or not candidate.email
            ):
                continue
            remaining_hours = (
                candidate.interview_time - now_utc
            ).total_seconds() / 3600
            window = reminder_window_hours(remaining_hours)
            if window is None:
                continue

            events = await self.events.list_for_object("candidate", candidate.id)
            current_time = candidate.interview_time.isoformat()
            if any(
                event.action == "interview.reminder_sent"
                and int((event.detail or {}).get("window_hours") or 0) == window
                and str((event.detail or {}).get("interview_time") or "") == current_time
                for event in events
            ):
                continue

            position = await self.session.get(Position, candidate.position_id)
            if position is None:
                continue
            result = await self.notification.send_interview_reminder(
                candidate, position, window_hours=window
            )
            if result.ok:
                sent += 1
        await self.session.commit()
        if sent:
            logger.info("interview.reminders_sent", extra=log_extra(count=sent))
        return sent

    @staticmethod
    def _count_status(candidates, status: str) -> int:
        return len([c for c in candidates if c.status == status])


def cycle_timestamp(value: datetime | None = None) -> int:
    return int((value or datetime.now()).strftime("%Y%m%d%H%M"))


__all__ = ["Orchestrator", "cycle_timestamp"]
