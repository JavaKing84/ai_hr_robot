"""运行时状态：当前生效渠道 + **配置生效凭证**。

为什么需要落库：``supervisors.bound_open_id`` / ``chat_id`` 是单值投影字段，
只能表示一个渠道。多副本部署时，如果每个副本启动都按自己的环境变量重写投影，
配错的副本会把全库绑定改成另一个渠道。

做法：第一次启动写入当前渠道并执行投影；之后启动只做比对。
- 相同：跳过，不再重复写；
- 不同：生产环境默认拒绝启动，必须显式打开 ``ALLOW_IM_CHANNEL_SWITCH``
  完成一次切换，避免「某个副本配错 env 悄悄把平台切了」。

表里只有一行，``id`` 固定为 1。

2026-12-10 新增 ``config_loaded_rev`` / ``config_loaded_at``：配置台保存的成功只证明
"磁盘写对了"，进程内存里的配置要重启才换。把「本进程实际加载的配置摘要」记在这里，
页面就能区分三件事——已生效 / 待重启 / **重启了但加载结果和磁盘不一致**（最后这种
通常意味着某个 yaml 解析失败被静默跳过，或同名草稿盖掉了修改）。
"""

from __future__ import annotations

from datetime import datetime

from sqlalchemy import Boolean, Integer, String
from sqlalchemy.orm import Mapped, mapped_column

from core.db import Base
from model.base import TimestampMixin, UTCDateTime


class RuntimeState(TimestampMixin, Base):
    __tablename__ = "runtime_state"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, default=1)
    #: 当前生效渠道：feishu | dingtalk
    active_im_channel: Mapped[str] = mapped_column(String(16), default="", nullable=False)

    # ---------------------------------------------------------------- 生效凭证
    #: 本进程启动时实际加载的配置摘要（见 service/config_state.compute_rev）
    config_loaded_rev: Mapped[str] = mapped_column(String(64), default="", nullable=False)
    #: 本进程加载配置的时刻（naive UTC）。用于区分「还没重启」和「重启了但不对」
    config_loaded_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)

    # ---------------------------------------------------------------- 模型探测
    #: 最近一次保存后自动探测的结果：True 通 / False 不通 / None 未验证
    llm_probe_ok: Mapped[bool | None] = mapped_column(Boolean, nullable=True)
    llm_probe_detail: Mapped[str] = mapped_column(String(255), default="", nullable=False)
    llm_probe_at: Mapped[datetime | None] = mapped_column(UTCDateTime, nullable=True)


__all__ = ["RuntimeState"]
