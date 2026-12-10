"""配置台的页面路由（Jinja2 模板，无前端构建）。

三件事刻意做得很朴素：

- **不用前端框架**：几个表单而已，引 React/Vue 会让「装这套系统的人」多一个
  ``npm`` 依赖，出事时也更难查。
- **样式内联在模板里**：不挂 StaticFiles，就不必担心反代前缀（``/hr/``）下的
  静态路径 404——这类问题在小公司部署里极常见。
- **页面只做「展示 + 提交」**：所有读写和校验都在 ``service/config_admin``，
  页面上不写业务逻辑。
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, BackgroundTasks, Depends, Form, Request
from fastapi.responses import HTMLResponse, RedirectResponse, Response
from fastapi.templating import Jinja2Templates

from config.settings import Settings
from core.deps import Container, Services, get_container, get_services, get_settings_dep, reload_container
from core.logging import get_logger
from service import (
    config_admin,
    config_doctor,
    config_service,
    config_state,
    config_validate,
    llm_probe,
    org_admin,
)
from service.config_admin import ConfigError, ProviderItem, SupervisorDraft
from web import auth

from api.v1.admin import router as admin_api_router

logger = get_logger(__name__)

router = APIRouter(tags=["admin-web"])

#: JSON 接口挂在 ``/admin/api/*``：与页面同源，浏览器自动带 cookie；命令行带
#: ``X-API-Token`` 也能调。放在这里而不是 ``api/v1``，是为了让路径对使用者直观
#: （配置台的东西都在 ``/admin`` 下）。
router.include_router(admin_api_router)

TEMPLATE_DIR = Path(__file__).resolve().parent / "templates"
templates = Jinja2Templates(directory=str(TEMPLATE_DIR))

_MODE_LABELS = {
    "auto": "auto（有 key 就用，没有就退回规则）",
    "live": "live（必须用大模型）",
    "off": "off（只用规则，不调模型）",
    "local": "local（本地/私有化模型，跳过脱敏）",
}


def _client_ip(request: Request) -> str:
    # 反代后面要拿真实 IP；没有反代时 request.client 就是浏览器
    forwarded = request.headers.get("x-forwarded-for", "")
    if forwarded:
        return forwarded.split(",")[0].strip()
    return request.client.host if request.client else "unknown"


def _set_session(response: Response, settings: Settings, request: Request) -> None:
    response.set_cookie(
        auth.COOKIE_NAME,
        auth.issue_cookie(settings),
        max_age=auth.SESSION_SECONDS,
        httponly=True,  # 页面脚本读不到
        samesite="lax",
        secure=request.url.scheme == "https",
        path="/",
    )


def _logged_in(request: Request, settings: Settings) -> bool:
    return auth.verify_cookie(settings, request.cookies.get(auth.COOKIE_NAME))


def _render(request: Request, name: str, **ctx: object) -> HTMLResponse:
    return templates.TemplateResponse(request, name, ctx)


# --------------------------------------------------------------------------- #
# 登录
# --------------------------------------------------------------------------- #
@router.get("/admin/login", response_class=HTMLResponse, include_in_schema=False)
async def login_page(request: Request, settings: Settings = Depends(get_settings_dep)) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if _logged_in(request, settings):
        return RedirectResponse("/admin", status_code=303)
    return _render(request, "login.html", page="login", error="")


@router.post("/admin/login", response_class=HTMLResponse, include_in_schema=False)
async def login_submit(
    request: Request,
    password: str = Form(""),
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")

    ip = _client_ip(request)
    remain = auth.is_locked(ip)
    if remain:
        return _render(
            request,
            "login.html",
            page="login",
            error=f"尝试次数过多，请 {remain // 60 + 1} 分钟后再试。",
        )

    if not auth.check_password(settings, password):
        locked = auth.note_failure(ip)
        msg = (
            f"口令不对。连续错误 {auth.MAX_FAILS} 次会锁定 {auth.LOCK_SECONDS // 60} 分钟。"
            if not locked
            else f"口令不对，已锁定 {locked // 60 + 1} 分钟。"
        )
        logger.warning("admin.login_failed", extra={"ip": ip})
        return _render(request, "login.html", page="login", error=msg)

    auth.clear_failures(ip)
    logger.info("admin.login_ok", extra={"ip": ip})
    response = RedirectResponse("/admin", status_code=303)
    _set_session(response, settings, request)
    return response


@router.get("/admin/logout", include_in_schema=False)
async def logout() -> Response:
    response = RedirectResponse("/admin/login", status_code=303)
    response.delete_cookie(auth.COOKIE_NAME, path="/")
    return response


# --------------------------------------------------------------------------- #
# 入口：网址带 token 进来一次，之后靠 cookie
# --------------------------------------------------------------------------- #
@router.get("/admin", response_class=HTMLResponse, include_in_schema=False)
async def index(request: Request, token: str = "", settings: Settings = Depends(get_settings_dep)) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")

    if token:
        if auth.check_password(settings, token):
            auth.clear_failures(_client_ip(request))
            response = RedirectResponse("/admin", status_code=303)  # 把口令从地址栏抹掉
            _set_session(response, settings, request)
            return response
        # 口令不对：走登录页，别把错口令留在地址栏
        return RedirectResponse("/admin/login", status_code=303)

    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    container = get_container()
    checks = await config_doctor.run_checks(settings, engine=container.engine)
    counts = config_doctor.summary(checks)
    return _render(
        request,
        "index.html",
        page="index",
        checks=checks,
        counts=counts,
        settings=settings,
        company=container.company_config,
        config_error=container.config_error,
        status=await _status_strip(container),
    )



# --------------------------------------------------------------------------- #
# 组织与主管
# --------------------------------------------------------------------------- #
async def _org_rows(
    services: Services, container: Container, settings: Settings
) -> tuple[list[dict[str, object]], str]:
    """部门卡片要显示的全部内容：可编辑的主管信息 + 只读的连接/授权三列。

    只读那几项（生效群、授权状态、在投人数）写在 ``service/org_admin`` 里，
    因为它们来自数据库和 IM 事件，**不能**做成输入框——``departments.d`` 里
    没有这些字段，写进去也会被忽略，那就又造出一次「保存成功但不生效」。
    """
    status = await org_admin.department_status(
        services.session,
        container.company_config.departments,
        fallback_chat_id=settings.default_chat_id,
        channel=settings.im_channel,
    )
    # 草稿清单：页面上「这条现在吃的是草稿还是 positions.yaml」必须能看出来，
    # 否则「删草稿」按钮就没有判断依据。
    draft_dir = config_admin.default_draft_dir(settings.config_path)
    drafts = config_admin.read_department_drafts(draft_dir)
    rows: list[dict[str, object]] = []
    for department in container.company_config.departments:
        supervisor = department.supervisor
        info = status.get(department.name)
        draft_path = drafts.get(department.name)
        rows.append(
            {
                "name": department.name,
                "code": supervisor.code or department.name,
                "supervisor": {
                    "name": supervisor.name,
                    "title": supervisor.title,
                    "email": supervisor.email,
                    "feishu_open_id": supervisor.feishu_open_id,
                    "dingtalk_user_id": supervisor.dingtalk_user_id,
                    "feishu_chat_id": supervisor.feishu_chat_id,
                    "dingtalk_chat_id": supervisor.dingtalk_chat_id,
                },
                "positions": [
                    {"code": p.code, "title": p.title, "headcount": p.headcount}
                    for p in department.positions
                ],
                "chat_id": info.chat_id if info else "",
                "chat_source": info.chat_source if info else "未知（数据库没连上）",
                "state": info.state if info else org_admin.STATE_UNBOUND,
                "state_label": info.state_label if info else "未知",
                "bound_at": info.bound_at if info else "",
                # 绑定时记的是「实际渠道」，没绑定就退回当前主平台——否则一个
                # 没绑的钉钉部门会显示成「飞书 open_id」，让人往错的地方填。
                "channel": (info.channel if info and info.channel else settings.im_channel),
                "external_id": info.external_id if info else "",
                "in_flight": info.in_flight if info else 0,
                "has_draft": draft_path is not None,
                "draft_file": draft_path.name if draft_path else "",
            }
        )
    return rows, ""


def _org_impact(
    old: dict[str, tuple[str, str, int]],
    entries: dict[str, "SupervisorDraft"],
) -> list[str]:
    """保存后「这件事影响了谁」——只在真的换了人的部门上说。

    ``old`` 是**保存之前**的快照 ``{部门: (主管名, 邮箱, 在投人数)}``：
    必须提前拍，因为 ``sync_config()`` 会把容器里的配置就地换成新的，
    保存后再比对永远是"没变"。
    """
    lines: list[str] = []
    for department, (old_name, old_email, count) in old.items():
        draft = entries.get(department)
        if draft is None:
            continue
        new_name = (draft.name or "").strip()
        if new_name and old_name != new_name:
            if count:
                lines.append(
                    f"{department}：主管 {old_name or '（空）'} → {new_name}，"
                    f"{count} 份还在流程里的简历从现在起归新主管处理"
                )
            else:
                lines.append(f"{department}：主管 {old_name or '（空）'} → {new_name}（暂时没有在流程里的简历）")
        if (draft.email or "").strip() != old_email:
            lines.append(
                f"{department}：简历包抄送邮箱 {old_email or '（空）'} → {draft.email or '（不发邮件）'}"
                "，下一轮派简历起按新邮箱抄送"
            )
    return lines


async def _last_org_note(services: Services) -> list[str]:
    """最近一次成功保存的「影响」——重定向回页面后还得能看见。"""
    rows = await config_service.recent_audits(services.session, limit=1, section="org")
    if not rows:
        return []
    latest = rows[0]
    detail = str(getattr(latest, "detail", "") or "").strip()
    if not detail:
        return []
    # 只展示 10 分钟内的：半小时前的影响再挂着会误导人
    created = getattr(latest, "created_at", None)
    if created is not None:
        from datetime import datetime, timezone

        age = (datetime.now(timezone.utc).replace(tzinfo=None) - created).total_seconds()
        if age > 600:
            return []
    return [item for item in detail.split("；") if item.strip()]


@router.get("/admin/departments", response_class=HTMLResponse, include_in_schema=False)
@router.get("/admin/org", response_class=HTMLResponse, include_in_schema=False)
async def org_page(
    request: Request,
    saved: str = "",
    unbound: str = "",
    restored: str = "",
    dept: str = "",
    error: str = "",
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    container = get_container()
    rows, warn = await _org_rows(services, container, settings)
    return _render(
        request,
        "org.html",
        page="org",
        rows=rows,
        # 抽屉里要显示哪一个：保存/解绑/删草稿之后重定向回来时带着部门名，
        # 让抽屉停在那儿，而不是让人再点一次。
        focus=dept if any(row["name"] == dept for row in rows) else "",
        company=container.company_config.company,
        mailbox=container.company_config.mailbox,
        config_error=container.config_error or warn,
        saved=saved == "1",
        unbound=unbound == "1",
        restored=restored == "1",
        impact=await _last_org_note(services),
        status=await _status_strip(container),
        error=error,
    )


@router.post("/admin/departments", response_class=HTMLResponse, include_in_schema=False)
@router.post("/admin/org", response_class=HTMLResponse, include_in_schema=False)
async def org_save(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    container = get_container()
    departments = [d.name for d in container.company_config.departments]
    form = await request.form()
    names = form.getlist("dept")
    sup_names = form.getlist("sup_name")
    sup_titles = form.getlist("sup_title")
    sup_emails = form.getlist("sup_email")
    sup_open_ids = form.getlist("sup_open_id")
    sup_dingtalk_ids = form.getlist("sup_dingtalk_id")
    sup_feishu_groups = form.getlist("sup_feishu_group")
    sup_dingtalk_groups = form.getlist("sup_dingtalk_group")
    # 抽屉里的表单会带上抽屉标记：保存完要把人送回同一个抽屉，而不是关掉就走。
    from_drawer = str(form.get("drawer") or "") == "1"
    back = "/admin/departments" if request.url.path.endswith("/departments") else "/admin/org"

    async def _fail(message: str) -> HTMLResponse:
        rows, warn = await _org_rows(services, container, settings)
        focus = str(names[0]).strip() if names else ""
        return _render(
            request,
            "org.html",
            page="org",
            rows=rows,
            focus=focus if any(row["name"] == focus for row in rows) else "",
            company=container.company_config.company,
            mailbox=container.company_config.mailbox,
            config_error=container.config_error or warn,
            saved=False,
            unbound=False,
            restored=False,
            impact=[],
            status=await _status_strip(container),
            error=message,
        )

    if not names:
        return await _fail("没有收到任何部门，页面可能过期了，刷新一次重试。")

    # 保存前先拍一张快照：影响提示要比对"改之前"，而 sync_config 会就地换掉配置
    before_status = await org_admin.department_status(
        services.session,
        container.company_config.departments,
        fallback_chat_id=settings.default_chat_id,
        channel=settings.im_channel,
    )
    before = {
        department.name: (
            (department.supervisor.name or "").strip(),
            (department.supervisor.email or "").strip(),
            before_status.get(department.name).in_flight if department.name in before_status else 0,
        )
        for department in container.company_config.departments
    }

    entries: dict[str, SupervisorDraft] = {}
    for idx, name in enumerate(names):
        department = str(name).strip()
        if department not in departments:
            return await _fail(f"部门「{department}」已经不在配置里了，刷新一次重试。")
        entries[department] = SupervisorDraft(
            name=str(sup_names[idx]) if idx < len(sup_names) else "",
            title=str(sup_titles[idx]) if idx < len(sup_titles) else "",
            email=str(sup_emails[idx]) if idx < len(sup_emails) else "",
            feishu_open_id=str(sup_open_ids[idx]) if idx < len(sup_open_ids) else "",
            dingtalk_user_id=str(sup_dingtalk_ids[idx]) if idx < len(sup_dingtalk_ids) else "",
            feishu_chat_id=str(sup_feishu_groups[idx]) if idx < len(sup_feishu_groups) else "",
            dingtalk_chat_id=str(sup_dingtalk_groups[idx]) if idx < len(sup_dingtalk_groups) else "",
        )

    try:
        written = config_admin.write_department_drafts(
            entries,
            draft_dir=config_admin.default_draft_dir(settings.config_path),
            known_departments=departments,
            channel=settings.im_channel,
        )
    except ConfigError as exc:
        return await _fail(str(exc))
    except OSError as exc:
        logger.error("admin.org_write_failed", extra={"error": str(exc)})
        return await _fail(f"写入草稿文件失败：{exc}")

    # 写盘之后要让它真的生效：重读 YAML → 更新容器里的 company_config → 同步进数据库。
    # 不调这一步，页面会「保存成功」，但机器人下一句话还是叫旧主管的名字。
    try:
        stats = await services.orchestrator.sync_config()
    except Exception as exc:  # noqa: BLE001 - 草稿已落盘，报错要让人知道没生效
        logger.error("admin.org_sync_failed", extra={"error": str(exc)})
        return await _fail(f"草稿已写入（{len(written)} 个文件），但重新加载配置失败：{exc}")

    # 影响提示：先说清「换人影响了谁」，再把它连同审计一起落库，
    # 这样重定向回页面还能看到（GET 会读最近一条 org 审计）。
    impact = _org_impact(before, entries)
    reason = str(form.get("reason") or "").strip() or "在配置台修改部门主管"
    await config_service.write_audit(
        services.session,
        section="org",
        keys=sorted(entries),
        reason=reason,
        detail="；".join(impact) or "主管信息没有变化（只是重写了一遍草稿）",
    )

    logger.info(
        "admin.org_saved",
        extra={"departments": len(entries), "files": len(written), **{k: int(v) for k, v in stats.items()}},
    )
    if from_drawer and len(entries) == 1:
        from urllib.parse import quote

        only = next(iter(entries))
        return RedirectResponse(f"{back}?saved=1&dept={quote(only)}", status_code=303)
    return RedirectResponse(f"{back}?saved=1", status_code=303)


@router.post("/admin/org/new", response_class=HTMLResponse, include_in_schema=False)
async def org_new(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    """新增部门：IT 管理员在页面上填部门名和主管信息，不再手改 positions.yaml。

    新部门先落 ``departments.d/`` 草稿，再由 ``sync_config`` 合并进运行配置。
    草稿合并逻辑对「配置里不存在的部门」是整份追加，所以不需要先改主 YAML。
    岗位可以之后在岗位配置里补；没有岗位的部门不会派发简历，只作为组织占位。
    """
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    form = await request.form()
    department = str(form.get("dept_name") or "").strip()
    if not department:
        return _redirect_with_error(request, "org", "部门名称不能为空")
    container = get_container()
    existing = [d.name for d in container.company_config.departments]
    if department in existing:
        return _redirect_with_error(request, "org", f"部门「{department}」已存在，请直接编辑")

    entry = SupervisorDraft(
        name=str(form.get("sup_name") or "").strip(),
        title=str(form.get("sup_title") or "").strip(),
        email=str(form.get("sup_email") or "").strip(),
        feishu_open_id=str(form.get("sup_open_id") or "").strip(),
        dingtalk_user_id=str(form.get("sup_dingtalk_id") or "").strip(),
        feishu_chat_id=str(form.get("sup_feishu_group") or "").strip(),
        dingtalk_chat_id=str(form.get("sup_dingtalk_group") or "").strip(),
    )
    try:
        config_admin.write_department_drafts(
            {department: entry},
            draft_dir=config_admin.default_draft_dir(settings.config_path),
            channel=settings.im_channel,
        )
    except (ConfigError, OSError) as exc:
        return _redirect_with_error(request, "org", f"新增部门失败：{exc}")

    try:
        await services.orchestrator.sync_config()
    except Exception as exc:  # noqa: BLE001 - 草稿已落盘，必须让人知道没生效
        logger.error("admin.org_new_sync_failed", extra={"error": str(exc)})
        return _redirect_with_error(
            request, "org", f"部门草稿已写入，但重新加载配置失败：{exc}"
        )

    await config_service.write_audit(
        services.session,
        section="org",
        action="create",
        keys=[department],
        reason=str(form.get("reason") or "").strip() or "在配置台新增部门",
        detail=f"新增部门「{department}」，主管 {entry.name or '（待指定）'}",
    )
    logger.info("admin.org_created", extra={"department": department})
    from urllib.parse import quote

    return RedirectResponse(f"/admin/org?saved=1&dept={quote(department)}", status_code=303)


# --------------------------------------------------------------------------- #
# 公司与邮箱资料
# --------------------------------------------------------------------------- #
@router.get("/admin/setup", response_class=HTMLResponse, include_in_schema=False)
async def setup_page(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked
    container = get_container()
    checks = await config_doctor.run_checks(settings, engine=container.engine)
    links = {
        "im": "/admin/im",
        "im_cred": "/admin/im",
        "im_chat": "/admin/im",
        "hr_im": "/admin/im",
        "hr_mail": "/admin/email",
        "mail_mode": "/admin/email",
        "smtp": "/admin/email",
        "imap": "/admin/email",
        "inbound": "/admin/email",
        "llm": "/admin/models",
        "admin_pw": "/admin/system",
        "api_token": "/admin/system",
    }
    rows = [
        {"check": check, "link": links.get(check.key, "")}
        for check in checks
    ]
    return _render(
        request,
        "setup.html",
        page="setup",
        rows=rows,
        counts=config_doctor.summary(checks),
        status=await _status_strip(container),
    )


@router.get("/admin/company", response_class=HTMLResponse, include_in_schema=False)
async def company_page(
    request: Request,
    saved: str = "",
    error: str = "",
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked
    container = get_container()
    return _render(
        request,
        "company.html",
        page="company",
        company=container.company_config.company,
        mailbox=container.company_config.mailbox,
        schedule=container.company_config.schedule,
        saved=saved == "1",
        error=error,
        status=await _status_strip(container),
    )


@router.post("/admin/company", response_class=HTMLResponse, include_in_schema=False)
async def company_save(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked
    form = await request.form()
    payload = {
        "company": {
            "name": str(form.get("company_name") or "").strip(),
            "hr_name": str(form.get("hr_name") or "").strip(),
            "hr_title": str(form.get("hr_title") or "").strip(),
            "hr_contact": str(form.get("hr_contact") or "").strip(),
        },
        "mailbox": {
            "address": str(form.get("mailbox_address") or "").strip(),
            "sender_name": str(form.get("sender_name") or "").strip(),
            "interview_location": str(form.get("interview_location") or "").strip(),
            "meeting_link": str(form.get("meeting_link") or "").strip(),
            "reply_token_domain": str(form.get("reply_token_domain") or "").strip(),
        },
        "schedule": {
            "cron": str(form.get("schedule_cron") or "0 9 * * *").strip(),
            "timezone": str(form.get("schedule_timezone") or "Asia/Shanghai").strip(),
            "lookback_hours": int(str(form.get("lookback_hours") or "24")),
            "max_resumes_per_cycle": int(str(form.get("max_resumes_per_cycle") or "500")),
        },
    }
    try:
        config_admin.write_company_overlay(payload, config_path=settings.config_path)
        await services.orchestrator.sync_config()
    except (ConfigError, ValueError, OSError) as exc:
        container = get_container()
        return _render(
            request,
            "company.html",
            page="company",
            company=container.company_config.company,
            mailbox=container.company_config.mailbox,
            schedule=container.company_config.schedule,
            saved=False,
            error=f"保存失败：{exc}",
            status=await _status_strip(container),
        )
    await config_service.write_audit(
        services.session,
        section="company",
        keys=["company", "mailbox", "schedule"],
        reason=str(form.get("reason") or "").strip() or "在配置台修改公司资料",
        detail="公司/HR/邮箱/调度覆盖层已更新",
    )
    logger.info("admin.company_saved")
    return RedirectResponse("/admin/company?saved=1", status_code=303)


# --------------------------------------------------------------------------- #
# 岗位与筛选规则
# --------------------------------------------------------------------------- #
@router.get("/admin/positions", response_class=HTMLResponse, include_in_schema=False)
async def positions_page(
    request: Request,
    saved: str = "",
    error: str = "",
    code: str = "",
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked
    container = get_container()
    rows = []
    for department in container.company_config.departments:
        for position in department.positions:
            rows.append(
                {
                    "code": position.code,
                    "title": position.title,
                    "department": department.name,
                    "headcount": position.headcount,
                    "keywords": "、".join(position.keywords),
                    "threshold": position.screening.threshold,
                    "description": getattr(position, "description", ""),
                    "screening": position.screening.model_dump(mode="json"),
                    "active": getattr(position, "active", True),
                }
            )
    focus = next((row for row in rows if row["code"] == code), None)
    return _render(
        request,
        "positions.html",
        page="positions",
        rows=rows,
        focus=focus,
        saved=saved == "1",
        error=error,
        departments=[d.name for d in container.company_config.departments],
        status=await _status_strip(container),
    )


@router.post("/admin/positions", response_class=HTMLResponse, include_in_schema=False)
async def positions_save(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    import json

    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked
    form = await request.form()
    code = str(form.get("code") or "").strip()
    if not code:
        return _redirect_with_error(request, "positions", "岗位 code 不能为空")
    keywords = [
        item.strip()
        for item in str(form.get("keywords") or "").replace("，", ",").split(",")
        if item.strip()
    ]
    try:
        screening = json.loads(str(form.get("screening_json") or "{}"))
        if not isinstance(screening, dict):
            raise ValueError("筛选规则必须是 JSON 对象")
        screening["threshold"] = float(str(form.get("threshold") or screening.get("threshold") or 60))
        payload = {
            "code": code,
            "title": str(form.get("title") or "").strip(),
            "department": str(form.get("department") or "").strip(),
            "headcount": int(str(form.get("headcount") or "1")),
            "description": str(form.get("description") or "").strip(),
            "keywords": keywords,
            "screening": screening,
        }
        config_admin.write_position_draft(payload, config_path=settings.config_path)
        await services.orchestrator.sync_config()
    except (ValueError, ConfigError, OSError) as exc:
        return _redirect_with_error(request, "positions", f"保存失败：{exc}")

    await config_service.write_audit(
        services.session,
        section="positions",
        keys=[code],
        reason=str(form.get("reason") or "").strip() or "在配置台修改岗位与筛选规则",
        detail=f"岗位 {code}（{payload['title']}）已更新",
    )
    return RedirectResponse(f"/admin/positions?saved=1&code={code}", status_code=303)


@router.post("/admin/departments/unbind", response_class=HTMLResponse, include_in_schema=False)
@router.post("/admin/org/unbind", response_class=HTMLResponse, include_in_schema=False)
async def org_unbind(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    """解绑主管（危险操作）。

    页面上的按钮是红色的、点了还有一次浏览器确认；服务端**再要一次** ``confirm=1``：
    表单可以被脚本伪造，也不能靠前端拦。解绑之后主管要重新在 IM 里说「绑定<部门>」，
    并且在 HR 确认之前不会收到简历包。
    """
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    form = await request.form()
    department = str(form.get("dept") or "").strip()
    container = get_container()
    known = [d.name for d in container.company_config.departments]
    if department not in known:
        return _redirect_with_error(request, "org", f"部门「{department}」不存在，刷新后重试")

    if str(form.get("confirm") or "") != "1":
        return _redirect_with_error(request, "org", "解绑需要二次确认：请重新点一次「解绑主管」并确认")

    ok, detail = await org_admin.unbind(services.session, department)
    if not ok:
        return _redirect_with_error(request, "org", detail or "解绑失败")
    await config_service.write_audit(
        services.session,
        section="org",
        action="unbind",
        keys=[department],
        reason=str(form.get("reason") or "").strip() or "在配置台解绑主管",
        detail=f"已解绑「{department}」的主管 {detail}；需要他在 IM 里重新绑定",
    )
    logger.info("admin.org_unbound", extra={"department": department})
    if str(form.get("drawer") or "") == "1":
        from urllib.parse import quote

        return RedirectResponse(f"/admin/org?unbound=1&dept={quote(department)}", status_code=303)
    return RedirectResponse("/admin/org?unbound=1", status_code=303)


@router.post("/admin/departments/draft/delete", response_class=HTMLResponse, include_in_schema=False)
@router.post("/admin/org/draft/delete", response_class=HTMLResponse, include_in_schema=False)
async def org_draft_delete(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    """删掉一个部门的草稿 = 恢复成 ``positions.yaml`` 里的原生配置。

    同样要 ``confirm=1``。删之前 ``config_admin.delete_department_draft`` 会把
    草稿拷一份进 ``var/backup/``，删错了还能捞回来。
    """
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    form = await request.form()
    department = str(form.get("dept") or "").strip()
    container = get_container()
    known = [d.name for d in container.company_config.departments]
    if department not in known:
        return _redirect_with_error(request, "org", f"部门「{department}」不存在，刷新后重试")
    if str(form.get("confirm") or "") != "1":
        return _redirect_with_error(request, "org", "删除草稿需要二次确认：再点一次「删除草稿」并确认")

    from urllib.parse import quote

    try:
        removed = config_admin.delete_department_draft(
            department, draft_dir=config_admin.default_draft_dir(settings.config_path)
        )
    except ConfigError as exc:
        return _redirect_with_error(request, "org", str(exc))
    if removed is None:
        return _redirect_with_error(
            request,
            "org",
            f"「{department}」没有配置台生成的草稿，现在用的就是 positions.yaml 里的原生配置",
        )

    try:
        await services.orchestrator.sync_config()
    except Exception as exc:  # noqa: BLE001 - 草稿已删，得让人知道没重新加载
        logger.error("admin.org_draft_sync_failed", extra={"error": str(exc)})
        return _redirect_with_error(
            request, "org", f"草稿文件已删除（{removed.name}），但重新加载配置失败：{exc}"
        )

    await config_service.write_audit(
        services.session,
        section="org",
        action="draft_delete",
        keys=[department],
        reason=str(form.get("reason") or "").strip() or "在配置台删除部门草稿",
        detail=f"已删除「{department}」的草稿 {removed.name}，恢复成 positions.yaml 里的主管",
    )
    logger.info("admin.org_draft_deleted", extra={"department": department, "file": removed.name})
    return RedirectResponse(f"/admin/org?restored=1&dept={quote(department)}", status_code=303)


# --------------------------------------------------------------------------- #
# 连接（飞书 / 钉钉 / 邮箱）
# --------------------------------------------------------------------------- #
#: 连接页可改的键：分组只影响展示顺序，写入都走同一条 ``write_env``。
_CONN_SECTIONS: tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...] = (
    (
        "im",
        "用哪个办公软件",
        (("IM_CHANNEL", "渠道（feishu / dingtalk / email；改完重启才彻底生效）"),),
    ),
    (
        "feishu",
        "飞书",
        (
            ("FEISHU_MODE", "模式（live 真发消息 / mock 只写库）"),
            ("FEISHU_APP_ID", "App ID"),
            ("FEISHU_APP_SECRET", "App Secret"),
            ("FEISHU_CHAT_ID", "群 chat_id（oc_ 开头）"),
            ("FEISHU_HR_CHAT_ID", "HR 协调群 chat_id（留空退回群 chat_id）"),
            ("FEISHU_PUSH_TARGET", "推送目标（group / user）"),
            ("FEISHU_MENTION_OPEN_IDS", "群消息 @ 谁（open_id，逗号分隔）"),
            ("FEISHU_WEBHOOK_URL", "群机器人 webhook（可选）"),
            ("FEISHU_VERIFY_MODE", "回调校验（auto / strict / off）"),
            ("FEISHU_VERIFICATION_TOKEN", "Verification Token"),
            ("FEISHU_ENCRYPT_KEY", "Encrypt Key"),
            ("HR_FEISHU_OPEN_ID", "HR 的 open_id（ou_ 开头，审批人身份）"),
        ),
    ),
    (
        "dingtalk",
        "钉钉",
        (
            ("DINGTALK_MODE", "模式（live / mock）"),
            ("DINGTALK_APP_KEY", "Client ID / AppKey"),
            ("DINGTALK_APP_SECRET", "Client Secret"),
            ("DINGTALK_CLIENT_ID", "Stream Client ID（留空 = AppKey）"),
            ("DINGTALK_ROBOT_CODE", "RobotCode（留空 = Client ID）"),
            ("DINGTALK_CHAT_ID", "默认群会话 ID（openConversationId）"),
            ("DINGTALK_HR_CHAT_ID", "HR 协调群 ID（留空退回默认群）"),
            ("DINGTALK_PUSH_TARGET", "推送目标（group / user）"),
            ("DINGTALK_MENTION_USER_IDS", "群消息 @ 谁（userId，逗号分隔）"),
            ("HR_DINGTALK_USER_ID", "HR 的 userId（审批人身份）"),
        ),
    ),
    (
        "mail",
        "邮箱",
        (
            ("MAIL_MODE", "模式（live / mock / off）"),
            ("MAIL_PROVIDER", "出站通道（smtp / resend）"),
            ("MAIL_INBOUND_PROVIDER", "入站通道（imap / resend）"),
            ("HR_MAILBOX", "HR 邮箱（收简历 + 审批人身份）"),
            ("HR_SENDER_NAME", "发件人显示名"),
            ("MAIL_ALLOWED_DOMAINS", "允许的主管/HR 邮箱域名（逗号分隔，留空不限制）"),
            ("RESEND_API_KEY", "Resend API Key"),
            ("RESEND_WEBHOOK_SECRET", "Resend Webhook 签名密钥"),
            ("RESEND_FROM", "Resend 发件地址（已验证域名）"),
            ("RESEND_RETRY_SECONDS", "Resend 事件重试间隔（秒）"),
            ("SMTP_HOST", "SMTP 主机"),
            ("SMTP_PORT", "SMTP 端口"),
            ("SMTP_USER", "SMTP 账号"),
            ("SMTP_PASSWORD", "SMTP 密码"),
            ("IMAP_HOST", "IMAP 主机"),
            ("IMAP_PORT", "IMAP 端口"),
            ("IMAP_USER", "IMAP 账号"),
            ("IMAP_PASSWORD", "IMAP 密码"),
            ("IMAP_INBOX", "收件文件夹（一般 INBOX）"),
            ("INBOUND_POLL_SECONDS", "多久拉一次邮件（秒）"),
        ),
    ),
)

_SECRET_KEYS = {
    "FEISHU_APP_SECRET",
    "FEISHU_ENCRYPT_KEY",
    "FEISHU_VERIFICATION_TOKEN",
    "FEISHU_WEBHOOK_URL",
    "DINGTALK_APP_SECRET",
    "RESEND_API_KEY",
    "RESEND_WEBHOOK_SECRET",
    "SMTP_PASSWORD",
    "IMAP_PASSWORD",
}

_INT_KEYS = {"SMTP_PORT", "IMAP_PORT", "INBOUND_POLL_SECONDS"}

_ENUM_KEYS = {
    "IM_CHANNEL": ("feishu", "dingtalk", "email"),
    "FEISHU_MODE": ("live", "mock"),
    "DINGTALK_MODE": ("live", "mock"),
    "MAIL_MODE": ("live", "mock", "off"),
    "MAIL_PROVIDER": ("smtp", "resend"),
    "MAIL_INBOUND_PROVIDER": ("imap", "resend"),
    "FEISHU_VERIFY_MODE": ("auto", "strict", "off"),
    "FEISHU_PUSH_TARGET": ("group", "user"),
    "DINGTALK_PUSH_TARGET": ("group", "user"),
}

_TRUE_TEXT = ("1", "true", "yes", "on", "y")


def _as_bool(value: object) -> bool:
    return str(value or "").strip().lower() in _TRUE_TEXT


def _conn_value(settings: Settings, key: str) -> str:
    """从 Settings 取某个键的当前值；密钥一律掩码显示。"""
    value = str(getattr(settings, key.lower(), "") or "")
    if key in _SECRET_KEYS:
        return config_admin.mask_secret(value)
    return value


def _conn_fields(settings: Settings) -> list[dict[str, object]]:
    locked = not _as_bool(settings.allow_im_channel_switch)
    out: list[dict[str, object]] = []
    for group, title, items in _CONN_SECTIONS:
        fields = []
        for key, label in items:
            raw = str(getattr(settings, key.lower(), "") or "")
            field: dict[str, object] = {
                "key": key,
                "label": label,
                "value": _conn_value(settings, key),
                "secret": key in _SECRET_KEYS,
                "has_value": bool(raw.strip()),
                "options": _ENUM_KEYS.get(key),
                "locked": False,
                "help": "",
            }
            # 渠道锁：``ALLOW_IM_CHANNEL_SWITCH`` 关着时渠道一栏只读，
            # 防止在页面上手滑把机器人切到一个没配凭证的平台。
            if key == "IM_CHANNEL" and locked:
                field["locked"] = True
                field["help"] = "先打开「允许在页面上切渠道」，渠道才可改。"
            fields.append(field)
        out.append({"group": group, "title": title, "fields": fields})
    return out


def _conn_collect(form: Any, settings: Settings) -> tuple[dict[str, str], list[str]]:
    """按 ``_CONN_SECTIONS`` 收表单：返回「要写进 .env 的键值」和「校验错误」。"""
    updates: dict[str, str] = {}
    errors: list[str] = []
    locked = not _as_bool(settings.allow_im_channel_switch)
    for _group, _title, items in _CONN_SECTIONS:
        for key, label in items:
            if key not in form:
                continue
            value = str(form.get(key) or "").strip()
            if key in _SECRET_KEYS and not value:
                # 密钥留空 = 不改。要清空就手改 .env：页面上没法区分
                # 「忘了填」和「想删掉」，宁可保留原值也不能把密码洗掉。
                continue
            if key in _ENUM_KEYS and value not in _ENUM_KEYS[key]:
                errors.append(f"{label} 只能是 {' / '.join(_ENUM_KEYS[key])}")
                continue
            if key in _INT_KEYS and value and not value.lstrip("-").isdigit():
                errors.append(f"{label} 要填数字，现在是「{value}」")
                continue
            if key == "IM_CHANNEL" and locked and value != str(settings.im_channel):
                errors.append("渠道一栏锁着：先把「允许在页面上切渠道」打开再改。")
                continue
            updates[key] = value
    return updates, errors


async def _render_conn(
    request: Request,
    settings: Settings,
    *,
    only: str = "",
    saved: bool = False,
    error: str = "",
    test_kind: str = "",
    test_ok: bool | None = None,
    test_detail: str = "",
    preview: list[str] | None = None,
    pending_token: str = "",
) -> HTMLResponse:
    """渲染连接页。

    ``only`` 控制只显示哪一块：``""`` 全量（``/admin/conn``，兼容老入口）、
    ``"im"``（``/admin/im``）、``"email"``（``/admin/email``）。
    三条路径共用同一个 POST 处理器与同一份模板，字段名一个不改——
    拆页面只是少滚屏，不是换实现。
    """
    page = {"im": "im", "email": "email"}.get(only, "conn")
    action = {"im": "/admin/im", "email": "/admin/email"}.get(only, "/admin/conn")
    return _render(
        request,
        "conn.html",
        page=page,
        only=only,
        form_action=action,
        sections=_conn_fields(settings),
        saved=saved,
        error=error,
        test_kind=test_kind,
        test_ok=test_ok,
        test_detail=test_detail,
        settings=settings,
        status=await _status_strip(get_container()),
        legacy_keys=config_admin.detect_legacy_keys(),
        preview=preview or [],
        pending_token=pending_token,
    )


@router.get("/admin/conn", response_class=HTMLResponse, include_in_schema=False)
async def conn_page(
    request: Request,
    saved: str = "",
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)
    return await _render_conn(request, settings, saved=saved == "1")


@router.get("/admin/im", response_class=HTMLResponse, include_in_schema=False)
async def im_page(
    request: Request,
    saved: str = "",
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)
    return await _render_conn(request, settings, only="im", saved=saved == "1")


@router.get("/admin/email", response_class=HTMLResponse, include_in_schema=False)
async def email_page(
    request: Request,
    saved: str = "",
    settings: Settings = Depends(get_settings_dep),
) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)
    return await _render_conn(request, settings, only="email", saved=saved == "1")


def _only_from_path(path: str) -> str:
    """从请求路径反推「只显示哪一块」：拆页后三个入口共用一套保存逻辑。"""
    if path.endswith("/admin/im"):
        return "im"
    if path.endswith("/admin/email"):
        return "email"
    return ""


@router.post("/admin/conn", response_class=HTMLResponse, include_in_schema=False)
@router.post("/admin/im", response_class=HTMLResponse, include_in_schema=False)
@router.post("/admin/email", response_class=HTMLResponse, include_in_schema=False)
async def conn_save(
    request: Request,
    background: BackgroundTasks,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    only = _only_from_path(request.url.path)
    section = {"im": "im", "email": "email"}.get(only, "conn")
    settings = config_service.disk_settings(settings)

    # 第二步：确认落盘（和模型/系统参数共用同一条保存管线）。
    applied = await _apply_pending(request, settings, services, background, section=section)
    if applied is not None:
        return applied

    form = await request.form()
    updates, errors = _conn_collect(form, settings)
    if errors:
        return await _render_conn(request, settings, only=only, error="；".join(errors[:3]))

    mailbox = str(updates.get("HR_MAILBOX") or settings.hr_mailbox).strip()
    mail_mode = str(updates.get("MAIL_MODE") or settings.mail_mode)
    if mail_mode != "off" and mailbox and "@" not in mailbox:
        return await _render_conn(request, settings, only=only, error=f"HR 邮箱格式不对：{mailbox}")

    changes = config_service.preview(section, updates, settings)
    if not changes:
        return RedirectResponse(f"{request.url.path}?saved=1", status_code=303)

    token = config_service.PENDING.put(
        config_service.PendingChange(
            section=section,
            updates=updates,
            reason=str(form.get("reason") or "").strip() or "在配置台修改连接配置",
            base_rev=config_service.section_rev(settings),
            actor="admin",
            ip=_client_ip(request),
        )
    )
    return await _render_conn(
        request, settings, only=only, preview=changes, pending_token=token
    )


@router.post("/admin/conn/test", response_class=HTMLResponse, include_in_schema=False)
async def conn_test(request: Request, settings: Settings = Depends(get_settings_dep)) -> Response:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)

    form = await request.form()
    kind = str(form.get("kind") or "").strip()
    # 测完回到发起测试的那一页（/admin/im 或 /admin/email），否则会跳回合并页
    only = str(form.get("only") or "").strip()
    container = get_container()
    text = "自检：这是一条来自配置台的测试消息，看到它就说明这条通道是通的。"

    if kind == "im":
        try:
            result = await container.feishu.push_text(settings.hr_im_user_id, text)
        except Exception as exc:  # noqa: BLE001 - 测试通道出错要显示原因，不能让页面 500
            return await _render_conn(request, settings, only=only, test_kind="im", test_ok=False, test_detail=str(exc))
        detail = f"mode={result.mode}" + (f"，失败原因：{result.error}" if result.error else "")
        return await _render_conn(request, settings, only=only, test_kind="im", test_ok=bool(result.ok), test_detail=detail)

    if kind == "mail":
        to = (settings.hr_mailbox or "").strip()
        if not to:
            return await _render_conn(
                request,
                settings,
                only=only,
                test_kind="mail",
                test_ok=False,
                test_detail="HR_MAILBOX 还没配",
            )
        try:
            sent = await container.mailbox.send(
                to=to, subject="ai-hr 配置台自检", body_text=text
            )
        except Exception as exc:  # noqa: BLE001
            return await _render_conn(request, settings, only=only, test_kind="mail", test_ok=False, test_detail=str(exc))
        detail = f"发往 {to}，mode={sent.mode}" + (f"，失败原因：{sent.error}" if sent.error else "")
        return await _render_conn(request, settings, only=only, test_kind="mail", test_ok=bool(sent.ok), test_detail=detail)

    return await _render_conn(request, settings, only=only, error="没认出要测哪条通道")


# --------------------------------------------------------------------------- #
# 状态带：每页顶部 40px，四个灯 + 待处理数
# --------------------------------------------------------------------------- #
#: 体检结果缓存：``config_doctor`` 每次都会真的连一次库（4 秒超时），
#: 6 个页面来回点会明显卡。30 秒足够新鲜，也够挡住连点。
_STATUS_CACHE: dict[str, object] = {"at": 0.0, "rev": "", "data": None}
_STATUS_TTL = 30.0

_LEVEL_RANK = {"ok": 0, "info": 1, "warn": 2, "fail": 3}


def _worst(checks: list, keys: tuple[str, ...]) -> tuple[str, str]:
    """取一组体检项里最差的那条：返回 (级别, 说明)。

    ``info`` 不参与评选。它是「说明」级别（"IM 渠道 = 钉钉""邮件模式 = live"），
    不表示有问题；未配置时 ``config_doctor`` 给的是 ``fail``。以前 ``info`` 排在
    ``ok`` 之上，于是钉钉模式下「IM 渠道（info）」压过「钉钉凭证（ok）」，
    整条灯显示成「未配置」——凭证明明是好的，页面在说谎。
    """
    picked = [c for c in checks if c.key in keys]
    if not picked:
        return "info", "没有相关检查"
    graded = [c for c in picked if c.level in ("ok", "warn", "fail")]
    if not graded:
        return "info", picked[0].detail
    worst = max(graded, key=lambda c: _LEVEL_RANK.get(c.level, 0))
    return worst.level, worst.detail


def _probe_snapshot(state: object) -> tuple[bool | None, str, str]:
    ok = getattr(state, "llm_probe_ok", None)
    detail = getattr(state, "llm_probe_detail", "") or ""
    at = getattr(state, "llm_probe_at", None)
    return ok, detail, at.isoformat(timespec="seconds") if at else ""


async def _status_strip(container: Container) -> dict[str, object]:
    """状态带数据。失败一律降级成"未知"，页面不能因此打不开。"""
    import time as _time

    settings = container.settings
    # 缓存 key 用**全量**摘要（.env + 各 yaml）：状态带里既有「生效状态」
    # （比对的就是全量 rev），也有根据部门/岗位配置跑出来的体检项。
    # 用 .env 摘要做 key 的话，改完部门草稿回来看到的还是 30 秒前的旧结论。
    rev = config_state.compute_rev(settings)
    cached = _STATUS_CACHE.get("data")
    if (
        cached is not None
        and _STATUS_CACHE.get("rev") == rev
        and (_time.time() - float(_STATUS_CACHE.get("at") or 0)) < _STATUS_TTL
    ):
        return dict(cached)  # type: ignore[arg-type]

    effect = await config_state.effect_status(container)
    try:
        checks = await config_doctor.run_checks(settings, engine=container.engine)
    except Exception as exc:  # noqa: BLE001 - 体检失败不该让页面 500
        logger.warning("admin.status_checks_failed", extra={"error": str(exc)})
        checks = []
    counts = config_doctor.summary(checks) if checks else {"ok": 0, "warn": 0, "fail": 0, "info": 0}

    im_level, im_detail = _worst(checks, ("im", "im_chat", "im_cred"))
    mail_level, mail_detail = _worst(checks, ("hr_mail", "mail_mode", "smtp", "imap", "inbound"))
    llm_level, llm_detail = _worst(checks, ("llm",))

    probe_ok, probe_detail, probe_at = (None, "", "")
    try:
        from model.runtime_state import RuntimeState

        async with container.session_factory() as session:
            probe_ok, probe_detail, probe_at = _probe_snapshot(await session.get(RuntimeState, 1))
    except Exception as exc:  # noqa: BLE001
        logger.debug("admin.probe_state_failed", extra={"error": str(exc)})

    # 模型灯：探测过就以探测为准（那才是"真能调通"），否则退回体检口径
    if probe_ok is True:
        llm_level, llm_detail = "ok", f"最近探测通（{probe_at}）"
    elif probe_ok is False:
        llm_level, llm_detail = "fail", probe_detail or "最近探测失败"

    data: dict[str, object] = {
        "rev": rev,
        "effect": effect,
        "im": {"level": im_level, "detail": im_detail},
        "mail": {"level": mail_level, "detail": mail_detail},
        "llm": {"level": llm_level, "detail": llm_detail},
        "pending": int(counts.get("warn", 0)) + int(counts.get("fail", 0)),
        "counts": counts,
    }
    _STATUS_CACHE.update(at=_time.time(), rev=rev, data=data)
    return data


# --------------------------------------------------------------------------- #
# 保存的两步：先预演（返回差异 + 令牌），再确认（落盘 + 审计）
# --------------------------------------------------------------------------- #
async def _apply_pending(
    request: Request,
    settings: Settings,
    services: Services,
    background: BackgroundTasks,
    *,
    section: str,
) -> Response | None:
    """确认阶段。拿到令牌就落盘；令牌无效返回 None 交给页面提示。"""
    form = await request.form()
    token = str(form.get("pending_token") or "").strip()
    if not token:
        return None

    change = config_service.PENDING.pop(token)
    if change is None:
        return _redirect_with_error(request, section, "预演已过期（超过 5 分钟），请重新提交一次")

    try:
        outcome = config_service.save(
            change.section,
            change.updates,
            reason=change.reason,
            base_rev=change.base_rev,
            settings=settings,
            ip=_client_ip(request),
        )
    except config_service.ConflictError:
        return _redirect_with_error(
            request, section, "配置在你确认期间被改过，请刷新页面重新预演一次"
        )
    except (config_service.SectionError, ConfigError) as exc:
        return _redirect_with_error(request, section, str(exc))
    except OSError as exc:
        logger.error("admin.config_write_failed", extra={"error": str(exc), "section": section})
        return _redirect_with_error(request, section, f"写入 .env 失败：{exc}")

    await config_service.write_audit(
        services.session,
        section=section,
        keys=outcome.keys,
        reason=outcome.reason,
        ip=change.ip,
        before_rev=outcome.before_rev,
        after_rev=outcome.after_rev,
        detail="；".join(outcome.changes),
    )

    # 配置已经落盘：重建容器让新值进入内存客户端。审计失败不影响这一步。
    # reload_container 内部按「磁盘 .env 的键 + 当前进程其余字段」合成新配置，
    # 不会把数据库连接也换成文件里的值。
    new_container = await reload_container()
    # 重建容器 = 新配置已经加载进内存，立刻更新生效凭证。
    # 不更新的话，页面会一直显示"待重启"——明明已经生效了，这比不显示更糟。
    await config_state.record_loaded(new_container)
    if section == "models":
        # 保存后异步探测一次（不阻塞响应）。llm_mode=off 时 probe 内部会跳过。
        background.add_task(_probe_after_save)

    logger.info(
        "admin.config_saved",
        extra={"section": section, "keys": outcome.keys, "changes": len(outcome.changes)},
    )
    return RedirectResponse(f"/admin/{section}?saved=1", status_code=303)


def _redirect_with_error(request: Request, section: str, message: str) -> RedirectResponse:
    """错误也用 redirect + query 传：避免刷新时重复提交。"""
    from urllib.parse import quote

    return RedirectResponse(f"/admin/{section}?error={quote(message)}", status_code=303)


async def _probe_after_save() -> None:
    container = get_container()
    if not container.settings.llm_enabled:
        logger.info("llm.probe_skipped", extra={"reason": "llm_mode=off"})
        return
    try:
        await llm_probe.probe_and_record(container)
    except Exception as exc:  # noqa: BLE001 - 探测失败只影响状态带
        logger.warning("llm.probe_failed", extra={"error": str(exc)})


async def _undo_state(services: Services, settings: Settings, section: str) -> dict[str, object]:
    """「撤销上次保存」能不能点，以及上次改了什么。

    三个条件同时成立才算能撤：有一条成功的保存记录、磁盘还是那次保存后的样子、
    备份目录里有可用的 ``.env`` 备份。任一不成立就把按钮藏起来——宁可没有入口，
    也不要给一个点了会报错的按钮。
    """
    info: dict[str, object] = {"available": False, "what": "", "reason": ""}
    if section not in config_service.UNDOABLE_SECTIONS:
        return info
    rows = await config_service.recent_audits(services.session, limit=5, section=section)
    last = next((row for row in rows if row.result == "ok" and row.action == "save"), None)
    if last is None:
        info["reason"] = "还没有通过配置台保存过"
        return info
    info["what"] = ", ".join(last.keys or []) or "—"
    if not last.after_rev or last.after_rev != config_service.section_rev(settings):
        info["reason"] = "上次保存之后 .env 又被改过（手工编辑或另一次保存）"
        return info
    if config_admin.latest_backup() is None:
        info["reason"] = "备份目录里没有可用的备份"
        return info
    info["available"] = True
    return info


async def _recent_changes(services: Services, limit: int = 10) -> list[dict[str, object]]:
    """页面底部的「最近 N 次变更」。读审计表，只读展示。"""
    rows = await config_service.recent_audits(services.session, limit=limit)
    out: list[dict[str, object]] = []
    for row in rows:
        out.append(
            {
                "when": row.created_at.strftime("%m-%d %H:%M") if row.created_at else "",
                "section": config_service.SECTION_TITLES.get(row.section, row.section or "—"),
                "action": row.action,
                "keys": ", ".join(row.keys or []) or "—",
                "reason": row.reason,
                "result": row.result,
                "detail": row.detail,
            }
        )
    return out


@router.post("/admin/config/undo", response_class=HTMLResponse, include_in_schema=False)
async def config_undo(
    request: Request,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    """撤销上一次保存（加固 D：改坏了 10 秒能回）。"""
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked

    form = await request.form()
    section = str(form.get("section") or "").strip()
    if section not in config_service.UNDOABLE_SECTIONS:
        return _redirect_with_error(request, "system", "这个页面不支持一键撤销")

    if str(form.get("confirm") or "") != "1":
        return _redirect_with_error(request, section, "撤销需要二次确认：请重新点一次并确认")

    settings = config_service.disk_settings(settings)
    try:
        outcome = await config_service.restore_last(
            services.session,
            settings=settings,
            section=section,
            ip=_client_ip(request),
        )
    except config_service.ConflictError:
        return _redirect_with_error(
            request,
            section,
            "撤销失败：上次保存之后 .env 又被改过（手工编辑或另一次保存），"
            "这时候拿备份覆盖会把那些改动一起丢掉。要回退请手工从 var/backup/env/ 取备份。",
        )
    except (config_service.SectionError, ConfigError) as exc:
        return _redirect_with_error(request, section, f"撤销失败：{exc}")
    except OSError as exc:
        logger.error("admin.undo_write_failed", extra={"error": str(exc), "section": section})
        return _redirect_with_error(request, section, f"写回 .env 失败：{exc}")

    new_container = await reload_container()
    await config_state.record_loaded(new_container)
    await config_service.write_audit(
        services.session,
        section=section,
        action="undo",
        keys=outcome.keys,
        reason=str(form.get("reason") or "").strip() or "一键撤销上次保存",
        detail=(
            f"撤销了「{outcome.original_reason or '上次保存'}」这次改动，"
            f"从备份 {outcome.restored_from.name} 恢复"
        ),
        before_rev=outcome.before_rev,
        after_rev=outcome.after_rev,
    )
    logger.info(
        "admin.config_undone",
        extra={"section": section, "from": str(outcome.restored_from)},
    )
    return RedirectResponse(f"/admin/{section}?undone=1", status_code=303)


def _guard(request: Request, settings: Settings) -> Response | None:
    if not auth.is_configured(settings):
        return _render(request, "setup_required.html", page="login")
    if not _logged_in(request, settings):
        return RedirectResponse("/admin/login", status_code=303)
    return None


# --------------------------------------------------------------------------- #
# 大模型配置 /admin/models
# --------------------------------------------------------------------------- #
def _model_rows(settings: Settings) -> tuple[list[dict[str, object]], str]:
    items, error = config_admin.raw_providers(settings)
    rows: list[dict[str, object]] = []
    for index, item in enumerate(items, start=1):
        rows.append(
            {
                "name": item.name,
                "model": item.model,
                "api_base": item.api_base,
                "key_mask": config_admin.mask_secret(item.api_key),
                "has_key": bool((item.api_key or "").strip()),
                "disable_thinking": item.disable_thinking,
                "enabled": item.enabled,
                "priority": item.priority or index,
            }
        )
    return rows, error


async def _render_models(
    request: Request,
    settings: Settings,
    *,
    rows: list[dict[str, object]] | None = None,
    mode: str = "",
    error: str = "",
    saved: bool = False,
    undone: bool = False,
    preview: list[str] | None = None,
    token: str = "",
    reason: str = "",
    typed_key: bool = False,
    services: Services | None = None,
) -> HTMLResponse:
    container = get_container()
    if rows is None:
        rows, parse_error = _model_rows(settings)
        error = error or parse_error
    undo: dict[str, object] = {}
    audits: list[dict[str, object]] = []
    if services is not None and not token:
        undo = await _undo_state(services, settings, "models")
        audits = await _recent_changes(services)
    return _render(
        request,
        "models.html",
        page="models",
        settings=settings,
        rows=rows,
        mode=mode or settings.llm_mode,
        modes=config_validate.MODE_LABELS,
        status=await _status_strip(container),
        error=error,
        saved=saved,
        undone=undone,
        undo=undo,
        audits=audits,
        preview=preview or [],
        pending_token=token,
        reason=reason,
        typed_key=typed_key,
    )


def _row_views(items: list[ProviderItem], typed: set[int] | None = None) -> list[dict[str, object]]:
    """提交值 → 渲染行。**新填的 Key 不回显**（只在服务端内存里存在过）。"""
    out: list[dict[str, object]] = []
    for index, item in enumerate(items, start=1):
        fresh = bool(typed and index in typed)
        out.append(
            {
                "name": item.name,
                "model": item.model,
                "api_base": item.api_base,
                # 新填的 Key 不显示（连掩码都不显示），避免把用户刚粘贴的密钥留在 HTML 里
                "key_mask": "" if fresh else config_admin.mask_secret(item.api_key),
                "has_key": bool((item.api_key or "").strip()),
                "typed_key": fresh,
                "disable_thinking": item.disable_thinking,
                "enabled": item.enabled,
                "priority": item.priority or index,
            }
        )
    return out


def _parse_provider_rows(form: object, settings: Settings) -> list[ProviderItem]:
    """把表单里的多列数组拼回供应商行。空行（点了加号没填）直接跳过。"""
    names = form.getlist("name")
    models = form.getlist("model")
    bases = form.getlist("api_base")
    keys = form.getlist("api_key")
    priorities = form.getlist("priority")
    total = max(len(names), len(models), len(bases), len(keys), len(priorities))

    items: list[ProviderItem] = []
    for index in range(total):
        name = str(names[index]) if index < len(names) else ""
        model = str(models[index]) if index < len(models) else ""
        if not model.strip() and not name.strip():
            continue  # 整行空着 = 用户加了一行还没填
        base = str(bases[index]) if index < len(bases) else ""
        key = str(keys[index]) if index < len(keys) else ""
        raw_priority = str(priorities[index]) if index < len(priorities) else ""
        try:
            priority = int(raw_priority) if raw_priority.strip() else 0
        except ValueError:
            priority = 0
        enabled_values = form.getlist(f"enabled_{index}")
        enabled = enabled_values[-1].strip().lower() == "true" if enabled_values else True
        items.append(
            ProviderItem(
                name=name,
                model=model,
                api_base=base,
                api_key=key,
                disable_thinking=form.get(f"think_{index}") is not None,
                enabled=enabled,
                priority=priority,
            )
        )
    return items


@router.get("/admin/models", response_class=HTMLResponse, include_in_schema=False)
async def models_page(
    request: Request,
    saved: str = "",
    undone: str = "",
    error: str = "",
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked
    # 页面显示与差异计算都以磁盘为准：外部手改过 .env 时，内存里那份是旧的
    return await _render_models(
        request,
        config_service.disk_settings(settings),
        saved=saved == "1",
        undone=undone == "1",
        error=error,
        services=services,
    )


@router.post("/admin/models", response_class=HTMLResponse, include_in_schema=False)
async def models_save(
    request: Request,
    background: BackgroundTasks,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked

    settings = config_service.disk_settings(settings)
    applied = await _apply_pending(request, settings, services, background, section="models")
    if applied is not None:
        return applied

    form = await request.form()
    mode = str(form.get("llm_mode") or settings.llm_mode).strip()
    reason = str(form.get("reason") or "")
    items = _parse_provider_rows(form, settings)
    # 提交时真正"新填"的 Key（不是原来的掩码）。回填之后就没法区分了，先记下标。
    typed = {
        index
        for index, item in enumerate(items, start=1)
        if item.api_key and not config_admin.is_masked(item.api_key)
    }

    async def _fail(message: str) -> HTMLResponse:
        return await _render_models(
            request,
            settings,
            rows=_row_views(items, typed),
            mode=mode,
            error=message,
            reason=reason,
            typed_key=bool(typed),
            services=services,
        )

    try:
        # 未改动的 Key 传回来是掩码：按 model+base 找回原值（含停用行）
        existing = [
            {"model": p.model, "api_base": p.api_base, "api_key": p.api_key}
            for p in config_admin.raw_providers(settings)[0]
        ]
        config_admin.backfill_keys(items, existing)
        cleaned = config_admin.validate_providers(items)
        config_validate.validate_reason(reason)
    except (ConfigError, config_validate.FieldError) as exc:
        return await _fail(str(exc))

    updates = {
        "LLM_PROVIDERS": config_admin.providers_to_env(cleaned) if cleaned else "",
        "LLM_MODE": mode,
    }
    changes = config_service.preview("models", updates, settings)
    if not changes:
        return await _fail("配置没有变化，不需要保存。")

    token = config_service.PENDING.put(
        config_service.PendingChange(
            section="models",
            updates=updates,
            reason=reason.strip(),
            base_rev=config_service.section_rev(settings),
            actor="admin",
            ip=_client_ip(request),
        )
    )
    return await _render_models(
        request,
        settings,
        # 确认页不渲染表格：供应商行里可能有刚填的 Key，没必要再回一次浏览器
        rows=[],
        mode=mode,
        preview=changes,
        token=token,
        reason=reason,
    )


# --------------------------------------------------------------------------- #
# 系统参数 /admin/system
# --------------------------------------------------------------------------- #
async def _render_system(
    request: Request,
    settings: Settings,
    *,
    error: str = "",
    saved: bool = False,
    undone: bool = False,
    preview: list[str] | None = None,
    token: str = "",
    reason: str = "",
    values: dict[str, str] | None = None,
    services: Services | None = None,
) -> HTMLResponse:
    fields = config_validate.view("system", settings)
    if values:
        # 提交失败时把用户填的值留在页面上，别让人重填
        for item in fields:
            if item["key"] in values:
                item["submitted"] = values[item["key"]]
    undo: dict[str, object] = {}
    audits: list[dict[str, object]] = []
    if services is not None and not token:
        undo = await _undo_state(services, settings, "system")
        audits = await _recent_changes(services)
    return _render(
        request,
        "system.html",
        page="system",
        settings=settings,
        fields=fields,
        status=await _status_strip(get_container()),
        error=error,
        saved=saved,
        undone=undone,
        undo=undo,
        audits=audits,
        preview=preview or [],
        pending_token=token,
        reason=reason,
    )


@router.get("/admin/system", response_class=HTMLResponse, include_in_schema=False)
async def system_page(
    request: Request,
    saved: str = "",
    undone: str = "",
    error: str = "",
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked
    # 同 models 页：显示与差异都以磁盘上的当前值为准
    return await _render_system(
        request,
        config_service.disk_settings(settings),
        saved=saved == "1",
        undone=undone == "1",
        error=error,
        services=services,
    )


@router.post("/admin/system", response_class=HTMLResponse, include_in_schema=False)
async def system_save(
    request: Request,
    background: BackgroundTasks,
    settings: Settings = Depends(get_settings_dep),
    services: Services = Depends(get_services),
) -> Response:
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked

    settings = config_service.disk_settings(settings)
    applied = await _apply_pending(request, settings, services, background, section="system")
    if applied is not None:
        return applied

    form = await request.form()
    reason = str(form.get("reason") or "")
    updates, errors, missing_ack = config_validate.collect("system", form, settings)

    if errors:
        return await _render_system(
            request,
            settings,
            error="；".join(errors[:3]),
            reason=reason,
            values=updates,
            services=services,
        )
    if missing_ack:
        return await _render_system(
            request,
            settings,
            error="以下改动会直接影响对外行为，请勾选「我知道后果」：" + "、".join(missing_ack),
            reason=reason,
            values=updates,
            services=services,
        )

    try:
        config_validate.validate_reason(reason)
    except config_validate.FieldError as exc:
        return await _render_system(
            request, settings, error=str(exc), reason=reason, values=updates, services=services
        )

    changes = config_service.preview("system", updates, settings)
    if not changes:
        return await _render_system(
            request,
            settings,
            error="配置没有变化，不需要保存。",
            reason=reason,
            values=updates,
            services=services,
        )

    token = config_service.PENDING.put(
        config_service.PendingChange(
            section="system",
            updates=updates,
            reason=reason.strip(),
            base_rev=config_service.section_rev(settings),
            actor="admin",
            ip=_client_ip(request),
        )
    )
    return await _render_system(
        request, settings, preview=changes, token=token, reason=reason, values=updates
    )


# --------------------------------------------------------------------------- #
# 旧路径：模型页搬到 /admin/models，老书签别 404
# --------------------------------------------------------------------------- #
@router.get("/admin/llm", include_in_schema=False)
async def legacy_llm_page() -> Response:
    return RedirectResponse("/admin/models", status_code=302)


@router.post("/admin/llm", response_class=HTMLResponse, include_in_schema=False)
async def legacy_llm_save(
    request: Request, settings: Settings = Depends(get_settings_dep)
) -> Response:
    """**兼容入口，不在导航里**：给旧书签和第三方脚本用。

    为什么不直接删：仓库里有一组既有测试与外部脚本按这个路径提交。它走的是同一套
    ``config_admin`` 校验与写盘，只是没有预演和审计——所以页面已经不再指向它，
    P2 统一后移除。
    """
    blocked = _guard(request, settings)
    if blocked is not None:
        return blocked

    form = await request.form()
    names = form.getlist("name")
    models = form.getlist("model")
    bases = form.getlist("api_base")
    keys = form.getlist("api_key")
    mode = str(form.get("llm_mode") or settings.llm_mode)

    items: list[ProviderItem] = []
    for index, model in enumerate(models):
        if not str(model).strip() and not str(names[index] if index < len(names) else "").strip():
            continue
        items.append(
            ProviderItem(
                name=str(names[index]) if index < len(names) else "",
                model=str(model),
                api_base=str(bases[index]) if index < len(bases) else "",
                api_key=str(keys[index]) if index < len(keys) else "",
                disable_thinking=form.get(f"think_{index}") is not None,
            )
        )

    def _fail(message: str) -> HTMLResponse:
        return _render(
            request,
            "llm.html",
            page="models",
            settings=settings,
            items=config_admin.list_providers(settings.llm_provider_chain),
            modes=_MODE_LABELS,
            saved=False,
            error=message,
        )

    if mode not in _MODE_LABELS:
        return _fail("模型模式只能是 auto / live / off / local")

    try:
        existing = [
            {"model": p.model, "api_base": p.api_base, "api_key": p.api_key}
            for p in config_admin.raw_providers(settings)[0]
        ]
        config_admin.backfill_keys(items, existing)
        cleaned = config_admin.validate_providers(items)
    except ConfigError as exc:
        return _fail(str(exc))

    try:
        config_admin.write_env(
            {
                "LLM_PROVIDERS": config_admin.providers_to_env(cleaned) if cleaned else "",
                "LLM_MODE": mode,
            }
        )
    except OSError as exc:
        logger.error("admin.llm_write_failed", extra={"error": str(exc)})
        return _fail(f"写入 .env 失败：{exc}")

    await reload_container()
    return RedirectResponse("/admin/llm?saved=1", status_code=303)


__all__ = ["router", "templates"]