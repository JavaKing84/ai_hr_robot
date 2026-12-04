"""主管在各 IM 渠道上的身份绑定。

单平台切换时，同一个主管在飞书和钉钉各有一个外部 ID。绑定按渠道分开存：
- 飞书：``open_id`` + 绑定时所在群 ``chat_id``；
- 钉钉：``userId``（入站事件的 senderStaffId）+ ``openConversationId``。

这样 ``IM_CHANNEL`` 来回切换时，两边绑定都保留，不需要重新认领。

旧代码大量直接读 ``supervisors.bound_open_id`` / ``chat_id``。为了不一次性改
上百处查询，这两个旧字段保留为「当前渠道的投影」：启动或切换渠道时由
:mod:`repository.supervisor` 把当前渠道的绑定同步进去。
"""

from __future__ import annotations

from sqlalchemy import ForeignKey, Index, Integer, String, UniqueConstraint
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from model.base import TimestampMixin


class SupervisorBinding(TimestampMixin, Base):
    __tablename__ = "supervisor_bindings"
    __table_args__ = (
        # 一个主管在每个渠道只能有一条绑定
        UniqueConstraint(
            "supervisor_id", "channel", name="ux_supervisor_bindings_supervisor_channel"
        ),
        # 反查「这个外部账号是谁」的热路径
        Index("ix_supervisor_bindings_channel_user", "channel", "external_user_id"),
    )

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    supervisor_id: Mapped[int] = mapped_column(
        ForeignKey("supervisors.id", ondelete="CASCADE"), nullable=False
    )
    #: feishu | dingtalk
    channel: Mapped[str] = mapped_column(String(16), nullable=False)
    #: 飞书 open_id / 钉钉 userId
    external_user_id: Mapped[str] = mapped_column(String(128), nullable=False)
    #: 绑定时所在会话：飞书 chat_id / 钉钉 openConversationId
    chat_id: Mapped[str] = mapped_column(String(128), default="")


__all__ = ["SupervisorBinding"]
