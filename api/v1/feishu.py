"""飞书 Webhook：事件接收与分流。

路由范式借鉴 ``Dify-FeiShu-bot`` 的「一个 bot 一个 router + /webhook」写法，
事件解析、解密与签名相关能力交给官方 SDK（``client/feishu.py`` 封装）。

支持的 event_type：
- ``im.message.receive_v1``：主管在飞书里自由文本回复面试安排
- ``card.action.trigger``：主管点击卡片按钮（与自由文本进入同一个解析入口）
"""

from __future__ import annotations

import hashlib
import json
from typing import Any

from fastapi import APIRouter, Depends, Request

from core.deps import Services, get_services
from core.locks import advisory_lock
from core.logging import get_logger, log_extra
from schema.candidate import FeishuWebhookResponse

logger = get_logger(__name__)

router = APIRouter(prefix="/feishu", tags=["feishu"])


@router.post("/webhook", response_model=FeishuWebhookResponse, summary="飞书事件回调")
async def feishu_webhook(request: Request, services: Services = Depends(get_services)) -> Any:
    if not services.container.settings.im_is_feishu:
        # 切到钉钉后，飞书后台的回调可能还在投递；不能让它继续写同一套业务表。
        logger.warning(
            "feishu.webhook.disabled",
            extra=log_extra(im_channel=services.container.settings.im_channel),
        )
        return FeishuWebhookResponse(
            ok=False,
            event_type="ignored",
            handled=False,
            detail={"reason": "当前 IM_CHANNEL 不是 feishu，飞书 webhook 已停用"},
        )
    client = services.container.feishu
    raw = await request.body()
    payload = client.decode_webhook(raw, dict(request.headers))

    # 飞书后台配置回调地址时的挑战应答
    if payload.get("type") == "url_verification" or "challenge" in payload:
        return {"challenge": payload.get("challenge", "")}

    event_type = client.event_type(payload)
    inbound = client.normalize_event(payload)
    if inbound is None:
        logger.info("feishu.event_ignored", extra=log_extra(event_type=event_type))
        return FeishuWebhookResponse(ok=True, event_type=event_type, handled=False)

    logger.info(
        "feishu.event_received",
        extra=log_extra(event_type=event_type, sender=inbound.sender_id, chars=len(inbound.text)),
    )

    # 飞书 3 秒内没收到 200 会重投同一条事件。重复处理会让主管收到两遍请示、
    # 候选人收到两封改期确认——按 (channel, message_id) 在入口挡掉。
    if inbound.message_id and await services.messages.seen_inbound("feishu", inbound.message_id):
        logger.info("feishu.duplicate_skipped", extra=log_extra(message_id=inbound.message_id))
        return FeishuWebhookResponse(
            ok=True, event_type=event_type, handled=False, detail={"reason": "重复回调"}
        )

    # 多副本下「先查后处理」仍有竞态：两个副本可能同时看到一个未处理的消息。
    # 用消息级 advisory lock 串行化，后到的副本处理时会被 seen_inbound 挡住。
    if not inbound.message_id:
        return await _dispatch_inbound(services, client, event_type, inbound, payload)
    lock_key = _inbound_lock_key(inbound.channel, inbound.message_id)
    async with advisory_lock(services.container.engine, lock_key, name="feishu-inbound") as acquired:
        if not acquired:
            logger.info(
                "feishu.inbound_busy",
                extra=log_extra(message_id=inbound.message_id),
            )
            return FeishuWebhookResponse(
                ok=True,
                event_type=event_type,
                handled=False,
                detail={"reason": "同一条消息正在被其他实例处理"},
            )
        return await _dispatch_inbound(services, client, event_type, inbound, payload)


async def _dispatch_inbound(
    services: Services,
    client: Any,
    event_type: str,
    inbound: Any,
    payload: dict[str, Any],
) -> FeishuWebhookResponse:
    # 拿到消息级锁后再查一次：等待期间另一个副本可能已经处理完。
    if inbound.message_id and await services.messages.seen_inbound("feishu", inbound.message_id):
        logger.info("feishu.duplicate_skipped", extra=log_extra(message_id=inbound.message_id))
        return FeishuWebhookResponse(
            ok=True, event_type=event_type, handled=False, detail={"reason": "重复回调"}
        )
    # 图片消息（主管发招聘需求截图）：取 image_key → 下载 → 交给招聘需求通道。
    image_key = _image_key(payload)
    if image_key and not inbound.text:
        image = await client.download_resource(inbound.message_id, image_key, resource_type="image")
        if image:
            outcome = await services.feedback.handle_image(inbound, image)
            return FeishuWebhookResponse(
                ok=True,
                event_type=event_type,
                handled=outcome.handled,
                detail={"action": outcome.action, **outcome.detail, "reply": outcome.reply_text[:200]},
            )

    # 文件消息（主管直接发简历）：取 file_key → 校验 → 下载 → 入库。
    # 校验/下载/入库统一在 FeedbackService 里做，主动拉群走同一条路径。
    file_key = _file_key(payload)
    if file_key and not inbound.text:
        outcome = await services.feedback.handle_file_message(
            inbound,
            file_key=file_key,
            filename=_file_name(payload),
            size=_file_size(payload),
            download=lambda message_id, key: client.download_resource(
                message_id, key, resource_type="file"
            ),
        )
        return FeishuWebhookResponse(
            ok=True,
            event_type=event_type,
            handled=outcome.handled,
            detail={"action": outcome.action, **outcome.detail, "reply": outcome.reply_text[:200]},
        )

    outcome = await services.feedback.handle(inbound)
    return FeishuWebhookResponse(
        ok=True,
        event_type=event_type,
        handled=outcome.handled,
        detail={"action": outcome.action, **outcome.detail, "reply": outcome.reply_text[:200]},
    )


def _inbound_lock_key(channel: str, message_id: str) -> int:
    digest = hashlib.blake2b(f"{channel}:{message_id}".encode(), digest_size=8).digest()
    # pg_advisory_lock 的 key 是 signed bigint，最高位必须为 0。
    return int.from_bytes(digest, "big") & 0x7FFFFFFFFFFFFFFF


def _image_key(payload: dict[str, Any]) -> str:
    """飞书图片消息的 image_key 在 event.message.content 里（JSON 字符串）。"""
    message = (payload.get("event") or {}).get("message") or {}
    if (message.get("message_type") or "") != "image":
        return ""
    raw = message.get("content") or "{}"
    try:
        return str(json.loads(raw).get("image_key") or "")
    except (TypeError, ValueError):
        return ""


def _file_content(payload: dict[str, Any]) -> dict[str, Any]:
    """飞书文件消息的 content：``{"file_key": ..., "file_name": ..., "file_size": ...}``。"""
    message = (payload.get("event") or {}).get("message") or {}
    if (message.get("message_type") or "") != "file":
        return {}
    raw = message.get("content") or "{}"
    try:
        data = json.loads(raw)
    except (TypeError, ValueError):
        return {}
    return data if isinstance(data, dict) else {}


def _file_key(payload: dict[str, Any]) -> str:
    return str(_file_content(payload).get("file_key") or "")


def _file_name(payload: dict[str, Any]) -> str:
    return str(_file_content(payload).get("file_name") or "")


def _file_size(payload: dict[str, Any]) -> int:
    try:
        return int(_file_content(payload).get("file_size") or 0)
    except (TypeError, ValueError):
        return 0
