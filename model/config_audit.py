"""配置变更审计表。

为什么单独一张表而不是写日志文件：配置改动要能按「谁、什么时候、改了哪几项、
为什么」反查。日志会轮转（``var/logs/app.log`` 只留几天），而这张表跟配置同寿命。

设计上刻意保守的两点：

1. **只记键名和摘要，不记值**。``.env`` 里大半是密钥；把新值写进审计等于把密钥
   抄了一份到另一个地方，删配置时还得记得删审计。
2. **审计失败不阻断保存**。配置已经写盘、业务已经按新配置跑起来了，
   这时候因为审计表写不进去就报"保存失败"，会让人误以为配置没生效。
   失败只记 error 日志（见 ``service/config_service.write_audit``）。
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

from sqlalchemy import Index, Integer, String, Text
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from model.base import JSONBType, UTCDateTime, utcnow_naive


class ConfigAudit(Base):
    __tablename__ = "config_audits"
    __table_args__ = (Index("ix_config_audits_created", "created_at"),)

    id: Mapped[int] = mapped_column(Integer, primary_key=True)

    #: models / system / departments / email / im
    section: Mapped[str] = mapped_column(String(32), nullable=False, default="")
    #: save（保存）/ revert（撤销）/ probe（模型探测）
    action: Mapped[str] = mapped_column(String(16), nullable=False, default="save")
    #: 改了哪几个配置键（只记键名，不记值）
    keys: Mapped[list[str]] = mapped_column(JSONBType, default=list)
    #: 改动原因（页面必填）。审计里"为什么改"比"改了什么"更值钱
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: 操作人。单口令阶段固定是 admin，将来加多用户时这里直接放用户名
    actor: Mapped[str] = mapped_column(String(64), nullable=False, default="admin")
    ip: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    #: ok / failed —— 记录这次保存最终有没有落盘成功
    result: Mapped[str] = mapped_column(String(16), nullable=False, default="ok")
    detail: Mapped[str] = mapped_column(Text, nullable=False, default="")

    #: 改动前后的配置摘要。两个值相同 = 内容没变（理论上会被"无变化"提前挡住）
    before_rev: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    after_rev: Mapped[str] = mapped_column(String(64), nullable=False, default="")

    created_at: Mapped[datetime] = mapped_column(UTCDateTime, default=utcnow_naive, nullable=False)

    def as_dict(self) -> dict[str, Any]:
        return {
            "id": self.id,
            "section": self.section,
            "action": self.action,
            "keys": list(self.keys or []),
            "reason": self.reason,
            "actor": self.actor,
            "ip": self.ip,
            "result": self.result,
            "detail": self.detail,
            "before_rev": self.before_rev,
            "after_rev": self.after_rev,
            "created_at": self.created_at.isoformat(timespec="seconds"),
        }

    def __repr__(self) -> str:  # pragma: no cover
        return f"<ConfigAudit {self.section}:{self.action} {self.result}>"


__all__ = ["ConfigAudit"]
