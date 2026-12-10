"""入站邮件事件（Resend webhook 等）的耐久队列。

设计目标：
- webhook 只做验签 + 落库 + 入队，不在请求里跑 LLM/解析；
- 同一 ``provider_event_id`` / ``email_id`` 只处理一次；
- 进程崩溃后能靠状态机重试，失败进 dead 状态供人工排查。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import DateTime, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from model.base import JSONBType, TimestampMixin


class InboundEmailEvent(TimestampMixin, Base):
    __tablename__ = "inbound_email_events"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    provider: Mapped[str] = mapped_column(String(16), default="resend", index=True)
    #: Svix 的 svix-id，重放时靠它去重。
    provider_event_id: Mapped[str] = mapped_column(String(128), unique=True, index=True)
    #: Resend 的 email_id，Receiving API 用它取正文/附件。
    email_id: Mapped[str] = mapped_column(String(128), default="", index=True)
    message_id: Mapped[str] = mapped_column(String(255), default="")
    event_type: Mapped[str] = mapped_column(String(64), default="")
    #: pending -> fetched -> validated -> processed；失败为 retryable / dead。
    status: Mapped[str] = mapped_column(String(16), default="pending", index=True)
    attempts: Mapped[int] = mapped_column(Integer, default=0)
    error: Mapped[str] = mapped_column(Text, default="")
    payload: Mapped[dict[str, Any]] = mapped_column(JSONBType, default=dict)
    received_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    processed_at: Mapped[datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)

    def __repr__(self) -> str:  # pragma: no cover
        return f"<InboundEmailEvent {self.provider_event_id} {self.status}>"


__all__ = ["InboundEmailEvent"]
