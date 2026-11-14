"""候选人数据的合规出口：软删除、恢复、导出、保留期抹除。

为什么不是物理删除：事件流水（events.object_id）、漏斗统计、messages 都引用
候选人主键，物理删行等于把留痕一起抹掉——出了纠纷连「当时给他发过什么」
都查不到。所以分两步：

1. **软删除**（``deleted_at`` 打标）：所有业务查询自动排除（见
   ``CandidateRepository._not_deleted``），简历包、待派发、排期冲突都不再有他；
   挂起的面试通知草稿同时作废，避免「人删了、HR 一点确认邮件又发出去」。
2. **保留期抹除**（``purge_expired``）：超过 ``candidate_retention_days`` 后，
   PII 字段抹空、磁盘上的简历原件删除，只留一行骨架供统计引用。

导出（``export_candidate``）是「把数据还给本人」的出口：一份 JSON 落
``var/exports/``，含结构化字段、事件流水与收发记录，动作本身也留痕。
"""

from __future__ import annotations

import json
from datetime import timedelta
from pathlib import Path
from typing import Any

from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import Settings
from core.exceptions import ConflictError, NotFoundError
from core.logging import get_logger, log_extra
from core.paths import resolve_resume_path
from core.timeparse import now_utc_naive
from model.candidate import Candidate, CandidateStatus
from model.event import Actor
from model.message import Channel, Direction, Message
from repository.candidate import CandidateRepository
from repository.event import EventRepository
from sqlalchemy import select

logger = get_logger(__name__)

#: purge 时抹掉的 PII 字段 → 抹成什么。分数、状态、职位、时间戳保留（统计用）。
_SCRUB_VALUES: dict[str, Any] = {
    "name": "已删除",
    "email": "",
    "phone": "",
    "school": "",
    "major": "",
    "skills": [],
    "project_highlights": [],
    "summary": "",
    "structured": {},
    "resume_text": "",
    "resume_path": "",
    "resume_filename": "",
    "resume_sha256": "",
    "resume_size_bytes": 0,
    "interview_location": "",
}


class PrivacyService:
    """软删除/导出/抹除的用例服务：随 ``Services`` 装配，接口层直接调用。"""

    def __init__(self, session: AsyncSession, settings: Settings) -> None:
        self.session = session
        self.settings = settings
        self.candidates = CandidateRepository(session)
        self.events = EventRepository(session)

    async def _get(self, candidate_id: int) -> Candidate:
        candidate = await self.session.get(Candidate, candidate_id)
        if candidate is None:
            raise NotFoundError(f"候选人 {candidate_id} 不存在")
        return candidate

    # ------------------------------------------------- 软删除 / 恢复
    async def soft_delete(self, candidate_id: int, *, reason: str = "") -> Candidate:
        candidate = await self._get(candidate_id)
        if candidate.deleted_at is not None:
            raise ConflictError(f"候选人 {candidate_id} 已在删除状态（{candidate.deleted_at}）")

        candidate.deleted_at = now_utc_naive()
        candidate.deleted_reason = reason[:255]
        # 人都要删了，挂起的面试通知草稿必须一起作废——否则 HR 之后点「确认」，
        # 邮件照样发到一个已经要求删除数据的人手里。
        cancelled_drafts = await self._cancel_pending_drafts(candidate.id)
        await self.session.flush()
        await self.events.record(
            "candidate.soft_deleted",
            actor=Actor.HR,
            object_type="candidate",
            object_id=candidate.id,
            from_state=candidate.status,
            to_state=candidate.status,
            detail={
                "reason": reason[:200],
                "cancelled_draft_ids": cancelled_drafts,
                "retention_days": self.settings.candidate_retention_days,
            },
            note="软删除：业务查询全部排除；保留期到期后 purge 抹除 PII",
        )
        await self.session.commit()
        logger.info(
            "candidate.soft_deleted",
            extra=log_extra(candidate_id=candidate.id, drafts_cancelled=len(cancelled_drafts)),
        )
        return candidate

    async def restore(self, candidate_id: int) -> Candidate:
        candidate = await self._get(candidate_id)
        if candidate.deleted_at is None:
            raise ConflictError(f"候选人 {candidate_id} 不在删除状态")
        deleted_at, reason = candidate.deleted_at, candidate.deleted_reason
        candidate.deleted_at = None
        candidate.deleted_reason = ""
        await self.session.flush()
        await self.events.record(
            "candidate.restored",
            actor=Actor.HR,
            object_type="candidate",
            object_id=candidate.id,
            from_state=candidate.status,
            to_state=candidate.status,
            detail={"was_deleted_at": deleted_at.isoformat() if deleted_at else "", "reason": reason},
            note="HR 撤销删除，候选人回到业务视图",
        )
        await self.session.commit()
        logger.info("candidate.restored", extra=log_extra(candidate_id=candidate.id))
        return candidate

    # ------------------------------------------------- 导出
    async def export_candidate(self, candidate_id: int) -> tuple[dict[str, Any], Path]:
        """导出候选人全部数据为 JSON（含软删除的——本人要自己的数据，删了也得给）。"""
        candidate = await self._get(candidate_id)
        events = await self.events.list_for_object("candidate", candidate.id)
        messages = await self.session.execute(
            select(Message)
            .where(Message.candidate_id == candidate.id)
            .order_by(Message.id)
        )
        payload: dict[str, Any] = {
            "exported_at": now_utc_naive().isoformat(),
            "candidate": {
                column: getattr(candidate, column)
                for column in (
                    "id", "name", "email", "phone", "position_code", "department",
                    "education_level", "school", "major", "years_experience",
                    "skills", "project_highlights", "summary", "structured",
                    "resume_filename", "score", "status", "source",
                    "first_seen_at", "last_seen_at", "interview_time",
                    "interview_location", "deleted_at", "deleted_reason",
                )
            },
            "events": [
                {
                    "action": e.action, "actor": e.actor,
                    "from_state": e.from_state, "to_state": e.to_state,
                    "detail": e.detail or {}, "note": e.note,
                    "occurred_at": e.occurred_at.isoformat() if e.occurred_at else None,
                }
                for e in events
            ],
            "messages": [
                {
                    "channel": m.channel, "direction": m.direction, "subject": m.subject,
                    "body": m.body, "status": m.status,
                    "created_at": m.created_at.isoformat() if m.created_at else None,
                }
                for m in messages.scalars().all()
            ],
        }
        # datetime 统一转字符串，json 才吃得下
        for key, value in list(payload["candidate"].items()):
            if hasattr(value, "isoformat"):
                payload["candidate"][key] = value.isoformat()

        export_dir = Path(self.settings.var_dir) / "exports"
        export_dir.mkdir(parents=True, exist_ok=True)
        stamp = now_utc_naive().strftime("%Y%m%d_%H%M%S")
        path = export_dir / f"candidate_{candidate.id}_{stamp}.json"
        path.write_text(json.dumps(payload, ensure_ascii=False, indent=2), encoding="utf-8")

        await self.events.record(
            "candidate.exported",
            actor=Actor.HR,
            object_type="candidate",
            object_id=candidate.id,
            from_state=candidate.status,
            to_state=candidate.status,
            detail={"path": str(path), "events": len(payload["events"]), "messages": len(payload["messages"])},
            note="HR 导出候选人数据（含事件与收发留痕）",
        )
        await self.session.commit()
        logger.info("candidate.exported", extra=log_extra(candidate_id=candidate.id, path=str(path)))
        return payload, path

    # ------------------------------------------------- 保留期抹除
    async def purge_expired(self, *, retention_days: int | None = None) -> dict[str, int]:
        """抹除保留期已到的软删除记录：PII 字段清空 + 删除简历原件。行保留。

        返回 {"purged": n, "files_removed": m}。只动显式软删除且过期的记录，
        跑两遍幂等（第二次 PII 已是空值，只多写一条事件都没有——靠 name 判断跳过）。
        """
        days = retention_days or self.settings.candidate_retention_days
        cutoff = now_utc_naive() - timedelta(days=days)
        expired = await self.candidates.list_soft_deleted_before(cutoff)

        purged = 0
        files_removed = 0
        for candidate in expired:
            if candidate.name == _SCRUB_VALUES["name"] and not candidate.email:
                continue  # 已抹过，幂等跳过
            path = resolve_resume_path(candidate.resume_path)
            had_file = bool(path and path.exists())
            if had_file:
                path.unlink()
                files_removed += 1
                logger.info(
                    "candidate.resume_file_removed",
                    extra=log_extra(candidate_id=candidate.id, path=str(path)),
                )
            scrubbed_from = {"name": candidate.name, "email": candidate.email}
            for field_name, value in _SCRUB_VALUES.items():
                setattr(candidate, field_name, value)
            await self.session.flush()
            await self.events.record(
                "candidate.purged",
                actor=Actor.SYSTEM,
                object_type="candidate",
                object_id=candidate.id,
                from_state=candidate.status,
                to_state=candidate.status,
                detail={"retention_days": days, "had_file": had_file, **scrubbed_from},
                note="保留期到期：PII 已抹除、原件已删除，仅留骨架供统计引用",
            )
            purged += 1

        await self.session.commit()
        logger.info("candidate.purge_done", extra=log_extra(purged=purged, files_removed=files_removed))
        return {"purged": purged, "files_removed": files_removed}

    # ------------------------------------------------- 内部
    async def _cancel_pending_drafts(self, candidate_id: int) -> list[int]:
        """作废该候选人所有待确认的面试通知草稿，返回草稿 message id。"""
        result = await self.session.execute(
            select(Message).where(
                Message.candidate_id == candidate_id,
                Message.channel == Channel.EMAIL,
                Message.direction == Direction.OUTBOUND,
                Message.status == "pending_approval",
            )
        )
        cancelled: list[int] = []
        for record in result.scalars().all():
            record.status = "cancelled"
            cancelled.append(record.id)
            await self.events.record(
                "interview.notice_cancelled",
                actor=Actor.HR,
                object_type="candidate",
                object_id=candidate_id,
                from_state=CandidateStatus.INTERVIEW_PENDING_CONFIRM,
                to_state=CandidateStatus.INTERVIEW_PENDING_CONFIRM,
                detail={"message_id": record.external_id, "trigger": "soft_delete"},
                note="候选人被软删除，挂起的面试通知草稿一并作废",
            )
        return cancelled


__all__ = ["PrivacyService"]
