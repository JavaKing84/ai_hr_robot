"""配置体检：把「这套系统装好了没有」变成一张能看懂的清单。

页面（``/admin``）和命令行（``scripts/doctor.py``）共用这里，避免出现「网页说
正常、命令行说缺东西」的分歧。

每项检查只回答三件事：**通不通、不通会怎样、去哪填**。不写「error code 1045」这种
只有开发者能读懂的话——用这套系统的人是公司 IT 主管，不是后端。
"""

from __future__ import annotations

import asyncio
from dataclasses import dataclass
from pathlib import Path

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncEngine, create_async_engine

from config.settings import BASE_DIR, Settings
from core.logging import get_logger
from service import config_admin

logger = get_logger(__name__)

#: 级别：ok 通 / warn 能用但有风险 / fail 不通 / info 说明
LEVELS = ("ok", "warn", "fail", "info")


@dataclass
class Check:
    key: str
    title: str
    level: str
    detail: str
    hint: str = ""

    @property
    def icon(self) -> str:
        return {"ok": "✅", "warn": "⚠️", "fail": "❌", "info": "ℹ️"}.get(self.level, "•")


async def _probe_db(settings: Settings, engine: AsyncEngine | None = None) -> tuple[bool, str, str, int]:
    """连一次库，返回 (是否可用, 错误, alembic 版本, 业务表数)。"""
    own = engine is None
    eng = engine or create_async_engine(settings.database_url, pool_size=1, max_overflow=0)

    def _dsn_hint(url: str) -> str:
        return url.split("://")[0]

    try:
        async def _run() -> tuple[str, int]:
            async with eng.connect() as conn:
                await conn.execute(text("SELECT 1"))
                try:
                    rev = await conn.scalar(text("SELECT version_num FROM alembic_version"))
                except Exception:  # noqa: BLE001 - 表不存在就是没迁移
                    rev = ""
                n = await conn.scalar(
                    text("SELECT count(*) FROM pg_tables WHERE schemaname='public'")
                )
                return str(rev or ""), int(n or 0)

        rev, tables = await asyncio.wait_for(_run(), timeout=4.0)
        return True, "", rev, tables
    except asyncio.TimeoutError:
        return False, f"连接超时（{_dsn_hint(settings.database_url)}）", "", 0
    except Exception as exc:  # noqa: BLE001 - 体检不抛异常
        return False, f"{type(exc).__name__}: {exc}"[:160], "", 0
    finally:
        if own:
            await eng.dispose()


def _alembic_head() -> str:
    """从迁移脚本里读当前 head（不启动 alembic 命令，避免几十秒的 import 开销）。"""
    try:
        from alembic.config import Config
        from alembic.script import ScriptDirectory

        cfg = Config(str(BASE_DIR / "alembic.ini"))
        cfg.set_main_option("script_location", str(BASE_DIR / "migrations"))
        heads = ScriptDirectory.from_config(cfg).get_heads()
        return ",".join(heads)
    except Exception as exc:  # noqa: BLE001
        logger.warning("doctor.alembic_head_failed", extra={"error": str(exc)})
        return ""


def _check_env_file() -> Check:
    path = config_admin.ENV_PATH
    if not path.exists():
        return Check("env", ".env 配置文件", "fail", f"找不到 {path}", "从 .env.example 复制一份再改")
    lines = len(config_admin.read_env_lines(path))
    return Check("env", ".env 配置文件", "ok", f"{path.name}，{lines} 行")


def _check_legacy_keys() -> Check:
    bad = config_admin.detect_legacy_keys()
    if bad:
        return Check(
            "legacy",
            "错键名",
            "warn",
            "、".join(bad),
            "这几行的键名写错了，程序读不到；改成右边那个正确键名或直接删掉",
        )
    return Check("legacy", "键名", "ok", "没有历史错键")


def _check_auth(settings: Settings) -> list[Check]:
    out: list[Check] = []
    if (settings.admin_password or "").strip():
        out.append(Check("admin_pw", "配置台登录口令", "ok", "已设置"))
    elif (settings.api_token or "").strip():
        out.append(
            Check(
                "admin_pw",
                "配置台登录口令",
                "warn",
                "没设 ADMIN_PASSWORD，暂时用 API_TOKEN 登录",
                "建议单独设一个 ADMIN_PASSWORD；换了它能让所有已登录的浏览器立刻失效",
            )
        )
    else:
        out.append(
            Check(
                "admin_pw",
                "配置台登录口令",
                "fail",
                "ADMIN_PASSWORD 和 API_TOKEN 都没配，配置台无法打开",
                "在 .env 里加一行 ADMIN_PASSWORD=一串随机字符",
            )
        )

    if (settings.api_token or "").strip():
        out.append(Check("api_token", "内部接口令牌", "ok", "已设置，/api/v1/* 需要令牌"))
    else:
        out.append(
            Check(
                "api_token",
                "内部接口令牌",
                "warn",
                "未设置，任何能连上端口的人都能调用运维接口",
                "在 .env 里补上「内部接口令牌」这一项（键名 API_TOKEN），值用一串随机字符",
            )
        )
    return out


def _check_im(settings: Settings) -> list[Check]:
    out: list[Check] = []
    mode = settings.im_channel
    if mode == "email":
        out.append(Check("im", "IM 渠道", "info", "纯邮件模式（IM_CHANNEL=email）"))
        out.append(Check("im_cred", "办公软件凭证", "ok", "纯邮件模式不需要 IM 凭证"))
    elif mode == "dingtalk":
        sid = (settings.dingtalk_client_id_value or "").strip()
        sec = (settings.dingtalk_app_secret or "").strip()
        out.append(Check("im", "IM 渠道", "info", "钉钉（IM_CHANNEL=dingtalk）"))
        if sid and sec:
            out.append(Check("im_cred", "钉钉凭证", "ok", f"Client ID：{sid[:6]}…，Secret 已填"))
        else:
            out.append(
                Check(
                    "im_cred",
                    "钉钉凭证",
                    "fail",
                    "Client ID 或 Secret 为空",
                    "钉钉开放平台 → 应用 → 凭证与基础信息",
                )
            )
    else:
        app_id = (settings.feishu_app_id or "").strip()
        secret = (settings.feishu_app_secret or "").strip()
        out.append(Check("im", "IM 渠道", "info", f"飞书（IM_CHANNEL={mode}）"))
        if app_id and secret:
            out.append(Check("im_cred", "飞书应用凭证", "ok", f"App ID：{app_id}，Secret 已填"))
        else:
            out.append(
                Check(
                    "im_cred",
                    "飞书应用凭证",
                    "fail",
                    "FEISHU_APP_ID 或 FEISHU_APP_SECRET 为空",
                    "开放平台 → 凭证与基础信息",
                )
            )
        if (settings.feishu_chat_id or "").strip():
            out.append(Check("im_chat", "机器人群", "ok", f"chat_id：{settings.feishu_chat_id[:12]}…"))
        elif (settings.feishu_webhook_url or "").strip():
            out.append(Check("im_chat", "机器人群", "ok", "使用 webhook 地址"))
        else:
            out.append(
                Check(
                    "im_chat",
                    "机器人群",
                    "fail",
                    "既没有 FEISHU_CHAT_ID 也没有 FEISHU_WEBHOOK_URL",
                    "把机器人拉进群，复制群的 chat_id 填进 .env",
                )
            )

    # 入站是否有人接：Resend 走 webhook，不需要 IMAP 轮询。
    poll = settings.inbound_poll_seconds
    if settings.mail_inbound_provider == "resend":
        out.append(
            Check(
                "inbound",
                "消息接收",
                "ok",
                "Resend webhook 收信（不需要 IMAP 轮询，INBOUND_POLL_SECONDS 可设 0）",
            )
        )
    elif poll > 0:
        out.append(Check("inbound", "消息接收", "ok", f"邮件轮询开启（每 {poll} 秒）"))
    else:
        out.append(
            Check(
                "inbound",
                "消息接收",
                "fail" if mode == "email" else "warn",
                "邮件轮询关闭（INBOUND_POLL_SECONDS=0）",
                "纯邮件 + IMAP 模式必须开启邮件轮询，否则收不到主管/候选人回信；"
                "如果用的是 Resend 收信，请把 MAIL_INBOUND_PROVIDER 改成 resend",
            )
        )
    return out


def _check_people(settings: Settings) -> list[Check]:
    out: list[Check] = []
    hr_im = (settings.hr_im_user_id or "").strip()
    hr_mail = (settings.hr_mailbox or "").strip()
    if not settings.im_enabled:
        out.append(Check("hr_im", "HR 的 IM 账号", "info", "纯邮件模式不需要"))
    elif hr_im:
        out.append(Check("hr_im", "HR 的 IM 账号", "ok", hr_im))
    else:
        out.append(
            Check(
                "hr_im",
                "HR 的 IM 账号",
                "warn",
                "没填，HR 无法在群里审批绑定/面试",
                "FEISHU_OPEN_ID 或 DINGTALK_USER_ID 填 HR 本人（不是群 chat_id）",
            )
        )
    if hr_mail:
        out.append(Check("hr_mail", "HR 邮箱", "ok", hr_mail))
    else:
        out.append(
            Check(
                "hr_mail",
                "HR 邮箱",
                "fail" if not settings.im_enabled else "warn",
                "没填，邮件渠道无法审批，也收不到简历",
                "HR_MAILBOX 填一个真实可收信的邮箱",
            )
        )
    return out


def _check_mail(settings: Settings) -> list[Check]:
    out: list[Check] = []
    out.append(Check("mail_mode", "邮件模式", "info", settings.mail_mode))
    if settings.mail_live:
        if settings.mail_inbound_provider == "resend":
            if (settings.resend_webhook_secret or "").strip():
                out.append(Check("imap", "收信配置", "ok", "Resend webhook 已配置签名密钥"))
            else:
                out.append(
                    Check(
                        "imap",
                        "收信配置",
                        "fail",
                        "MAIL_INBOUND_PROVIDER=resend 但缺少 RESEND_WEBHOOK_SECRET",
                        "Resend 控制台 → Webhook → Signing Secret",
                    )
                )
        elif not (settings.imap_inbox or "").strip():
            out.append(
                Check("imap", "收信配置", "warn", "IMAP_INBOX 为空，收不到主管回复和简历", "填 HR 邮箱地址")
            )
        else:
            out.append(Check("imap", "收信配置", "ok", settings.imap_inbox))

        if settings.mail_provider == "resend":
            missing = []
            if not (settings.resend_api_key or "").strip():
                missing.append("RESEND_API_KEY")
            if "@" not in settings.resend_from_address:
                missing.append("RESEND_FROM/HR_MAILBOX")
            if missing:
                out.append(
                    Check(
                        "smtp",
                        "发信配置",
                        "fail",
                        f"Resend 缺：{'、'.join(missing)}",
                        "Resend 控制台 → API Keys；发件地址必须在已验证域名下",
                    )
                )
            else:
                out.append(Check("smtp", "发信配置", "ok", f"Resend：{settings.resend_from_address}"))
        else:
            missing = []
            if not (settings.smtp_host or "").strip():
                missing.append("SMTP_HOST")
            if not (settings.smtp_user or "").strip():
                missing.append("SMTP_USER")
            if not (settings.smtp_password or "").strip():
                missing.append("SMTP_PASSWORD")
            if missing:
                out.append(
                    Check(
                        "smtp",
                        "发信配置",
                        "fail",
                        f"缺：{'、'.join(missing)}",
                        "MAIL_MODE=live 就必须有完整的 SMTP 配置",
                    )
                )
            else:
                out.append(Check("smtp", "发信配置", "ok", f"{settings.smtp_host}:{settings.smtp_port}"))
    else:
        out.append(Check("smtp", "发信配置", "info", "mock 模式：只写库，不真发"))

    # 纯邮件模式下，邮件就是唯一的指令入口：白名单与 HR 确认是两道主要防线。
    if not settings.im_enabled:
        if not settings.mail_allowed_domain_list:
            out.append(
                Check(
                    "mail_domains",
                    "邮件指令来源",
                    "warn",
                    "MAIL_ALLOWED_DOMAINS 未设置：任何能给 HR 邮箱发信的人都能尝试发指令",
                    "纯邮件模式建议限制为公司域名，例如 MAIL_ALLOWED_DOMAINS=example.com",
                )
            )
        else:
            out.append(
                Check(
                    "mail_domains",
                    "邮件指令来源",
                    "ok",
                    "允许的域名：" + "、".join(settings.mail_allowed_domain_list),
                )
            )
        if not settings.supervisor_binding_require_hr_confirm:
            out.append(
                Check(
                    "bind_confirm",
                    "主管绑定确认",
                    "warn",
                    "已关闭 HR 确认：白名单内的任意发件人都能认领一个还没人绑的部门",
                    "纯邮件模式建议保持 SUPERVISOR_BINDING_REQUIRE_HR_CONFIRM=true",
                )
            )
    return out


def _check_llm(settings: Settings) -> list[Check]:
    out: list[Check] = []
    chain = settings.llm_provider_chain
    if not settings.llm_enabled:
        out.append(
            Check("llm", "大模型", "warn", f"未启用（LLM_MODE={settings.llm_mode}）", "筛选会退回纯规则，精度下降")
        )
        return out
    if chain:
        names = "、".join(p.get("name", "?") for p in chain[:4])
        more = f" 等 {len(chain)} 个" if len(chain) > 4 else ""
        out.append(Check("llm", "大模型", "ok", f"{names}{more}（按顺序降级）"))
    elif (settings.openai_api_key or "").strip():
        out.append(Check("llm", "大模型", "ok", f"单供应商：{settings.llm_model}"))
    else:
        out.append(
            Check(
                "llm",
                "大模型",
                "warn",
                "LLM_MODE 看着是开的，但一个 key 都没有",
                "在配置台「模型」页填一个供应商，或把 LLM_MODE 改成 off",
            )
        )
    return out


def _check_rules(settings: Settings) -> list[Check]:
    """业务配置里的“测试后门”：上线前必须清空白名单。"""
    try:
        config = settings.load_company_config()
    except Exception as exc:  # noqa: BLE001 - 配置坏掉时别让体检页打不开
        return [Check("rules", "岗位规则", "fail", f"配置读取失败：{exc}", "检查 positions.yaml")]
    names = [
        name
        for department in config.departments
        for position in department.positions
        for name in (position.screening.always_pass_names or [])
        if str(name).strip()
    ]
    if names:
        return [
            Check(
                "rules",
                "筛选白名单",
                "fail",
                f"仍有免筛名单：{'、'.join(names[:5])}",
                "上线前在岗位配置里清空 always_pass_names",
            )
        ]
    return [Check("rules", "筛选白名单", "ok", "没有免筛名单")]


async def run_checks(
    settings: Settings,
    *,
    engine: AsyncEngine | None = None,
    with_db: bool = True,
) -> list[Check]:
    """跑完整套体检。``with_db=False`` 时跳过数据库（纯离线场景）。"""
    checks: list[Check] = [_check_env_file(), _check_legacy_keys()]
    checks.extend(_check_auth(settings))
    checks.extend(_check_im(settings))
    checks.extend(_check_people(settings))
    checks.extend(_check_mail(settings))
    checks.extend(_check_llm(settings))
    checks.extend(_check_rules(settings))

    if not with_db:
        return checks

    ok, err, rev, tables = await _probe_db(settings, engine)
    if not ok:
        checks.append(
            Check("db", "数据库", "fail", err, "检查 DATABASE_URL、库是否启动、密码是否正确")
        )
        return checks
    checks.append(Check("db", "数据库", "ok", f"{settings.database_url.split('://')[0]}，{tables} 张表"))

    head = _alembic_head()
    if not rev:
        checks.append(
            Check(
                "schema",
                "数据库版本",
                "fail",
                "没有 alembic_version（这张库从没迁移过）",
                "在项目根目录执行：alembic upgrade head",
            )
        )
    elif head and rev != head:
        checks.append(
            Check(
                "schema",
                "数据库版本",
                "fail",
                f"库是 {rev}，代码是 {head}",
                "执行 alembic upgrade head（少列会导致绑定等功能直接报错）",
            )
        )
    else:
        checks.append(Check("schema", "数据库版本", "ok", rev))
    return checks


def summary(checks: list[Check]) -> dict[str, int]:
    counts = {"ok": 0, "warn": 0, "fail": 0, "info": 0}
    for c in checks:
        counts[c.level] = counts.get(c.level, 0) + 1
    return counts


__all__ = ["Check", "LEVELS", "run_checks", "summary"]
