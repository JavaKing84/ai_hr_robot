"""多群入站拉取：HR 协调群 + 全局群 + 所有主管绑定群。

单群部署时这里只有一个 chat_id，行为与原来完全一致；拆成「HR 群 + 部门群」后，
只拉全局群会漏掉部门群里的「通知张三…」——消息明明在，机器人却像没听见。
"""

from __future__ import annotations

from typing import Any, Iterable

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from config.settings import Settings
from core.logging import get_logger, log_extra
from model.supervisor import Supervisor

logger = get_logger(__name__)


async def poll_chat_ids(session: AsyncSession, settings: Settings) -> list[str]:
    """需要轮询的会话：HR 群、全局群、所有主管绑定群（去重、保序）。"""
    chat_ids: list[str] = []
    for value in (settings.feishu_hr_chat_id, settings.feishu_chat_id):
        chat_id = (value or "").strip()
        if chat_id and chat_id not in chat_ids:
            chat_ids.append(chat_id)

    rows = await session.execute(
        select(Supervisor.chat_id).where(Supervisor.chat_id.isnot(None))
    )
    for value in rows.scalars().all():
        chat_id = (value or "").strip()
        if chat_id and chat_id not in chat_ids:
            chat_ids.append(chat_id)
    return chat_ids


async def list_messages(
    session: AsyncSession,
    settings: Settings,
    feishu: Any,
    *,
    start_time: int | None = None,
    page_size: int = 20,
) -> list[dict[str, Any]]:
    """从所有需要轮询的会话拉消息，按 message_id 去重。

    某个群拉取失败（无权限 / 临时错误）只记日志，不影响其他群。
    """
    items: list[dict[str, Any]] = []
    seen: set[str] = set()
    for chat_id in await poll_chat_ids(session, settings):
        try:
            chunk: Iterable[dict[str, Any]] = await feishu.list_chat_messages(
                chat_id, start_time=start_time, page_size=page_size
            )
        except Exception:  # noqa: BLE001 - 一个群失败不拖垮整轮
            logger.exception("feishu.poll_chat_failed", extra=log_extra(chat_id=chat_id))
            continue
        for item in chunk:
            message_id = str(item.get("message_id") or "")
            if message_id and message_id in seen:
                continue
            if message_id:
                seen.add(message_id)
            item["_chat_id"] = chat_id
            items.append(item)
    return items


__all__ = ["list_messages", "poll_chat_ids"]
