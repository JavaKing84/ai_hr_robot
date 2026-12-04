"""运行时渠道状态：记录当前生效的 IM 渠道。

为什么需要落库：``supervisors.bound_open_id`` / ``chat_id`` 是单值投影字段，
只能表示一个渠道。多副本部署时，如果每个副本启动都按自己的环境变量重写投影，
配错的副本会把全库绑定改成另一个渠道。

做法：第一次启动写入当前渠道并执行投影；之后启动只做比对。
- 相同：跳过，不再重复写；
- 不同：生产环境默认拒绝启动，必须显式打开 ``ALLOW_IM_CHANNEL_SWITCH``
  完成一次切换，避免「某个副本配错 env 悄悄把平台切了」。

表里只有一行，``id`` 固定为 1。
"""

from __future__ import annotations

from sqlalchemy import Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from model.base import TimestampMixin


class RuntimeState(TimestampMixin, Base):
    __tablename__ = "runtime_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    #: 当前生效渠道：feishu | dingtalk
    active_im_channel: Mapped[str] = mapped_column(String(16), default="", nullable=False)


__all__ = ["RuntimeState"]
