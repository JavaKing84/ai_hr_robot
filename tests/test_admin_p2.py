"""P2：部门页（生效群 / 三态授权 / 解绑）、连接页（Tab 与主平台）、撤销与最近变更。

这些用例盯的都是"页面上看起来没问题、实际会出事"的地方：

- 群号和解绑状态来自数据库，不是配置——写错地方就是又一次「保存成功但不生效」；
- 解绑是危险操作，**服务端**必须自己再要一次确认，不能只靠前端弹窗；
- 换主管会真的改到在流程里的简历，所以保存后必须说清影响了谁；
- 「撤销上次保存」只能在上次保存之后再没人改过时才允许，否则等于吞掉别人的改动。
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from sqlalchemy import select

from model.candidate import Candidate, CandidateStatus
from model.event import Event
from model.supervisor import Supervisor
from model.supervisor_binding import SupervisorBinding
from service import config_admin

TOKEN_RE = re.compile(r'name="pending_token" value="([^"]+)"')


@pytest.fixture
def draft_dir(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """草稿写到临时目录。

    不隔离的话会写进 ``tests/fixtures/departments.d/``：一次「把技术部主管改成李四」
    就会污染整个测试会话，别的用例还在断言"张伟"。
    """
    target = tmp_path / "drafts"
    monkeypatch.setattr(config_admin, "default_draft_dir", lambda *_a, **_k: target)
    return target


async def _supervisor_of(container, department: str) -> Supervisor:
    async with container.session_factory() as session:
        row = (
            await session.execute(
                select(Supervisor).where(Supervisor.department == department).limit(1)
            )
        ).scalars().first()
    assert row is not None, f"夹具应已按 positions.test.yaml 建出「{department}」的主管"
    return row


async def _bind(container, department: str, *, chat_id: str = "oc_tech_group_0001") -> int:
    """造一条「主管已绑定」的数据：绑定表 + legacy 投影字段都写上。"""
    async with container.session_factory() as session:
        row = (
            await session.execute(
                select(Supervisor).where(Supervisor.department == department).limit(1)
            )
        ).scalars().first()
        assert row is not None
        session.add(
            SupervisorBinding(
                supervisor_id=row.id,
                channel="feishu",
                external_user_id=f"ou_bound_{row.id}",
                chat_id=chat_id,
            )
        )
        row.bound_open_id = f"ou_bound_{row.id}"
        row.chat_id = chat_id
        await session.commit()
        return row.id


async def _one_candidate(container, department: str, status: str) -> None:
    async with container.session_factory() as session:
        session.add(
            Candidate(
                name="张三",
                department=department,
                position_code="",
                status=status,
            )
        )
        await session.commit()


# --------------------------------------------------------------------------- #
# 部门页
# --------------------------------------------------------------------------- #
async def test_org_page_shows_group_and_binding_state(config_console, container) -> None:
    await _bind(container, "技术部", chat_id="oc_tech_group_0001")

    response = await config_console.get("/admin/org")
    assert response.status_code == 200
    body = response.text
    assert "当前生效群" in body and "oc_tech_group_0001" in body
    assert "岗位数" in body
    assert "已同意" in body, "有绑定记录就该显示「已同意」"
    assert "在流程里的简历" in body


async def test_org_page_warns_when_supervisor_not_bound(config_console, container) -> None:
    """一个部门都没绑：页面上必须明说「简历包不会派出」，而不是留空让人猜。"""
    response = await config_console.get("/admin/org")
    body = response.text
    assert "未绑定" in body
    assert "简历包不会派出" in body


async def test_org_page_shows_pending_binding_state(config_console, container) -> None:
    """主管申请了、HR 还没批 → 显示「待 HR 审批」。"""
    row = await _supervisor_of(container, "产品部")
    async with container.session_factory() as session:
        session.add(
            Event(
                action="supervisor.bind_requested",
                actor="supervisor",
                object_type="supervisor",
                object_id=row.id,
                detail={"code": row.code or "产品部", "department": "产品部"},
            )
        )
        await session.commit()

    body = (await config_console.get("/admin/org")).text
    assert "待 HR 审批" in body


async def test_unbind_requires_second_confirm(config_console, container) -> None:
    """服务端自己再要一次 confirm：前端弹窗拦不住脚本。"""
    supervisor_id = await _bind(container, "技术部")

    response = await config_console.post(
        "/admin/org/unbind", data={"dept": "技术部"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]

    async with container.session_factory() as session:
        binding = (
            await session.execute(
                select(SupervisorBinding).where(SupervisorBinding.supervisor_id == supervisor_id)
            )
        ).scalars().first()
    assert binding is not None, "没确认就不许解绑"


async def test_unbind_removes_binding_and_keeps_event(config_console, container) -> None:
    supervisor_id = await _bind(container, "技术部", chat_id="oc_tech_group_0001")

    response = await config_console.post(
        "/admin/org/unbind",
        data={"dept": "技术部", "confirm": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/org?unbound=1"

    async with container.session_factory() as session:
        binding = (
            await session.execute(
                select(SupervisorBinding).where(SupervisorBinding.supervisor_id == supervisor_id)
            )
        ).scalars().first()
        events = (
            await session.execute(
                select(Event).where(Event.action == "supervisor.unbound")
            )
        ).scalars().all()
        supervisor = await session.get(Supervisor, supervisor_id)

    assert binding is None
    assert supervisor is not None and not (supervisor.bound_open_id or "")
    assert supervisor.chat_id == ""
    assert len(events) == 1, "解绑要留痕"


async def test_org_save_reports_impact_on_in_flight_candidates(
    config_console, container, draft_dir
) -> None:
    """换主管 + 该部门有在流程里的简历 → 保存后必须点名说清影响了几份。"""
    await _one_candidate(container, "技术部", CandidateStatus.DISPATCHED)

    response = await config_console.post(
        "/admin/org",
        data={
            "dept": ["技术部"],
            "sup_name": ["李四"],
            "sup_title": ["李总"],
            "sup_email": ["lisi@xingye-test.com"],
            "sup_open_id": [""],
            "reason": "技术部主管换人",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/org?saved=1"

    body = (await config_console.get("/admin/org")).text
    assert "上次保存的影响" in body
    assert "1 份还在流程里的简历" in body
    assert "李四" in body


# --------------------------------------------------------------------------- #
# 连接页
# --------------------------------------------------------------------------- #
async def test_conn_page_has_tabs_and_platform_radios(config_console) -> None:
    body = (await config_console.get("/admin/conn")).text
    assert 'data-tab="feishu"' in body and 'data-tab="dingtalk"' in body
    assert 'data-pane="feishu"' in body and 'data-pane="dingtalk"' in body
    assert 'type="radio" name="IM_CHANNEL"' in body
    # 字段名不能变：老表单和老接口都按这些键写 .env
    assert 'name="FEISHU_APP_ID"' in body and 'name="DINGTALK_APP_KEY"' in body


async def test_conn_switch_channel_writes_env(config_console, container, config_env: Path) -> None:
    container.settings.allow_im_channel_switch = True

    response = await config_console.post(
        "/admin/conn",
        data={"IM_CHANNEL": "dingtalk"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/conn?saved=1"
    assert "IM_CHANNEL=dingtalk" in config_env.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 撤销与最近变更
# --------------------------------------------------------------------------- #
async def _save_followup(config_console, minutes: str, reason: str = "把跟进间隔调稀一点") -> None:
    """走完两步保存：预演拿令牌 → 确认落盘。"""
    form = {
        "FOLLOWUP_POLL_MINUTES": minutes,
        "reason": reason,
    }
    preview = await config_console.post("/admin/system", data=form)
    assert preview.status_code == 200
    found = TOKEN_RE.search(preview.text)
    assert found, "确认页里没有 pending_token"
    confirmed = await config_console.post(
        "/admin/system", data={"pending_token": found.group(1)}, follow_redirects=False
    )
    assert confirmed.status_code == 303


async def test_undo_restores_last_save(config_console, container, config_env: Path) -> None:
    await _save_followup(config_console, "11")
    assert "FOLLOWUP_POLL_MINUTES=11" in config_env.read_text(encoding="utf-8")
    assert (await config_console.get("/admin/system")).text.count("撤销上次保存") >= 1

    response = await config_console.post(
        "/admin/config/undo",
        data={"section": "system", "confirm": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/system?undone=1"

    text = config_env.read_text(encoding="utf-8")
    assert "FOLLOWUP_POLL_MINUTES=5" in text, "应该恢复成保存前的那份"
    assert "FOLLOWUP_POLL_MINUTES=11" not in text
    assert (await _live_minutes()).__str__() == "5"


async def _live_minutes() -> int:
    from core.deps import get_container

    return int(get_container().settings.followup_poll_minutes)


async def test_undo_leaves_its_own_audit(config_console, container) -> None:
    await _save_followup(config_console, "13")
    await config_console.post(
        "/admin/config/undo",
        data={"section": "system", "confirm": "1"},
        follow_redirects=False,
    )
    from service import config_service

    async with container.session_factory() as session:
        rows = await config_service.recent_audits(session, limit=5, section="system")
    actions = [row.action for row in rows]
    assert actions[0] == "undo", "撤销本身也要记一条，否则以后查不出是谁撤的"
    assert "save" in actions


async def test_undo_refused_when_config_changed_after_save(
    config_console, container, config_env: Path
) -> None:
    await _save_followup(config_console, "17")
    # 模拟「保存之后又有人手改了 .env」：rev 变了，撤销会把这次改动一起吞掉
    config_env.write_text(
        config_env.read_text(encoding="utf-8") + "\nOUTBOUND_MAX_RETRY=9\n", encoding="utf-8"
    )

    response = await config_console.post(
        "/admin/config/undo",
        data={"section": "system", "confirm": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    text = config_env.read_text(encoding="utf-8")
    assert "OUTBOUND_MAX_RETRY=9" in text, "拒绝撤销时文件一个字都不该动"


async def test_undo_requires_confirm(config_console, config_env: Path) -> None:
    await _save_followup(config_console, "19")
    before = config_env.read_text(encoding="utf-8")

    response = await config_console.post(
        "/admin/config/undo", data={"section": "system"}, follow_redirects=False
    )
    assert response.status_code == 303
    assert "error=" in response.headers["location"]
    assert config_env.read_text(encoding="utf-8") == before


async def test_recent_changes_are_rendered(config_console) -> None:
    await _save_followup(config_console, "21", reason="临时改成二十一分钟")
    body = (await config_console.get("/admin/system")).text
    assert "次变更" in body
    assert "FOLLOWUP_POLL_MINUTES" in body
    assert "临时改成二十一分钟" in body


# --------------------------------------------------------------------------- #
# 拆页后的独立入口：/admin/im 与 /admin/email
# --------------------------------------------------------------------------- #
#: 邮箱那几栏的字段名。拆页之后最怕的事是「在 IM 页点保存，把邮箱洗掉了」，
#: 所以下面除了看渲染，还要盯 `.env` 里另一块有没有被顺手清空。
MAIL_KEYS = ("MAIL_MODE", "HR_MAILBOX", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD")
IM_KEYS = ("IM_CHANNEL", "FEISHU_APP_ID", "DINGTALK_APP_KEY")


async def test_im_page_shows_only_im_block(config_console) -> None:
    body = (await config_console.get("/admin/im")).text
    for key in IM_KEYS:
        assert f'name="{key}"' in body
    for key in MAIL_KEYS:
        assert f'name="{key}"' not in body, f"IM 页不该出现邮箱字段 {key}"
    assert "主通知平台" in body
    # 表单提交到自己的路径，不是合并页
    assert 'action="/admin/im"' in body


async def test_email_page_shows_only_mail_block(config_console) -> None:
    body = (await config_console.get("/admin/email")).text
    for key in MAIL_KEYS:
        assert f'name="{key}"' in body
    for key in IM_KEYS:
        assert f'name="{key}"' not in body, f"邮箱页不该出现 IM 字段 {key}"
    assert 'action="/admin/email"' in body


async def test_im_save_does_not_touch_mail_keys(config_console, container, config_env: Path) -> None:
    """拆页的高危点：只提交了 IM 那几项，邮箱那几行必须原样留着。"""
    config_env.write_text(
        config_env.read_text(encoding="utf-8")
        + "\nMAIL_MODE=mock\nHR_MAILBOX=hr@xingye-test.com\n",
        encoding="utf-8",
    )

    response = await config_console.post(
        "/admin/im",
        data={"FEISHU_APP_ID": "cli_changed_on_im_page"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/im?saved=1"

    text = config_env.read_text(encoding="utf-8")
    assert "FEISHU_APP_ID=cli_changed_on_im_page" in text
    assert "HR_MAILBOX=hr@xingye-test.com" in text, "邮箱被 IM 页的保存洗掉了"
    assert "MAIL_MODE=mock" in text


async def test_email_save_does_not_touch_im_keys(config_console, container, config_env: Path) -> None:
    config_env.write_text(
        config_env.read_text(encoding="utf-8") + "\nFEISHU_CHAT_ID=oc_keep_me\n", encoding="utf-8"
    )

    response = await config_console.post(
        "/admin/email",
        data={"HR_MAILBOX": "hr2@xingye-test.com"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/email?saved=1"

    text = config_env.read_text(encoding="utf-8")
    assert "HR_MAILBOX=hr2@xingye-test.com" in text
    assert "FEISHU_CHAT_ID=oc_keep_me" in text, "IM 配置被邮箱页的保存洗掉了"


async def test_conn_page_still_shows_both_blocks(config_console) -> None:
    """``/admin/conn`` 是兼容入口：老书签、老表单还要能一次改完两块。"""
    body = (await config_console.get("/admin/conn")).text
    assert 'name="IM_CHANNEL"' in body
    assert 'name="HR_MAILBOX"' in body
    assert 'action="/admin/conn"' in body


async def test_sidebar_has_split_entries(config_console) -> None:
    body = (await config_console.get("/admin/im")).text
    assert 'href="/admin/im"' in body and 'href="/admin/email"' in body
    assert "即时消息" in body and "邮箱" in body and "系统体检" in body
    # 总览页改名后不能还挂着「总览」这个旧标题
    assert ">总览<" not in body


async def test_health_page_is_system_check(config_console) -> None:
    """``/admin`` 不再是"总览"，而是系统体检页：要有体检清单，也要有状态带。"""
    body = (await config_console.get("/admin")).text
    assert "系统体检" in body
    assert "体检清单" in body
    assert 'class="statusbar"' in body


# --------------------------------------------------------------------------- #
# 拆页后的独立入口：/admin/im 与 /admin/email
# --------------------------------------------------------------------------- #
#: 邮箱那几栏的字段名。拆页之后最怕的事是「在 IM 页点保存，把邮箱洗掉了」，
#: 所以下面除了看渲染，还要盯 `.env` 里另一块有没有被顺手清空。
MAIL_KEYS = ("MAIL_MODE", "HR_MAILBOX", "SMTP_HOST", "SMTP_PORT", "SMTP_USER", "SMTP_PASSWORD")
IM_KEYS = ("IM_CHANNEL", "FEISHU_APP_ID", "DINGTALK_APP_KEY")


async def test_im_page_shows_only_im_block(config_console) -> None:
    body = (await config_console.get("/admin/im")).text
    for key in IM_KEYS:
        assert f'name="{key}"' in body
    for key in MAIL_KEYS:
        assert f'name="{key}"' not in body, f"IM 页不该出现邮箱字段 {key}"
    assert "主通知平台" in body
    # 表单提交到自己的路径，不是合并页
    assert 'action="/admin/im"' in body


async def test_email_page_shows_only_mail_block(config_console) -> None:
    body = (await config_console.get("/admin/email")).text
    for key in MAIL_KEYS:
        assert f'name="{key}"' in body
    for key in IM_KEYS:
        assert f'name="{key}"' not in body, f"邮箱页不该出现 IM 字段 {key}"
    assert 'action="/admin/email"' in body


async def test_im_save_does_not_touch_mail_keys(config_console, container, config_env: Path) -> None:
    """拆页的高危点：只提交了 IM 那几项，邮箱那几行必须原样留着。"""
    config_env.write_text(
        config_env.read_text(encoding="utf-8")
        + "\nMAIL_MODE=mock\nHR_MAILBOX=hr@xingye-test.com\n",
        encoding="utf-8",
    )

    response = await config_console.post(
        "/admin/im",
        data={"FEISHU_APP_ID": "cli_changed_on_im_page"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/im?saved=1"

    text = config_env.read_text(encoding="utf-8")
    assert "FEISHU_APP_ID=cli_changed_on_im_page" in text
    assert "HR_MAILBOX=hr@xingye-test.com" in text, "邮箱被 IM 页的保存洗掉了"
    assert "MAIL_MODE=mock" in text


async def test_email_save_does_not_touch_im_keys(config_console, container, config_env: Path) -> None:
    config_env.write_text(
        config_env.read_text(encoding="utf-8") + "\nFEISHU_CHAT_ID=oc_keep_me\n", encoding="utf-8"
    )

    response = await config_console.post(
        "/admin/email",
        data={"HR_MAILBOX": "hr2@xingye-test.com"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/email?saved=1"

    text = config_env.read_text(encoding="utf-8")
    assert "HR_MAILBOX=hr2@xingye-test.com" in text
    assert "FEISHU_CHAT_ID=oc_keep_me" in text, "IM 配置被邮箱页的保存洗掉了"


async def test_conn_page_still_shows_both_blocks(config_console) -> None:
    """``/admin/conn`` 是兼容入口：老书签、老表单还要能一次改完两块。"""
    body = (await config_console.get("/admin/conn")).text
    assert 'name="IM_CHANNEL"' in body
    assert 'name="HR_MAILBOX"' in body
    assert 'action="/admin/conn"' in body


async def test_sidebar_has_split_entries(config_console) -> None:
    body = (await config_console.get("/admin/im")).text
    assert 'href="/admin/im"' in body and 'href="/admin/email"' in body
    assert "即时消息" in body and "邮箱" in body and "系统体检" in body
    # 总览页改名后不能还挂着「总览」这个旧标题
    assert ">总览<" not in body


async def test_health_page_is_system_check(config_console) -> None:
    """``/admin`` 不再是"总览"，而是系统体检页：要有体检清单，也要有状态带。"""
    body = (await config_console.get("/admin")).text
    assert "系统体检" in body
    assert "体检清单" in body
    assert 'class="statusbar"' in body


async def test_undo_works_when_other_config_files_changed(
    config_console, container, config_env: Path, monkeypatch, tmp_path: Path
) -> None:
    """改了部门草稿不该妨碍撤销系统参数。

    修复前：撤销用「全量摘要」比对，草稿一变就判成"配置被改过" → 拒绝。
    可撤销只回滚 .env，那本草稿根本不会被碰到。这一条钉住修复后的行为。
    """
    from service import config_state

    extra = tmp_path / "positions.yaml"
    extra.write_text("departments: []\n", encoding="utf-8")
    monkeypatch.setattr(config_state, "config_paths", lambda _s: [config_env, extra])

    await _save_followup(config_console, "23")
    extra.write_text("departments:/n  - name: 技术部\n", encoding="utf-8")

    response = await config_console.post(
        "/admin/config/undo",
        data={"section": "system", "confirm": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/system?undone=1"
    assert "FOLLOWUP_POLL_MINUTES=5" in config_env.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 状态带的「最差」口径
# --------------------------------------------------------------------------- #
def test_worst_ignores_info_checks() -> None:
    """``info`` 是说明，不该压过真正的结论。

    线上抓到过的现象：``IM_CHANNEL=dingtalk`` 且凭证齐全，状态带却显示
    「飞书/钉钉 未配置」，而同页体检清单里「钉钉凭证 正常」。原因是
    「IM 渠道（info）」被当成了最差项，``info`` 又排在 ``ok`` 之上。
    """
    from service.config_doctor import Check
    from web.routes import _worst

    ok_case = [
        Check("im", "IM 渠道", "info", "钉钉（IM_CHANNEL=dingtalk）"),
        Check("im_cred", "钉钉凭证", "ok", "Client ID：ding***，Secret 已填"),
    ]
    level, detail = _worst(ok_case, ("im", "im_cred", "im_chat"))
    assert level == "ok", f"说明项把好状态压成了 {level}"
    assert "Secret 已填" in detail

    # 真出了问题还是要报出来
    bad_case = [
        Check("im", "IM 渠道", "info", "钉钉（IM_CHANNEL=dingtalk）"),
        Check("im_cred", "钉钉凭证", "fail", "Client ID 或 Secret 为空"),
    ]
    assert _worst(bad_case, ("im", "im_cred"))[0] == "fail"

    # 只有说明项时退回 info（页面显示「待确认」），不能凭空说正常
    only_info = [Check("mail_mode", "邮件模式", "info", "live")]
    assert _worst(only_info, ("mail_mode",))[0] == "info"


async def test_every_console_page_has_status_strip(config_console) -> None:
    """状态带是「每页顶部都有」的约定。

    拆页那次 `/admin/im`、`/admin/email`、`/admin/conn` 漏了：它们的渲染函数
    当时是同步的，拿不到 ``_status_strip`` 的结果，于是三页顶部空空。
    这条把七个页面一起钉住。
    """
    for url in (
        "/admin",
        "/admin/models",
        "/admin/system",
        "/admin/org",
        "/admin/im",
        "/admin/email",
        "/admin/conn",
    ):
        body = (await config_console.get(url)).text
        assert 'class="statusbar"' in body, f"{url} 顶部没有状态带"
        assert "已生效" in body or "生效状态未知" in body or "重启后生效" in body, (
            f"{url} 状态带里没有生效徽标"
        )


# --------------------------------------------------------------------------- #
# 部门页：表格 + 右侧抽屉（2026-12-10 放弃卡片流）
# --------------------------------------------------------------------------- #
async def test_org_page_is_a_table_with_drawers(config_console, container) -> None:
    """主页面只留一张表；每个部门一个抽屉，抽屉默认不展开。

    卡片流被否掉的原因是「部门一多就没法管」：一屏放不下两张卡，横向扫视也
    没有列对齐。这条用例把结构钉住——表头在、卡片容器不在、抽屉数=部门数。
    """
    await _bind(container, "技术部", chat_id="oc_tech_group_0001")
    body = (await config_console.get("/admin/org")).text

    for head in ("部门名称", "主管姓名", "联系方式", "授权状态", "当前生效群", "在招岗位", "操作"):
        assert head in body, f"表格缺列：{head}"
    assert "编辑配置" in body and "解绑主管" in body
    assert 'class="grid2"' not in body, "卡片流容器不该再出现"

    departments = [d.name for d in container.company_config.departments]
    assert body.count('class="drawer"') == len(departments), "一个部门应该正好一个抽屉"
    # 抽屉默认是收起的：不带上 dept 参数时不能有自动展开的（脚本里出现过不算，
    # 只数真正的属性写法）
    assert not re.search(r"data-autoopen[\s>]", body)

    # 草稿提示条要在页面上说清楚「只写草稿、不碰 positions.yaml」
    assert "只会保存为草稿" in body
    assert "不会影响正在运行的生产配置" in body


async def test_org_drawer_opens_from_query(config_console, container) -> None:
    """``?dept=技术部`` 直接把该部门的抽屉打开——保存/解绑之后靠它停回原处。"""
    body = (await config_console.get("/admin/org?dept=技术部")).text
    assert len(re.findall(r"data-autoopen[\s>]", body)) == 1
    assert "技术部 - 配置主管" in body
    # 右栏只读区
    assert "连接与授权" in body
    assert "换群只能" in body
    # 左栏那段静文案是防呆的核心：ID 填错比留空更麻烦
    assert "主管 ID 不知道就先留空" in body
    assert "填错比留空更麻烦" in body


def test_org_row_marks_missing_supervisor_id() -> None:
    """主管 ID 空着 = 等他自己认领，表格和抽屉里都要标黄，不能看着像「配好了」。

    单独渲染模板：夹具里三个主管都预置了 open_id，走容器拼不出「空 ID」这个
    状态，而这条恰恰是最容易漏的防呆（留空是正常状态，不是配错了）。
    """
    from web.routes import templates

    row = {
        "name": "技术部",
        "code": "tech",
        "supervisor": {"name": "张伟", "title": "张总", "email": "", "feishu_open_id": ""},
        "positions": [{"code": "py", "title": "Python", "headcount": 1}],
        "chat_id": "",
        "chat_source": "无",
        "state": "unbound",
        "state_label": "未绑定",
        "bound_at": "",
        "channel": "feishu",
        "external_id": "",
        "in_flight": 0,
        "has_draft": False,
        "draft_file": "",
    }
    html = templates.get_template("org.html").render(
        request=None,
        page="org",
        rows=[row],
        focus="技术部",
        company={"name": "示例", "hr_name": "HR", "hr_title": "招聘"},
        mailbox={"address": "hr@xingye-test.com"},
        config_error="",
        saved=False,
        unbound=False,
        restored=False,
        impact=[],
        error="",
        status=None,
    )
    assert "ID 未填" in html
    assert html.count("留空待认领") == 2, "表格一行 + 抽屉里各一处"
    # 没绑群：表格里红字「未绑定」，抽屉右栏红块
    assert "简历包不会派出" in html


async def test_org_save_from_drawer_returns_to_same_drawer(
    config_console, container, draft_dir
) -> None:
    """抽屉里保存 → 回到同一个抽屉（不把人甩回列表顶部）。"""
    response = await config_console.post(
        "/admin/org",
        data={
            "dept": "产品部",
            "sup_name": "李娜",
            "sup_title": "李总",
            "sup_email": "lina@xingye-test.com",
            "sup_open_id": "",
            "drawer": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/org?saved=1&dept=%E4%BA%A7%E5%93%81%E9%83%A8"
    assert (draft_dir / "产品部-*.yaml") or list(draft_dir.glob("*.yaml"))

    body = (await config_console.get(response.headers["location"])).text
    assert "草稿生效中" in body, "有草稿的部门抽屉上要标出来"
    assert 'data-open' in body
    assert "草稿</span>" in body or ">草稿<" in body


async def test_org_page_marks_draft_rows(config_console, container, draft_dir) -> None:
    """表格里「这条吃的是草稿」要一眼看出来：草稿 tag + 「删除草稿」可用。"""
    config_admin.write_department_drafts(
        {"技术部": config_admin.SupervisorDraft(name="李四", email="lisi@xingye-test.com")},
        draft_dir=draft_dir,
    )
    body = (await config_console.get("/admin/org?dept=技术部")).text
    assert "tag draft" in body
    assert "草稿生效中" in body
    assert "disabled" not in body.split("草稿生效中", 1)[1][:2000], "有草稿时删除按钮要可用"


async def test_org_draft_delete_restores_native_config(
    config_console, container, draft_dir
) -> None:
    """删除草稿 = 回到 positions.yaml。文件要真删、要留审计、要重新加载。"""
    config_admin.write_department_drafts(
        {"技术部": config_admin.SupervisorDraft(name="李四")},
        draft_dir=draft_dir,
    )
    files = list(draft_dir.glob("*.yaml"))
    assert len(files) == 1

    response = await config_console.post(
        "/admin/org/draft/delete",
        data={"dept": "技术部", "confirm": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "restored=1" in response.headers["location"]
    assert not list(draft_dir.glob("*.yaml")), "草稿文件要真的删掉"

    from service import config_service

    async with container.session_factory() as session:
        rows = await config_service.recent_audits(session, limit=3, section="org")
    assert rows[0].action == "draft_delete"
    assert rows[0].keys == ["技术部"]

    body = (await config_console.get("/admin/org?restored=1")).text
    assert "恢复成" in body


async def test_org_draft_delete_requires_draft_and_confirm(
    config_console, container, draft_dir
) -> None:
    """两个防呆：没草稿不许删（那会让人以为「点了却没用」）；少 confirm 也不许删。"""
    no_draft = await config_console.post(
        "/admin/org/draft/delete",
        data={"dept": "技术部", "confirm": "1"},
        follow_redirects=False,
    )
    assert no_draft.status_code == 303
    assert "error=" in no_draft.headers["location"]
    assert "%E6%B2%A1%E6%9C%89" in no_draft.headers["location"], "要明说「没有草稿」"

    config_admin.write_department_drafts(
        {"技术部": config_admin.SupervisorDraft(name="李四")},
        draft_dir=draft_dir,
    )
    half = await config_console.post(
        "/admin/org/draft/delete", data={"dept": "技术部"}, follow_redirects=False
    )
    assert half.status_code == 303
    assert "error=" in half.headers["location"]
    assert list(draft_dir.glob("*.yaml")), "没确认就不能删"


async def test_org_departments_alias_serves_same_page(config_console) -> None:
    """``/admin/departments`` 与 ``/admin/org`` 是同一页：老书签和新叫法都得能开。"""
    body = (await config_console.get("/admin/departments")).text
    assert "部门名称" in body and "class=\"statusbar\"" in body


# --------------------------------------------------------------------------- #
# 部门页：表格 + 右侧抽屉（2026-12-10 放弃卡片流）
# --------------------------------------------------------------------------- #
async def test_org_page_is_a_table_with_drawers(config_console, container) -> None:
    """主页面只留一张表；每个部门一个抽屉，抽屉默认不展开。

    卡片流被否掉的原因是「部门一多就没法管」：一屏放不下两张卡，横向扫视也
    没有列对齐。这条用例把结构钉住——表头在、卡片容器不在、抽屉数=部门数。
    """
    await _bind(container, "技术部", chat_id="oc_tech_group_0001")
    body = (await config_console.get("/admin/org")).text

    for head in ("部门名称", "主管姓名", "联系方式", "授权状态", "当前生效群", "在招岗位", "操作"):
        assert head in body, f"表格缺列：{head}"
    assert "编辑配置" in body and "解绑主管" in body
    assert 'class="grid2"' not in body, "卡片流容器不该再出现"

    departments = [d.name for d in container.company_config.departments]
    assert body.count('class="drawer"') == len(departments), "一个部门应该正好一个抽屉"
    # 抽屉默认是收起的：不带上 dept 参数时不能有自动展开的（脚本里出现过不算，
    # 只数真正的属性写法）
    assert not re.search(r"data-autoopen[\s>]", body)

    # 草稿提示条要在页面上说清楚「只写草稿、不碰 positions.yaml」
    assert "只会保存为草稿" in body
    assert "不会影响正在运行的生产配置" in body


async def test_org_drawer_opens_from_query(config_console, container) -> None:
    """``?dept=技术部`` 直接把该部门的抽屉打开——保存/解绑之后靠它停回原处。"""
    body = (await config_console.get("/admin/org?dept=技术部")).text
    assert len(re.findall(r"data-autoopen[\s>]", body)) == 1
    assert "技术部 - 配置主管" in body
    # 右栏只读区
    assert "连接与授权" in body
    assert "换群只能" in body
    # 左栏那段静文案是防呆的核心：ID 填错比留空更麻烦
    assert "主管 ID 不知道就先留空" in body
    assert "填错比留空更麻烦" in body


def test_org_row_marks_missing_supervisor_id() -> None:
    """主管 ID 空着 = 等他自己认领，表格和抽屉里都要标黄，不能看着像「配好了」。

    单独渲染模板：夹具里三个主管都预置了 open_id，走容器拼不出「空 ID」这个
    状态，而这条恰恰是最容易漏的防呆（留空是正常状态，不是配错了）。
    """
    from web.routes import templates

    row = {
        "name": "技术部",
        "code": "tech",
        "supervisor": {"name": "张伟", "title": "张总", "email": "", "feishu_open_id": ""},
        "positions": [{"code": "py", "title": "Python", "headcount": 1}],
        "chat_id": "",
        "chat_source": "无",
        "state": "unbound",
        "state_label": "未绑定",
        "bound_at": "",
        "channel": "feishu",
        "external_id": "",
        "in_flight": 0,
        "has_draft": False,
        "draft_file": "",
    }
    html = templates.get_template("org.html").render(
        request=None,
        page="org",
        rows=[row],
        focus="技术部",
        company={"name": "示例", "hr_name": "HR", "hr_title": "招聘"},
        mailbox={"address": "hr@xingye-test.com"},
        config_error="",
        saved=False,
        unbound=False,
        restored=False,
        impact=[],
        error="",
        status=None,
    )
    assert "ID 未填" in html
    assert html.count("留空待认领") == 2, "表格一行 + 抽屉里各一处"
    # 没绑群：表格里红字「未绑定」，抽屉右栏红块
    assert "简历包不会派出" in html


async def test_org_save_from_drawer_returns_to_same_drawer(
    config_console, container, draft_dir
) -> None:
    """抽屉里保存 → 回到同一个抽屉（不把人甩回列表顶部）。"""
    response = await config_console.post(
        "/admin/org",
        data={
            "dept": "产品部",
            "sup_name": "李娜",
            "sup_title": "李总",
            "sup_email": "lina@xingye-test.com",
            "sup_open_id": "",
            "drawer": "1",
        },
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert response.headers["location"] == "/admin/org?saved=1&dept=%E4%BA%A7%E5%93%81%E9%83%A8"
    assert (draft_dir / "产品部-*.yaml") or list(draft_dir.glob("*.yaml"))

    body = (await config_console.get(response.headers["location"])).text
    assert "草稿生效中" in body, "有草稿的部门抽屉上要标出来"
    assert 'data-open' in body
    assert "草稿</span>" in body or ">草稿<" in body


async def test_org_page_marks_draft_rows(config_console, container, draft_dir) -> None:
    """表格里「这条吃的是草稿」要一眼看出来：草稿 tag + 「删除草稿」可用。"""
    config_admin.write_department_drafts(
        {"技术部": config_admin.SupervisorDraft(name="李四", email="lisi@xingye-test.com")},
        draft_dir=draft_dir,
    )
    body = (await config_console.get("/admin/org?dept=技术部")).text
    assert "tag draft" in body
    assert "草稿生效中" in body
    assert "disabled" not in body.split("草稿生效中", 1)[1][:2000], "有草稿时删除按钮要可用"


async def test_org_draft_delete_restores_native_config(
    config_console, container, draft_dir
) -> None:
    """删除草稿 = 回到 positions.yaml。文件要真删、要留审计、要重新加载。"""
    config_admin.write_department_drafts(
        {"技术部": config_admin.SupervisorDraft(name="李四")},
        draft_dir=draft_dir,
    )
    files = list(draft_dir.glob("*.yaml"))
    assert len(files) == 1

    response = await config_console.post(
        "/admin/org/draft/delete",
        data={"dept": "技术部", "confirm": "1"},
        follow_redirects=False,
    )
    assert response.status_code == 303
    assert "restored=1" in response.headers["location"]
    assert not list(draft_dir.glob("*.yaml")), "草稿文件要真的删掉"

    from service import config_service

    async with container.session_factory() as session:
        rows = await config_service.recent_audits(session, limit=3, section="org")
    assert rows[0].action == "draft_delete"
    assert rows[0].keys == ["技术部"]

    body = (await config_console.get("/admin/org?restored=1")).text
    assert "恢复成" in body


async def test_org_draft_delete_requires_draft_and_confirm(
    config_console, container, draft_dir
) -> None:
    """两个防呆：没草稿不许删（那会让人以为「点了却没用」）；少 confirm 也不许删。"""
    no_draft = await config_console.post(
        "/admin/org/draft/delete",
        data={"dept": "技术部", "confirm": "1"},
        follow_redirects=False,
    )
    assert no_draft.status_code == 303
    assert "error=" in no_draft.headers["location"]
    assert "%E6%B2%A1%E6%9C%89" in no_draft.headers["location"], "要明说「没有草稿」"

    config_admin.write_department_drafts(
        {"技术部": config_admin.SupervisorDraft(name="李四")},
        draft_dir=draft_dir,
    )
    half = await config_console.post(
        "/admin/org/draft/delete", data={"dept": "技术部"}, follow_redirects=False
    )
    assert half.status_code == 303
    assert "error=" in half.headers["location"]
    assert list(draft_dir.glob("*.yaml")), "没确认就不能删"


async def test_org_departments_alias_serves_same_page(config_console) -> None:
    """``/admin/departments`` 与 ``/admin/org`` 是同一页：老书签和新叫法都得能开。"""
    body = (await config_console.get("/admin/departments")).text
    assert "部门名称" in body and "class=\"statusbar\"" in body
