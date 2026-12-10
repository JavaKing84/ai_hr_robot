"""配置台的 JSON 接口（给脚本和 curl 用）。

挂在 ``/admin/api/*`` 上，和页面同源，浏览器会自动带上登录 cookie；命令行也能
用，带 ``X-API-Token`` 即可。两种身份任认一种，不引入第二套凭据。

**这一层不做业务判断，也不自己写盘**：读写配置一律经 ``service/config_service``
（白名单 → 冲突检测 → 备份 → 原子写 → 审计 → 热重载）。页面和接口共用同一条
写路径，才不会出现「页面能存、脚本存了没记录」这种两套真相。

刻意没有「测试连接」接口：探测是保存后自动做一次（见 ``service/llm_probe``），
单独一个"先试试再存"的入口只会让人以为没存也能验证。
"""

from __future__ import annotations

import secrets

from fastapi import APIRouter, Depends, Header, HTTPException, Request, status

from config.settings import Settings
from core.deps import Services, get_container, get_services, get_settings_dep, reload_container
from core.logging import get_logger
from service import config_admin, config_service, config_state
from service.config_admin import ConfigError, ProviderItem
from web import auth

logger = get_logger(__name__)

router = APIRouter(prefix="/admin/api", tags=["admin"])

#: 脚本调接口时不会填「改动原因」，但审计里必须有一句能读的话。
API_REASON = "通过 JSON 接口写入模型供应商"

#: 键名里没有敏感词、值里却含密钥的那些。漏一个就是全量泄露。
SECRET_EXACT = frozenset(
    {
        "LLM_PROVIDERS",  # 每个供应商都带 api_key
        "DATABASE_URL",  # PG 连接串里带密码
        "REDIS_URL",
        "BROKER_URL",
    }
)


async def require_admin(
    request: Request,
    x_api_token: str | None = Header(default=None, alias="X-API-Token"),
    settings: Settings = Depends(get_settings_dep),
) -> None:
    """配置台鉴权：签名 cookie 或 ``X-API-Token`` 头，二者之一。"""
    if not auth.is_configured(settings):
        raise HTTPException(
            status_code=status.HTTP_503_SERVICE_UNAVAILABLE,
            detail="配置台尚未启用：请先在 .env 里设置 ADMIN_PASSWORD",
        )
    if auth.verify_cookie(settings, request.cookies.get(auth.COOKIE_NAME)):
        return
    expected = (settings.api_token or "").strip()
    if expected and x_api_token and secrets.compare_digest(x_api_token.strip(), expected):
        return
    raise HTTPException(status_code=status.HTTP_401_UNAUTHORIZED, detail="请先登录配置台")


def _provider_items(settings: Settings) -> list[dict[str, str]]:
    return config_admin.list_providers(settings.llm_provider_chain)


@router.get("/providers", summary="读取模型供应商（Key 已掩码）", dependencies=[Depends(require_admin)])
async def list_providers(settings: Settings = Depends(get_settings_dep)) -> dict[str, object]:
    return {
        "llm_mode": settings.llm_mode,
        "llm_model": settings.llm_model,
        "enabled": settings.llm_enabled,
        "items": _provider_items(settings),
    }


@router.put("/providers", summary="写入模型供应商并热重载", dependencies=[Depends(require_admin)])
async def save_providers(
    payload: dict,
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> dict[str, object]:
    """整表覆盖式保存，和页面点「确认保存」是同一条路径。

    ``api_key`` 传掩码（含 ``***``）表示「没改」，会按 ``model + api_base``
    找回原值——页面上不可能把真 key 显示出来再让人原样贴回去。
    回填要对着**含停用项**的原始列表做：拿生效链回填，停用供应商的 key 就没了。
    """
    raw_items = payload.get("items")
    if not isinstance(raw_items, list):
        raise HTTPException(status_code=400, detail="items 必须是数组")

    items: list[ProviderItem] = []
    for row in raw_items:
        if not isinstance(row, dict):
            continue
        items.append(
            ProviderItem(
                name=str(row.get("name") or ""),
                model=str(row.get("model") or ""),
                api_base=str(row.get("api_base") or ""),
                api_key=str(row.get("api_key") or ""),
                disable_thinking=bool(row.get("disable_thinking")),
                enabled=bool(row.get("enabled", True)),
                priority=int(row.get("priority") or 0),
            )
        )

    # 当前值以磁盘为准：别人刚手工改过 .env 时，内存里那份是旧的
    disk = config_service.disk_settings(settings)
    existing = [
        {"model": p.model, "api_base": p.api_base, "api_key": p.api_key}
        for p in config_admin.raw_providers(disk)[0]
    ]
    try:
        config_admin.backfill_keys(items, existing)
        cleaned = config_admin.validate_providers(items)
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    llm_mode = str(payload.get("llm_mode") or disk.llm_mode)
    if llm_mode not in ("auto", "live", "off", "local"):
        raise HTTPException(status_code=400, detail="llm_mode 只能是 auto/live/off/local")

    updates = {
        "LLM_PROVIDERS": config_admin.providers_to_env(cleaned) if cleaned else "",
        "LLM_MODE": llm_mode,
    }

    try:
        outcome = config_service.save(
            "models",
            updates,
            reason=str(payload.get("reason") or API_REASON),
            base_rev=config_service.section_rev(disk),
            settings=disk,
            actor="api",
        )
    except config_service.ConflictError as exc:
        raise HTTPException(
            status_code=409, detail="配置在你提交期间被改过，请重新读取后再写"
        ) from exc
    except (config_service.SectionError, ConfigError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await config_service.write_audit(
        services.session,
        section="models",
        keys=outcome.keys,
        reason=outcome.reason,
        actor="api",
        before_rev=outcome.before_rev,
        after_rev=outcome.after_rev,
        detail="；".join(outcome.changes),
    )

    new_container = await reload_container()
    await config_state.record_loaded(new_container)
    logger.info("admin.api_saved", extra={"keys": outcome.keys, "changes": len(outcome.changes)})
    return {
        "ok": True,
        "changed": bool(outcome.keys),
        "keys": outcome.keys,
        "changes": outcome.changes,
        "items": _provider_items(get_container().settings),
    }


@router.post("/reload", summary="重新读取配置并热重载", dependencies=[Depends(require_admin)])
async def reload_config() -> dict[str, object]:
    container = await reload_container()
    await config_state.record_loaded(container)
    return {
        "ok": True,
        "im_channel": container.settings.im_channel,
        "config_error": container.config_error,
    }


@router.get("/env", summary="读取 .env 键值（敏感值掩码）", dependencies=[Depends(require_admin)])
async def read_env(keys: str = "") -> dict[str, object]:
    """按需读若干键；不传 ``keys`` 只返回键名列表，绝不整份吐出。"""
    values = config_admin.read_env()
    if not keys:
        return {"keys": sorted(values)}
    wanted = [k.strip() for k in keys.split(",") if k.strip()]
    return {
        "values": {
            k: (config_admin.mask_secret(values[k]) if _looks_secret(k) else values.get(k, ""))
            for k in wanted
        }
    }


def _looks_secret(key: str) -> bool:
    """这个键的值能不能原文返回。

    光看键名里的 SECRET/TOKEN/KEY/PASSWORD 不够：``LLM_PROVIDERS`` 是一串
    JSON，里面每个供应商都带 ``api_key``；``DATABASE_URL`` 里带数据库密码。
    这两个名字里一个敏感词都没有，但漏出去就是全量密钥——所以显式列出来。
    """
    upper = key.upper()
    if upper in SECRET_EXACT:
        return True
    return any(token in upper for token in ("SECRET", "TOKEN", "KEY", "PASSWORD", "DSN"))


__all__ = ["require_admin", "router"]
