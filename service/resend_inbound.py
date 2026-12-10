"""Resend 入站事件处理：耐久队列 + 复用现有邮件分流管道。"""

from __future__ import annotations

from datetime import datetime, timezone
from typing import Any

from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from client.resend import ResendClient, ResendError
from core.deps import Container, build_services
from core.logging import get_logger, log_extra
from model.inbound_email_event import InboundEmailEvent

logger = get_logger(__name__)

#: 自动重试上限；超过后进 dead，等人工处理。
MAX_ATTEMPTS = 5

PROCESSED = "processed"
DEAD = "dead"
RETRYABLE = "retryable"


class ResendInboundService:
    def __init__(self, session: AsyncSession, container: Container) -> None:
        self.session = session
        self.container = container
        self.client = ResendClient(container.settings)

    async def enqueue(self, payload: dict[str, Any], *, event_id: str) -> InboundEmailEvent | None:
        """把 webhook 事件落库；重复事件返回 None（幂等）。"""
        data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
        event = InboundEmailEvent(
            provider="resend",
            provider_event_id=event_id,
            email_id=str(data.get("email_id") or ""),
            message_id=str(data.get("message_id") or ""),
            event_type=str(payload.get("type") or ""),
            status="pending",
            payload=payload,
        )
        self.session.add(event)
        try:
            await self.session.commit()
        except IntegrityError:
            await self.session.rollback()
            logger.info("resend.webhook_duplicate", extra=log_extra(event_id=event_id))
            return None
        return event

    async def process_event(self, event: InboundEmailEvent) -> str:
        """处理一条事件；返回最终状态。异常不外抛，写入 error 供重试/排查。"""
        if event.status == PROCESSED:
            return PROCESSED
        if not event.email_id:
            event.status = DEAD
            event.error = "事件缺少 email_id"
            await self.session.commit()
            return DEAD

        event.status = "fetched"
        event.attempts = int(event.attempts or 0) + 1
        await self.session.commit()

        try:
            email = await self.client.fetch_inbound(event.email_id)
            event.status = "validated"
            await self.session.commit()

            services = build_services(self.session, self.container)
            outcome = await services.inbound.handle_email(email)
            event.status = PROCESSED
            event.processed_at = datetime.now(timezone.utc).replace(tzinfo=None)
            event.error = ""
            await self.session.commit()
            logger.info(
                "resend.event_processed",
                extra=log_extra(event_id=event.provider_event_id, kind=outcome.kind),
            )
            return PROCESSED
        except Exception as exc:  # noqa: BLE001 - 事件失败要可重试，不能让 webhook 崩
            await self.session.rollback()
            event = await self.session.get(InboundEmailEvent, event.id)
            if event is None:
                return DEAD
            # 本次尝试在进入 try 之前已经 +1 并提交；这里**不能再加一次**。
            # 加两次的后果是「一次失败算两次」，配置的上限 5 次实际第 3 次就进 dead，
            # 网络抖一下事件就永久卡死，只能在库里手工改。
            event.error = f"{type(exc).__name__}: {exc}"[:1000]
            event.status = DEAD if int(event.attempts or 0) >= MAX_ATTEMPTS else RETRYABLE
            await self.session.commit()
            logger.warning(
                "resend.event_failed",
                extra=log_extra(
                    event_id=event.provider_event_id,
                    attempts=event.attempts,
                    status=event.status,
                    error=event.error,
                ),
            )
            return event.status

    async def process_pending(self, limit: int = 10) -> int:
        rows = (
            await self.session.execute(
                select(InboundEmailEvent)
                .where(InboundEmailEvent.status.in_(("pending", RETRYABLE)))
                .order_by(InboundEmailEvent.id.asc())
                .limit(limit)
                # 多副本/后台任务与定时重试并存时，同一行只允许一个执行者领取；
                # 否则两处会同时调 Receiving API、重复走一遍入站分流。
                .with_for_update(skip_locked=True)
            )
        ).scalars().all()
        done = 0
        for event in rows:
            status = await self.process_event(event)
            if status == PROCESSED:
                done += 1
        return done

    async def aclose(self) -> None:
        await self.client.aclose()


async def process_pending_events(container: Container, limit: int = 10) -> int:
    """定时任务入口：自己开 session，处理积压事件。"""
    async with container.session_factory() as session:
        service = ResendInboundService(session, container)
        try:
            return await service.process_pending(limit=limit)
        finally:
            await service.aclose()


__all__ = [
    "DEAD",
    "MAX_ATTEMPTS",
    "PROCESSED",
    "RETRYABLE",
    "ResendInboundService",
    "process_pending_events",
]
