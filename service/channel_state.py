"""渠道激活：把「当前 IM 渠道」写进数据库，并在切换时只执行一次绑定投影。

单副本时代直接在 lifespan 里调 ``activate_channel`` 就够了；多副本会出两个问题：
1. 每次启动都全量清空并重写 ``supervisors.bound_open_id``，写放大且互相覆盖；
2. 某个副本 env 配错，会把全库绑定改成另一个渠道。

这里用 ``runtime_state`` 单行表 + PostgreSQL advisory lock 收口：
- 状态一致：什么也不做；
- 首次启动：写入并投影；
- 状态不一致：生产环境默认拒绝启动，必须显式允许一次切换。
"""

from __future__ import annotations

import asyncio

from core.deps import Container
from core.locks import LOCK_CHANNEL_SWITCH, advisory_lock
from core.logging import get_logger, log_extra
from core.exceptions import ConfigurationError
from repository.position import SupervisorRepository

logger = get_logger(__name__)


async def ensure_active_channel(
    container: Container,
    channel: str,
    *,
    allow_switch: bool,
) -> int:
    channel = (channel or "").strip().lower()
    async with advisory_lock(
        container.engine, LOCK_CHANNEL_SWITCH, name="im-channel"
    ) as acquired:
        if not acquired:
            # 另一个副本正在切换：等它把状态写完，再确认我们和它一致。
            for _ in range(20):
                await asyncio.sleep(0.25)
                async with container.session_factory() as session:
                    current = await SupervisorRepository(session).get_active_channel()
                if current == channel:
                    logger.info("im.channel.ready", extra=log_extra(channel=channel))
                    return 0
            raise ConfigurationError(
                "另一个副本正在切换 IM 渠道，等待超时；请检查所有副本的 IM_CHANNEL 是否一致"
            )

        async with container.session_factory() as session:
            repository = SupervisorRepository(session)
            current = await repository.get_active_channel()
            if current == channel:
                logger.info(
                    "im.channel.unchanged",
                    extra=log_extra(channel=channel),
                )
                return 0

            if current and not allow_switch:
                raise ConfigurationError(
                    f"数据库当前渠道是 {current}，本副本配置的是 {channel}。"
                    "如果是误配，请修正 IM_CHANNEL；如果确实要切换平台，"
                    "请先设置 ALLOW_IM_CHANNEL_SWITCH=true 启动一次完成投影，再移除该开关。"
                )

            restored = await repository.activate_channel(channel)
            await repository.set_active_channel(channel)
            await session.commit()
            logger.warning(
                "im.channel.switched",
                extra=log_extra(
                    from_channel=current or "(none)",
                    to_channel=channel,
                    restored=restored,
                ),
            )
            return restored


__all__ = ["ensure_active_channel"]
