"""Resend 入站 webhook。

安全边界：
- 必须用原始 body 验签（svix-id / svix-timestamp / svix-signature）；
- 验签失败/过期直接 4xx，不写业务表；
- 验签通过后只落事件并快速返回，正文与附件由后台/重试任务通过 Receiving API 拉取。
"""

from __future__ import annotations

from fastapi import APIRouter, BackgroundTasks, HTTPException, Request, status

from client.resend import WebhookVerificationError, verify_webhook
from core.deps import get_container
from core.logging import get_logger, log_extra
from model.inbound_email_event import InboundEmailEvent
from service.resend_inbound import ResendInboundService

logger = get_logger(__name__)

router = APIRouter(prefix="/webhooks/resend", tags=["resend"])


async def _process_event(event_id: int) -> None:
    container = get_container()
    async with container.session_factory() as session:
        event = await session.get(InboundEmailEvent, event_id)
        if event is None:
            return
        service = ResendInboundService(session, container)
        try:
            await service.process_event(event)
        finally:
            await service.aclose()


@router.post("", status_code=status.HTTP_202_ACCEPTED)
@router.post("/", status_code=status.HTTP_202_ACCEPTED)
async def receive_webhook(request: Request, background: BackgroundTasks) -> dict[str, object]:
    container = get_container()
    secret = (container.settings.resend_webhook_secret or "").strip()
    raw = await request.body()
    try:
        payload = verify_webhook(raw, request.headers, secret)
    except WebhookVerificationError as exc:
        logger.warning("resend.webhook_rejected", extra=log_extra(reason=str(exc)))
        raise HTTPException(status_code=401, detail="webhook 验签失败") from exc

    if not isinstance(payload, dict):
        raise HTTPException(status_code=400, detail="payload 不是 JSON 对象")
    event_type = str(payload.get("type") or "")
    if event_type != "email.received":
        return {"ok": True, "ignored": True, "type": event_type}

    event_id = (request.headers.get("svix-id") or "").strip()
    if not event_id:
        raise HTTPException(status_code=400, detail="缺少 svix-id")
    data = payload.get("data") if isinstance(payload.get("data"), dict) else {}
    email_id = str(data.get("email_id") or "").strip()
    if not email_id:
        raise HTTPException(status_code=400, detail="事件缺少 data.email_id")

    async with container.session_factory() as session:
        service = ResendInboundService(session, container)
        try:
            event = await service.enqueue(payload, event_id=event_id)
        finally:
            await service.aclose()

    if event is None:
        return {"ok": True, "duplicate": True, "event_id": event_id}

    background.add_task(_process_event, event.id)
    return {"ok": True, "queued": True, "event_id": event_id, "email_id": email_id}


__all__ = ["router"]
