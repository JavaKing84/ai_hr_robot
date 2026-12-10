"""依赖装配（应用容器 + 请求级服务包）。

- ``Container``：进程级单例，持有设置、引擎、外部客户端、业务配置；
- ``build_services``：请求/任务级，绑定一个 AsyncSession，构造各用例服务；
- ``get_db`` / ``get_services``：FastAPI 依赖注入入口。

服务之间只通过构造参数协作，没有全局可变状态，测试可以注入一个测试库构造一套。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, AsyncIterator

from sqlalchemy.ext.asyncio import AsyncEngine, AsyncSession, async_sessionmaker

from client.dingtalk import DingTalkClient
from client.feishu import FeishuClient
from client.llm import LLMClient
from client.mailbox import MailboxClient
from client.noop_im import NoopChatClient
from client.resume_parser import ResumeParser
from config.settings import Settings, get_settings
from core.db import build_engine, build_session_factory
from core.exceptions import ConfigurationError
from core.logging import get_logger, log_extra
from core.timeparse import now_utc_naive
from repository.candidate import CandidateRepository
from repository.event import EventRepository
from repository.message import MessageRepository
from repository.position import PositionRepository
from schema.config import CompanyConfig
from service.email_threading import EmailThreadService
from service.extraction import ExtractionService
from service.feedback import FeedbackService
from service.inbound_email import InboundEmailService
from service.ingestion import IngestionService
from service.notification import NotificationService
from service.orchestrator import Orchestrator
from service.privacy import PrivacyService
from service.screening import ScreeningService

logger = get_logger(__name__)


@dataclass
class Container:
    settings: Settings
    engine: AsyncEngine
    session_factory: async_sessionmaker[AsyncSession]
    #: IM 客户端。**属性名故意还叫 feishu**：业务层（navigation/notification/
    #: ingestion，共 1875+ 行）全部按 ``self.feishu.push_text(...)`` 调用，
    #: 改名就得动那些文件，而钉钉实现的是同名方法。这里只换背后的人。
    feishu: FeishuClient | DingTalkClient | NoopChatClient
    llm: LLMClient
    mailbox: MailboxClient
    parser: ResumeParser
    extraction: ExtractionService
    company_config: CompanyConfig
    started_at: datetime = field(default_factory=now_utc_naive)
    scheduler: Any = None
    config_error: str = ""

    async def aclose(self) -> None:
        await self.llm.close()
        await self.engine.dispose()


def _build_chat_client(settings: Settings) -> FeishuClient | DingTalkClient | NoopChatClient:
    """按 ``IM_CHANNEL`` 选 IM 平台。

    这是整个钉钉适配里最关键的一行：业务层从来不知道背后是谁，只认方法名。
    要切回飞书就改一个环境变量，不用回滚代码。
    ``email`` 是纯邮件模式：返回空客户端，通知层不会再调用它。
    """
    if settings.im_channel == "email":
        logger.info("container.im_channel", extra=log_extra(channel="email"))
        return NoopChatClient(settings)
    if settings.im_is_dingtalk:
        logger.info("container.im_channel", extra=log_extra(channel="dingtalk"))
        return DingTalkClient(settings)
    return FeishuClient(settings)


def build_container(settings: Settings | None = None) -> Container:
    settings = settings or get_settings()
    settings.ensure_dirs()

    company_config = CompanyConfig()
    config_error = ""
    try:
        company_config = settings.load_company_config()
    except Exception as exc:  # noqa: BLE001 - 配置写坏时不要拖垮整个进程
        config_error = f"{type(exc).__name__}: {exc}"
        logger.error("config.load_failed", extra=log_extra(error=config_error))

    engine = build_engine(settings.database_url, echo=settings.db_echo)
    llm = LLMClient(settings)
    parser = ResumeParser(settings)

    return Container(
        settings=settings,
        engine=engine,
        session_factory=build_session_factory(engine),
        feishu=_build_chat_client(settings),
        llm=llm,
        mailbox=MailboxClient(settings),
        parser=parser,
        extraction=ExtractionService(settings, llm=llm, parser=parser),
        company_config=company_config,
        config_error=config_error,
    )


_container: Container | None = None


def set_container(container: Container) -> Container:
    global _container
    _container = container
    return container


def get_container() -> Container:
    if _container is None:
        raise ConfigurationError("应用容器尚未初始化")
    return _container


async def reload_container() -> Container:
    """重读 ``.env`` 并换上一个新容器（配置台「保存并生效」用）。

    为什么必须整个换：``Settings`` 是 pydantic 模型、``Container`` 里的
    ``LLMClient`` / ``MailboxClient`` / IM 客户端都在构造时把配置抄了一份。
    只改环境变量不重建，就会出现「页面上显示改了、实际还在用旧值」——这正是
    最容易被当成 bug 的假象。

    新配置 = 「磁盘 ``.env`` 里的键重新读」+「当前进程的其余字段沿用」。
    不整份重读的原因：数据库、路径这些不在配置台白名单里，测试和部署时它们
    可能来自命令行/夹具覆盖而不是 ``.env``——整份重读会让「保存一次模型配置」
    顺手把数据库连接换成文件里的值，那是灾难。

    旧容器**延迟关闭**：当前请求可能还有 session 挂在上面，立刻 dispose 会让
    正在飞的业务请求报「连接已关闭」。
    """
    import asyncio

    from config.settings import reset_settings_cache

    old = _container
    fresh: Settings | None = None
    if old is not None:
        # 延迟导入：service 层反过来依赖 core 的地方不少，模块顶层引会绕成环
        from service.config_service import disk_settings

        fresh = disk_settings(old.settings)
    reset_settings_cache()
    new = set_container(build_container(fresh))
    if old is not None and old is not new:
        async def _close_later() -> None:
            await asyncio.sleep(5)
            try:
                await old.aclose()
            except Exception as exc:  # noqa: BLE001 - 关旧容器失败不影响新容器
                logger.warning("container.close_old_failed", extra=log_extra(error=str(exc)))

        try:
            asyncio.get_running_loop().create_task(_close_later())
        except RuntimeError:
            # 没有事件循环（同步脚本里调用）：直接关
            await old.aclose()
    return new


@dataclass
class Services:
    """一个数据库会话内的一组用例服务。"""

    session: AsyncSession
    container: Container
    extraction: ExtractionService
    screening: ScreeningService
    ingestion: IngestionService
    notification: NotificationService
    threads: EmailThreadService
    feedback: FeedbackService
    inbound: InboundEmailService
    orchestrator: Orchestrator
    privacy: PrivacyService
    #: 接口层直接查留痕用的只读仓库（避免为了一个查询再包一层 service）
    messages: MessageRepository
    events: EventRepository
    candidates: CandidateRepository
    positions: PositionRepository


def build_services(session: AsyncSession, container: Container | None = None) -> Services:
    container = container or get_container()
    settings = container.settings
    company = container.company_config
    llm = container.llm

    extraction = ExtractionService(settings, llm=llm, parser=container.parser)
    screening = ScreeningService(
        session, llm=llm, company_name=company.company.name, settings=settings
    )
    notification = NotificationService(
        session,
        settings=settings,
        feishu=container.feishu,
        mailbox=container.mailbox,
        company=company.company,
        mailbox_config=company.mailbox,
    )
    ingestion = IngestionService(
        session,
        settings=settings,
        parser=container.parser,
        extraction=extraction,
        llm=llm,
        company_name=company.company.name,
        feishu=container.feishu,
        hr_alert_open_id=_first_supervisor_open_id(company),
    )
    threads = EmailThreadService(session, settings)
    feedback = FeedbackService(
        session,
        settings=settings,
        extraction=extraction,
        notification=notification,
        company=company.company,
        mailbox_config=company.mailbox,
        llm=llm,
        ingestion=ingestion,
    )
    inbound = InboundEmailService(
        session,
        settings=settings,
        mailbox=container.mailbox,
        threads=threads,
        feedback=feedback,
        ingestion=ingestion,
        notification=notification,
        extraction=extraction,
        mailbox_config=company.mailbox,
    )
    orchestrator = Orchestrator(
        session,
        settings=settings,
        company_config=company,
        ingestion=ingestion,
        notification=notification,
        inbound=inbound,
        container=container,
    )
    privacy = PrivacyService(session, settings)
    return Services(
        session=session,
        container=container,
        extraction=extraction,
        screening=screening,
        ingestion=ingestion,
        notification=notification,
        threads=threads,
        feedback=feedback,
        inbound=inbound,
        orchestrator=orchestrator,
        privacy=privacy,
        messages=MessageRepository(session),
        events=EventRepository(session),
        candidates=CandidateRepository(session),
        positions=PositionRepository(session),
    )


# ------------------------------------------------------------------ 配置派生


def _first_supervisor_open_id(company: CompanyConfig) -> str:
    """取第一个有效主管飞书 open_id 作为「未归位简历」告警接收人。

    复用 ``config/positions.yaml`` 既有的主管映射，不新增任何配置项（§4-A 总纲 P1）。
    没有配置主管 open_id 时返回空串，由 IngestionService 降级为日志告警。
    """
    for department in company.departments:
        open_id = (department.supervisor.feishu_open_id or "").strip()
        if open_id:
            return open_id
    return ""


# ------------------------------------------------------------------ FastAPI 依赖


async def get_db() -> AsyncIterator[AsyncSession]:
    container = get_container()
    async with container.session_factory() as session:
        try:
            yield session
        except Exception:
            await session.rollback()
            raise


async def get_services() -> AsyncIterator[Services]:
    container = get_container()
    async with container.session_factory() as session:
        try:
            yield build_services(session, container)
        except Exception:
            await session.rollback()
            raise


def get_settings_dep() -> Settings:
    return get_container().settings


__all__ = [
    "Container",
    "Services",
    "build_container",
    "build_services",
    "get_container",
    "get_db",
    "get_services",
    "get_settings_dep",
    "reload_container",
    "set_container",
]
