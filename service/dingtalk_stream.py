"""钉钉 Stream 消费：长连接收消息 → 归一 → 投给统一的反馈解析管道。

为什么单独一层而不是塞进客户端：
- 客户端只负责「一个请求/一条消息怎么翻译」，不持有数据库会话与业务服务；
- Stream 的启动/停止、3 秒 ack、断线重连、消息队列与去重属于接入层职责；
- 业务入口仍是 :meth:`FeedbackService.handle`，与飞书 webhook / 轮询完全同一条管道。

多副本：
Stream 消息是「投递给某个已连接客户端」的，如果每个副本都连，同一事件可能被多个
副本处理，出现重复发通知。这里用 PostgreSQL 会话级 advisory lock 做单活：
只有一个副本真正建立 Stream 连接，其余副本每 15 秒尝试接管；持有锁的进程挂掉后，
连接断开、锁自动释放，另一个副本会在下个周期接上。

线程模型：
``dingtalk_stream`` 的 ``start_forever()`` 是阻塞调用，放在守护线程里跑；
回调 ``process`` 在 SDK 的线程池里执行，只做「入队」后立刻返回，保证 3 秒内 ack。
真正的数据库与业务处理在事件循环的消费协程里串行执行。
"""

from __future__ import annotations

import asyncio
import threading
from typing import Any

from sqlalchemy import text

from config.settings import Settings
from core.deps import Container, build_services
from core.locks import LOCK_DINGTALK_STREAM
from core.logging import get_logger, log_extra
from model.message import Channel

logger = get_logger(__name__)


class _QueueHandler:
    """把 SDK 回调转成队列元素。

    不直接继承 ``AsyncChatbotHandler``：SDK 版本差异会让导入在无依赖环境失败。
    这里按鸭子类型实现 ``process``，由 :class:`DingTalkStreamService` 在真正启动时
    动态绑定到 SDK 的 handler 基类。
    """

    def __init__(self, loop: asyncio.AbstractEventLoop, queue: asyncio.Queue[dict[str, Any]]):
        self._loop = loop
        self._queue = queue

    def process(self, callback: Any) -> None:
        data = getattr(callback, "data", None)
        if not isinstance(data, dict):
            data = {}
        if not data:
            return
        try:
            self._loop.call_soon_threadsafe(self._offer, data)
        except RuntimeError:
            # 事件循环已经关闭（进程退出阶段），丢掉这条，不要让 SDK 线程崩。
            logger.warning("dingtalk.stream.loop_closed")

    def _offer(self, data: dict[str, Any]) -> None:
        try:
            self._queue.put_nowait(data)
        except asyncio.QueueFull:
            # 队列满时宁可丢一条并告警，也不能让 SDK 回调线程抛异常。
            logger.error(
                "dingtalk.stream.queue_full",
                extra=log_extra(message_id=data.get("msgId") or data.get("messageId")),
            )


class DingTalkStreamService:
    def __init__(self, container: Container) -> None:
        self.container = container
        self.settings: Settings = container.settings
        self._queue: asyncio.Queue[dict[str, Any]] | None = None
        self._consumer: asyncio.Task[None] | None = None
        self._leadership: asyncio.Task[None] | None = None
        self._thread: threading.Thread | None = None
        self._stop = threading.Event()
        self._stop_async = asyncio.Event()
        self._sdk_client: Any = None
        self._loop: asyncio.AbstractEventLoop | None = None
        self._leader_conn: Any = None

    @property
    def enabled(self) -> bool:
        return self.settings.im_is_dingtalk and self.settings.dingtalk_live

    async def start(self) -> None:
        if not self.enabled:
            logger.info(
                "dingtalk.stream.disabled",
                extra=log_extra(
                    im_channel=self.settings.im_channel,
                    dingtalk_mode=self.settings.dingtalk_mode,
                    hint="仅在 IM_CHANNEL=dingtalk 且 DINGTALK_MODE=live 时启动",
                ),
            )
            return
        self._loop = asyncio.get_running_loop()
        self._stop.clear()
        self._stop_async.clear()
        self._leadership = asyncio.create_task(
            self._leadership_loop(), name="dingtalk-stream-leadership"
        )
        logger.info("dingtalk.stream.supervisor_started")

    async def stop(self) -> None:
        self._stop.set()
        self._stop_async.set()
        await self._stop_worker()
        if self._leadership is not None:
            self._leadership.cancel()
            try:
                await self._leadership
            except asyncio.CancelledError:
                pass
            self._leadership = None
        logger.info("dingtalk.stream.stopped")

    # ------------------------------------------------------------- 单活与生命周期
    async def _leadership_loop(self) -> None:
        """抢 advisory lock；拿到才真正连 Stream，拿不到就等待接管。"""
        while not self._stop_async.is_set():
            conn = None
            try:
                conn = await self.container.engine.connect()
                # 取锁连接用 AUTOCOMMIT：``pg_try_advisory_lock`` 是**会话级**锁，
                # 与事务无关。默认 autobegin 会把这条连接一直留在
                # ``idle in transaction``（实测 37 分钟不结束），持有旧快照、
                # 挡住该库的 autovacuum；PG 若配了 idle_in_transaction_session_timeout
                # 还会直接把连接掐掉，单活锁随之丢失。
                await conn.execution_options(isolation_level="AUTOCOMMIT")
                acquired = bool(
                    await conn.scalar(
                        text("SELECT pg_try_advisory_lock(:key)"),
                        {"key": LOCK_DINGTALK_STREAM},
                    )
                )
                if not acquired:
                    await conn.close()
                    conn = None
                    await asyncio.sleep(15)
                    continue

                self._leader_conn = conn
                logger.info("dingtalk.stream.leader")
                self._start_worker()

                # 持锁期间定期探活。SDK 没有 stop()，不能在同一进程里安全地
                # 停掉旧连接再重连，所以连接异常只告警、不主动放弃单活；
                # 进程退出时 PG 会自动释放锁，由其他副本接管。
                while not self._stop_async.is_set():
                    await asyncio.sleep(10)
                    try:
                        await conn.scalar(text("SELECT 1"))
                    except Exception:  # noqa: BLE001
                        logger.error("dingtalk.stream.lock_connection_lost")
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 启动失败不能拖垮整个应用
                logger.exception("dingtalk.stream.leadership_failed")
                await asyncio.sleep(5)
            finally:
                await self._stop_worker()
                if conn is not None:
                    try:
                        await conn.execute(
                            text("SELECT pg_advisory_unlock(:key)"),
                            {"key": LOCK_DINGTALK_STREAM},
                        )
                        await conn.commit()
                    except Exception:  # noqa: BLE001
                        logger.warning("dingtalk.stream.unlock_failed")
                    await conn.close()
                    self._leader_conn = None

    def _start_worker(self) -> None:
        if self._thread is not None and self._thread.is_alive():
            return
        self._queue = asyncio.Queue(maxsize=500)
        self._stop.clear()
        self._consumer = asyncio.create_task(self._consume(), name="dingtalk-stream-consumer")
        self._thread = threading.Thread(
            target=self._blocking_run, name="dingtalk-stream", daemon=True
        )
        self._thread.start()
        logger.info("dingtalk.stream.worker_started")

    async def _stop_worker(self) -> None:
        self._stop.set()
        client = self._sdk_client
        self._sdk_client = None
        if client is not None and hasattr(client, "stop"):
            try:
                client.stop()
            except Exception:  # noqa: BLE001 - 关闭阶段不抛
                logger.exception("dingtalk.stream.stop_failed")
        if self._thread is not None and self._thread.is_alive():
            await asyncio.to_thread(self._thread.join, 3.0)
        self._thread = None
        if self._consumer is not None:
            self._consumer.cancel()
            try:
                await self._consumer
            except asyncio.CancelledError:
                pass
            self._consumer = None
        self._queue = None

    # ----------------------------------------------------------------- 线程侧
    def _blocking_run(self) -> None:
        loop = self._loop
        if loop is None:
            return
        while not self._stop.is_set():
            try:
                self._connect_and_run(loop)
            except Exception:  # noqa: BLE001 - 断线后重连，不在线程里终结进程
                logger.exception("dingtalk.stream.connection_failed")
            if self._stop.wait(5.0):
                break

    def _connect_and_run(self, loop: asyncio.AbstractEventLoop) -> None:
        import dingtalk_stream

        credential = dingtalk_stream.Credential(
            self.settings.dingtalk_client_id_value,
            (self.settings.dingtalk_app_secret or "").strip(),
        )
        client = dingtalk_stream.DingTalkStreamClient(credential)

        base = _QueueHandler(loop, self._queue) if self._queue is not None else None
        if base is None:
            return

        # 尽量复用 SDK 的 AsyncChatbotHandler（它负责及时 ack）；拿不到就退回鸭子类型。
        try:
            handler_cls = type(
                "QueueChatbotHandler",
                (dingtalk_stream.AsyncChatbotHandler,),
                {"process": lambda _, callback: base.process(callback)},
            )
        except Exception:  # noqa: BLE001
            handler_cls = type(
                "QueueChatbotHandler",
                (),
                {"process": lambda _, callback: base.process(callback)},
            )
        client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, handler_cls())
        self._sdk_client = client
        logger.info("dingtalk.stream.connecting")
        client.start_forever()

    # ----------------------------------------------------------------- 循环侧
    async def _consume(self) -> None:
        assert self._queue is not None
        while True:
            data = await self._queue.get()
            try:
                await self._handle_one(data)
            except asyncio.CancelledError:
                raise
            except Exception:  # noqa: BLE001 - 单条失败不能中断后续消息
                logger.exception("dingtalk.stream.handle_failed")
            finally:
                self._queue.task_done()

    async def _handle_one(self, data: dict[str, Any]) -> None:
        client = self.container.feishu
        normalize = getattr(client, "normalize_event", None)
        if normalize is None:
            logger.error("dingtalk.stream.client_missing_normalize")
            return
        inbound = normalize(data)
        if inbound is None:
            logger.warning(
                "dingtalk.stream.unrecognized",
                extra=log_extra(raw=str(data)[:300]),
            )
            return

        async with self.container.session_factory() as session:
            services = build_services(session, self.container)
            if inbound.message_id and await services.messages.seen_inbound(
                Channel.DINGTALK, inbound.message_id
            ):
                logger.info(
                    "dingtalk.stream.duplicate_skipped",
                    extra=log_extra(message_id=inbound.message_id),
                )
                return
            if inbound.kind == "file" and inbound.attachments:
                attachment = inbound.attachments[0]
                outcome = await services.feedback.handle_file_message(
                    inbound,
                    file_key=attachment.path,
                    filename=attachment.filename,
                    size=attachment.size,
                    download=lambda mid, key: client.download_resource(
                        mid, key, resource_type="file"
                    ),
                )
            else:
                outcome = await services.feedback.handle(inbound)
            logger.info(
                "dingtalk.stream.handled",
                extra=log_extra(
                    message_id=inbound.message_id,
                    action=getattr(outcome, "action", ""),
                    handled=getattr(outcome, "handled", False),
                ),
            )


__all__ = ["DingTalkStreamService"]
