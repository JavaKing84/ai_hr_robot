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
from service import config_admin, config_service, config_state, config_validate, llm_probe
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


@router.post(
    "/providers/test",
    summary="测试单个模型供应商连通性（不落盘）",
    dependencies=[Depends(require_admin)],
)
async def test_provider(
    payload: dict,
    settings: Settings = Depends(get_settings_dep),
) -> dict[str, object]:
    """发一次最小请求验证 Key / 地址 / 模型名。

    密钥可以是掩码：按 ``model + api_base`` 从磁盘回填，避免把真 Key 回传浏览器。
    只用于「保存前试一下」，不改配置、不写审计。
    """
    disk = config_service.disk_settings(settings)
    item = ProviderItem(
        name=str(payload.get("name") or ""),
        model=str(payload.get("model") or ""),
        api_base=str(payload.get("api_base") or ""),
        api_key=str(payload.get("api_key") or ""),
    )
    existing = [
        {"model": p.model, "api_base": p.api_base, "api_key": p.api_key}
        for p in config_admin.raw_providers(disk)[0]
    ]
    try:
        config_admin.backfill_keys([item], existing)
        config_admin.validate_providers([item])
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not item.api_key or config_admin.is_masked(item.api_key):
        raise HTTPException(status_code=400, detail="这条供应商没有可用的 API Key，无法测试")

    result = await llm_probe.probe(
        {
            "name": item.name,
            "model": item.model,
            "api_base": item.api_base,
            "api_key": item.api_key,
        }
    )
    return {
        "ok": result.ok,
        "provider": result.provider,
        "latency_ms": result.latency_ms,
        "detail": result.detail,
    }


@router.get(
    "/config/{section}",
    summary="读取某个配置分区的当前值（密钥掩码）",
    dependencies=[Depends(require_admin)],
)
async def read_config_section(
    section: str,
    settings: Settings = Depends(get_settings_dep),
) -> dict[str, object]:
    try:
        known = config_service.known_section(section)
    except config_service.SectionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if known == "models":
        return await list_providers(settings)

    disk = config_service.disk_settings(settings)
    items: list[dict[str, object]] = []
    for item in config_validate.section(known):
        raw = str(getattr(disk, item.attr, "") or "")
        items.append(
            {
                "key": item.key,
                "label": item.label,
                "kind": item.kind,
                "secret": item.secret,
                "configured": bool(raw.strip()),
                "value": config_admin.mask_secret(raw) if item.secret else raw,
            }
        )
    return {
        "section": known,
        "rev": config_service.section_rev(disk),
        "items": items,
    }


@router.put(
    "/config/{section}",
    summary="预演或保存某个配置分区（confirm=false 只预演）",
    dependencies=[Depends(require_admin)],
)
async def write_config_section(
    section: str,
    payload: dict,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> dict[str, object]:
    """JSON 版的两步保存。

    ``{"values": {...}, "confirm": false}`` 返回预演差异与 base_rev；
    客户端确认后原样再发一次并带 ``confirm: true`` 即落盘。
    模型供应商请用 ``PUT /providers``（它的行结构与校验更复杂）。
    """
    try:
        known = config_service.known_section(section)
    except config_service.SectionError as exc:
        raise HTTPException(status_code=404, detail=str(exc)) from exc
    if known == "models":
        raise HTTPException(status_code=400, detail="模型供应商请使用 PUT /admin/api/providers")

    disk = config_service.disk_settings(settings)
    values = payload.get("values")
    if not isinstance(values, dict):
        values = {k: v for k, v in payload.items() if k not in ("confirm", "reason", "base_rev")}
    updates, errors, _missing_ack = config_validate.collect(known, values, disk)
    if errors:
        raise HTTPException(status_code=400, detail="；".join(errors[:3]))
    if not updates:
        return {"ok": True, "changed": False, "preview": [], "base_rev": config_service.section_rev(disk)}

    preview = config_service.preview(known, updates, disk)
    if not payload.get("confirm"):
        return {
            "ok": True,
            "changed": False,
            "preview": preview,
            "base_rev": config_service.section_rev(disk),
            "confirm_hint": "确认后带 confirm=true 再提交一次",
        }

    expected = str(payload.get("base_rev") or "")
    current = config_service.section_rev(disk)
    if expected and expected != current:
        raise HTTPException(status_code=409, detail="配置在你提交期间被改过，请重新读取后再写")
    reason = str(payload.get("reason") or API_REASON)
    try:
        config_validate.validate_reason(reason)
        outcome = config_service.save(
            known,
            updates,
            reason=reason,
            base_rev=current,
            settings=disk,
            actor="api",
        )
    except config_service.ConflictError as exc:
        raise HTTPException(status_code=409, detail="配置在你提交期间被改过，请重新读取后再写") from exc
    except (config_service.SectionError, ConfigError, config_validate.FieldError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc

    await config_service.write_audit(
        services.session,
        section=known,
        keys=outcome.keys,
        reason=outcome.reason,
        actor="api",
        before_rev=outcome.before_rev,
        after_rev=outcome.after_rev,
        detail="；".join(outcome.changes),
    )
    new_container = await reload_container()
    await config_state.record_loaded(new_container)
    return {
        "ok": True,
        "changed": bool(outcome.keys),
        "preview": preview,
        "keys": outcome.keys,
        "changes": outcome.changes,
        "base_rev": outcome.after_rev,
    }


@router.get(
    "/org",
    summary="部门、主管与平台 ID（密钥无关，不做掩码）",
    dependencies=[Depends(require_admin)],
)
async def read_org() -> dict[str, object]:
    from core.deps import get_container

    container = get_container()
    departments = []
    for department in container.company_config.departments:
        sup = department.supervisor
        departments.append(
            {
                "name": department.name,
                "supervisor": {
                    "name": sup.name,
                    "title": sup.title,
                    "email": sup.email,
                    "feishu_open_id": sup.feishu_open_id,
                    "dingtalk_user_id": sup.dingtalk_user_id,
                    "feishu_chat_id": sup.feishu_chat_id,
                    "dingtalk_chat_id": sup.dingtalk_chat_id,
                },
                "positions": [
                    {"code": p.code, "title": p.title, "headcount": p.headcount}
                    for p in department.positions
                ],
            }
        )
    return {"departments": departments}


@router.put(
    "/org/{department}",
    summary="新增/修改部门主管（confirm=false 只校验）",
    dependencies=[Depends(require_admin)],
)
async def write_org(
    department: str,
    payload: dict,
    services: Services = Depends(get_services),
    settings: Settings = Depends(get_settings_dep),
) -> dict[str, object]:
    from core.deps import get_container

    container = get_container()
    if not str(payload.get("name") or "").strip():
        raise HTTPException(status_code=400, detail="主管姓名不能为空")
    entry = config_admin.SupervisorDraft(
        name=str(payload.get("name") or ""),
        title=str(payload.get("title") or ""),
        email=str(payload.get("email") or ""),
        feishu_open_id=str(payload.get("feishu_open_id") or ""),
        dingtalk_user_id=str(payload.get("dingtalk_user_id") or ""),
        feishu_chat_id=str(payload.get("feishu_chat_id") or ""),
        dingtalk_chat_id=str(payload.get("dingtalk_chat_id") or ""),
    )
    try:
        config_admin.validate_supervisor(
            entry, department=department, channel=settings.im_channel
        )
    except ConfigError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    if not payload.get("confirm"):
        known = department in [d.name for d in container.company_config.departments]
        return {
            "ok": True,
            "preview": [f"{'修改' if known else '新增'}部门 {department} 的主管 {entry.name}"],
            "confirm_hint": "确认后带 confirm=true 再提交一次",
        }

    created = department not in [d.name for d in container.company_config.departments]
    try:
        config_admin.write_department_drafts(
            {department: entry},
            draft_dir=config_admin.default_draft_dir(settings.config_path),
            known_departments=None,
            channel=settings.im_channel,
        )
        await services.orchestrator.sync_config()
    except (ConfigError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await config_service.write_audit(
        services.session,
        section="org",
        action="create" if created else "save",
        keys=[department],
        reason=str(payload.get("reason") or API_REASON),
        actor="api",
        detail=f"API 写入部门 {department} 的主管 {entry.name}",
    )
    return {"ok": True, "created": created, "department": department}


@router.get(
    "/company",
    summary="公司/HR/邮箱/调度资料",
    dependencies=[Depends(require_admin)],
)
async def read_company() -> dict[str, object]:
    from core.deps import get_container

    container = get_container()
    return {
        "company": container.company_config.company.model_dump(),
        "mailbox": container.company_config.mailbox.model_dump(),
        "schedule": container.company_config.schedule.model_dump(),
    }


@router.put(
    "/company",
    summary="修改公司/HR/邮箱/调度资料（confirm=false 只返回待写内容）",
    dependencies=[Depends(require_admin)],
)
async def write_company(
    payload: dict,
    services: Services = Depends(get_services),
    settings: Settings = Depends(get_settings_dep),
) -> dict[str, object]:
    data = {key: payload[key] for key in ("company", "mailbox", "schedule") if key in payload}
    if not data:
        raise HTTPException(status_code=400, detail="至少提供 company/mailbox/schedule 之一")
    if not payload.get("confirm"):
        return {
            "ok": True,
            "preview": [f"将更新：{'、'.join(sorted(data))}"],
            "confirm_hint": "确认后带 confirm=true 再提交一次",
        }
    try:
        config_admin.write_company_overlay(dict(data), config_path=settings.config_path)
        await services.orchestrator.sync_config()
    except (ConfigError, ValueError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await config_service.write_audit(
        services.session,
        section="company",
        keys=sorted(data),
        reason=str(payload.get("reason") or API_REASON),
        actor="api",
        detail="API 更新公司资料",
    )
    return {"ok": True, "updated": sorted(data)}


@router.get(
    "/positions",
    summary="岗位与筛选规则",
    dependencies=[Depends(require_admin)],
)
async def read_positions() -> dict[str, object]:
    from core.deps import get_container

    container = get_container()
    return {
        "items": [
            {
                "code": p.code,
                "title": p.title,
                "department": department.name,
                "headcount": p.headcount,
                "keywords": p.keywords,
                "screening": p.screening.model_dump(mode="json"),
            }
            for department in container.company_config.departments
            for p in department.positions
        ]
    }


@router.put(
    "/positions/{code}",
    summary="新增/修改岗位与筛选规则（confirm=false 只校验）",
    dependencies=[Depends(require_admin)],
)
async def write_position(
    code: str,
    payload: dict,
    services: Services = Depends(get_services),
    settings: Settings = Depends(get_settings_dep),
) -> dict[str, object]:
    data = {**payload, "code": code}
    if not payload.get("confirm"):
        try:
            from schema.config import PositionConfig

            PositionConfig.model_validate(data)
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(status_code=400, detail=f"岗位配置校验失败：{exc}") from exc
        return {
            "ok": True,
            "preview": [f"将保存岗位 {code}"],
            "confirm_hint": "确认后带 confirm=true 再提交一次",
        }
    try:
        config_admin.write_position_draft(data, config_path=settings.config_path)
        await services.orchestrator.sync_config()
    except (ConfigError, OSError) as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await config_service.write_audit(
        services.session,
        section="positions",
        keys=[code],
        reason=str(payload.get("reason") or API_REASON),
        actor="api",
        detail=f"API 更新岗位 {code}",
    )
    return {"ok": True, "code": code}


@router.get(
    "/status",
    summary="配置生效状态、revision 与关键开关",
    dependencies=[Depends(require_admin)],
)
async def config_status() -> dict[str, object]:
    from core.deps import get_container

    container = get_container()
    settings = container.settings
    return {
        "environment": settings.environment,
        "im_channel": settings.im_channel,
        "im_enabled": settings.im_enabled,
        "mail_mode": settings.mail_mode,
        "llm_mode": settings.llm_mode,
        "llm_enabled": settings.llm_enabled,
        "auth": "enabled" if (settings.api_token or "").strip() else "disabled",
        "admin_web": "enabled" if (settings.admin_password or settings.api_token or "").strip() else "disabled",
        "rev": config_state.compute_rev(settings),
        "env_rev": config_state.env_rev(),
        "effect": await config_state.effect_status(container),
        "config_error": container.config_error,
    }


@router.get(
    "/audits",
    summary="最近配置审计记录（不含密钥值）",
    dependencies=[Depends(require_admin)],
)
async def list_audits(
    limit: int = 20,
    section: str = "",
    services: Services = Depends(get_services),
) -> dict[str, object]:
    rows = await config_service.recent_audits(
        services.session, limit=max(1, min(limit, 100)), section=section or None
    )
    return {
        "items": [
            {
                "id": row.id,
                "section": row.section,
                "action": row.action,
                "keys": row.keys,
                "reason": row.reason,
                "actor": row.actor,
                "result": row.result,
                "detail": row.detail,
                "before_rev": row.before_rev,
                "after_rev": row.after_rev,
                "created_at": row.created_at.isoformat() if row.created_at else "",
            }
            for row in rows
        ]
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
