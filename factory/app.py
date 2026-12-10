"""应用工厂：组装 FastAPI 实例、中间件、路由与健康检查。

界面有三层：飞书/钉钉对话（主管用）、邮件（主管与候选人用）、**配置台网页**
（``/admin``，IT 主管装系统用）。
"""

from __future__ import annotations

import asyncio
import time
from typing import Any

from fastapi import FastAPI, Response
from sqlalchemy import text

from config.settings import Settings, get_settings
from core.deps import Container, build_container, get_container, set_container
from core.logging import configure_logging, get_logger
from core.timeparse import now_local
from factory.lifespan import lifespan, scheduler_running
from factory.middleware import configure_middlewares
from factory.routers import include_routers
from schema.common import HealthResponse

logger = get_logger(__name__)

DESCRIPTION = """
AI-HR 招聘协调系统（飞书 / 钉钉 / 纯邮件）

每日定时闭环：收简历 → AI 解析筛选 → IM 打包发主管 → 主管在 IM 或原邮件上回复名单与时间
→ 自动给候选人发面试通知邮件 → 监控 HR 邮箱处理改期/放弃回复。

IM 平台由 ``IM_CHANNEL=feishu|dingtalk|email`` 选择；``email`` 是纯邮件模式。
``/api/v1/*`` 是内部运维接口（需要 ``X-API-Token``）；
``/admin`` 是配置台，装系统时填公司、部门、模型、邮箱用，需要 ``ADMIN_PASSWORD``。
"""


def create_app(settings: Settings | None = None, container: Container | None = None) -> FastAPI:
    settings = settings or get_settings()
    configure_logging()
    app_container = set_container(container or build_container(settings))

    app = FastAPI(
        title="AI-HR 招聘协调系统",
        version="1.0.0",
        description=DESCRIPTION,
        lifespan=lifespan,
        docs_url="/docs",
        redoc_url=None,
    )
    app.state.container = app_container

    configure_middlewares(app)
    include_routers(app)
    # 配置台：页面在 /admin，数据接口在 /admin/api（与页面同源）
    from web.routes import router as admin_web_router

    app.include_router(admin_web_router)

    @app.get("/livez", tags=["ops"], summary="存活探针（不探库）")
    async def livez() -> dict[str, str]:
        """只回答「进程活着没」：不连库、不读外部配置。

        与 ``/health`` 分工：容器编排（compose ``healthcheck``、k8s liveness）
        用 ``/livez``——库抖一下不应该让编排重启进程，重启救不了数据库；
        流量摘除/告警才用 ``/health``（探库，503 摘流量）。
        """
        return {"status": "alive"}

    @app.get("/health", response_model=HealthResponse, tags=["ops"], summary="健康检查")
    async def health(response: Response) -> HealthResponse:
        """健康检查：**真的连一次库**，连不上回 503。

        2026-11-14 修：原实现只看 ``current.config_error``，数据库整个连不上时
        仍然回 ``200 {"status":"ok"}``。而 ``docker-compose.yml``、``Dockerfile``
        和云平台的存活探针都打这个接口——故障期间探针一路绿，业务接口全 500，
        定位时间全花在"服务明明是健康的"这个假象上。现在：
        - 探库成功 → 200 ``status=ok``；
        - 探库失败 → 503 ``status=unavailable``，``components.database_error`` 带原因；
        - 配置加载失败（不是库的问题）→ 200 ``status=degraded``，与"服务活着"区分开。
        """
        current = get_container()
        local_now = now_local(current.settings.timezone)
        db_ok, db_error, db_latency = await _probe_database(current)

        configured = not current.config_error
        # 库挂了 = 不可用（503，让探针摘流量）；配置有问题但库活着 = 降级（200，仍可排查）
        status = "ok" if (db_ok and configured) else ("degraded" if db_ok else "unavailable")
        if not db_ok:
            response.status_code = 503

        return HealthResponse(
            status=status,
            app=current.settings.app_name,
            environment=current.settings.environment,
            time=local_now.isoformat(timespec="seconds"),
            scheduler_running=scheduler_running(app),
            components={
                "database": current.settings.database_url.split("://")[0],
                "database_ok": db_ok,
                "database_latency_ms": db_latency,
                "database_error": db_error,
                "feishu_mode": current.settings.feishu_mode,
                "im_channel": current.settings.im_channel,
                "dingtalk_mode": current.settings.dingtalk_mode,
                "mail_mode": current.settings.mail_mode,
                "llm_enabled": current.settings.llm_enabled,
                # 对外动作的生效边界（语义分是否参与、面试通知是否需要确认）。
                # 放在健康检查里是因为「配置漂移」不会报错，只会悄悄改变行为。
                "outbound_guard": current.settings.outbound_guard,
                "company": current.company_config.company.name,
                "positions": len(current.company_config.positions),
                # 「有没有鉴权」必须在健康检查里看得见：disabled 就是生产风险
                "auth": "enabled" if (current.settings.api_token or "").strip() else "disabled",
                # 配置台有没有口令：没有就是「装不了系统」，交接时一眼能看出来
                "admin_web": "enabled"
                if (current.settings.admin_password or current.settings.api_token or "").strip()
                else "disabled",
                "inbound_poll_seconds": current.settings.inbound_poll_seconds,
                # 库有没有升到最新版，交接时光看版本号就能判断，不用登库查
                "schema_revision": getattr(app.state, "schema_revision", "") or "unknown",
                "config_error": current.config_error,
            },
        )

    return app


async def _probe_database(container: Any, *, timeout: float = 3.0) -> tuple[bool, str, float]:
    """执行 ``SELECT 1`` 探测数据库；返回 (是否可用, 错误摘要, 耗时毫秒)。

    连库放在 ``wait_for`` 里：网络不通时 asyncpg 的建连可能挂满 TCP 超时，
    探针被拖到几十秒会被上层判成"探针本身坏了"。
    """

    started = time.perf_counter()

    async def _ping() -> None:
        async with container.engine.connect() as conn:
            await conn.execute(text("SELECT 1"))

    try:
        await asyncio.wait_for(_ping(), timeout=timeout)
    except asyncio.TimeoutError:
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        return False, f"探库超时（>{timeout}s）", elapsed
    except Exception as exc:  # noqa: BLE001 - 探针不抛异常，只回报状态
        elapsed = round((time.perf_counter() - started) * 1000, 2)
        return False, f"{type(exc).__name__}: {exc}"[:200], elapsed
    return True, "", round((time.perf_counter() - started) * 1000, 2)


__all__ = ["create_app"]
