"""主管自助绑定（2026-11-14 路线 2）的回归测试。

要保护的不变量：

1. 未绑定的主管不会互相挤占——按 ``code`` 建行，多行 NULL 可以共存；
2. 「绑定<部门>」能把消息发送者认领到该部门，并记下 chat_id；
3. 一个 open_id 只能绑一个部门（否则同一个人说话，两个部门都以为在跟自己说）；
4. 一个部门只能被绑一次（后到的人不能静默顶掉先到的人）；
5. 绑定之后，用这个号说话就能正常排期，不需要 HR 碰任何配置文件。
"""

from __future__ import annotations

from pathlib import Path

import pytest
from sqlalchemy import delete, select

from model.event import Event
from model.supervisor import Supervisor
from repository.position import PositionRepository
from tests.conftest import feishu_text_event

PRODUCT_OPEN_ID = "ou_new_product_leader"
MARKET_OPEN_ID = "ou_new_market_leader"


@pytest.fixture
async def synced(session, container):
    """把配置同步进库（主管按 code 建行）。"""
    await PositionRepository(session).sync_from_config(container.company_config)
    await session.commit()
    return container.company_config


async def _supervisor(session, code: str) -> Supervisor:
    return (
        await session.execute(select(Supervisor).where(Supervisor.code == code))
    ).scalars().one()


async def _unbind(session, code: str) -> Supervisor:
    """把某个部门改成「没人绑定」，模拟刚上线的状态。"""
    row = await _supervisor(session, code)
    row.feishu_open_id = None
    row.bound_open_id = None
    row.chat_id = ""
    await session.commit()
    return row


async def test_sync_keeps_unbound_supervisors_as_separate_rows(session, synced) -> None:
    """三个部门三条记录。

    改前用 open_id 当 upsert 键：未绑定（空串）时第二个人撞唯一索引报错；
    允许 NULL 之后更糟——NULL 互不相等，三个人会被并成一条，且不报错。
    """
    rows = list((await session.execute(select(Supervisor))).scalars().all())
    codes = {row.code for row in rows}
    assert {"技术部", "产品部", "市场部"} <= codes
    assert all(row.code for row in rows)


async def test_bind_by_department_name(session, client, synced) -> None:
    """陌生人说「绑定产品部」→ 认领成功，库里写下 open_id 与 chat_id。"""
    await _unbind(session, "产品部")

    payload = feishu_text_event(
        open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_bind_1"
    )
    body = (await client.post("/api/v1/feishu/webhook", json=payload)).json()

    assert body["detail"]["action"] == "supervisor_bound"
    await session.commit()
    row = await _supervisor(session, "产品部")
    assert row.bound_open_id == PRODUCT_OPEN_ID
    assert row.chat_id
    # 职位行上的冗余字段同步更新，否则派发还会发到旧号
    positions = await PositionRepository(session).list_active()
    assert all(p.supervisor_open_id == PRODUCT_OPEN_ID for p in positions if p.department == "产品部")


async def test_one_open_id_cannot_bind_two_departments(session, client, synced) -> None:
    """同一个飞书号不能既管产品部又管市场部。"""
    await _unbind(session, "产品部")
    await _unbind(session, "市场部")

    first = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_bind_a")
    assert (await client.post("/api/v1/feishu/webhook", json=first)).json()["detail"]["action"] == "supervisor_bound"

    second = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定市场部", message_id="om_bind_b")
    body = (await client.post("/api/v1/feishu/webhook", json=second)).json()
    assert body["detail"]["action"] == "bind_conflict"
    await session.commit()
    assert (await _supervisor(session, "市场部")).bound_open_id is None


async def test_bound_department_cannot_be_stolen(session, client, synced) -> None:
    """已经有人绑了的部门，第二个人绑不走。"""
    await _unbind(session, "产品部")
    first = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_bind_c")
    await client.post("/api/v1/feishu/webhook", json=first)

    second = feishu_text_event(open_id=MARKET_OPEN_ID, text="绑定产品部", message_id="om_bind_d")
    body = (await client.post("/api/v1/feishu/webhook", json=second)).json()
    assert body["detail"]["action"] == "bind_taken"
    await session.commit()
    assert (await _supervisor(session, "产品部")).bound_open_id == PRODUCT_OPEN_ID


async def test_bind_help_lists_only_unbound_departments(session, client, synced) -> None:
    """只说「我要绑定」时，提示里只能出现「还能绑的」部门。

    实测出来的坑：提示把三个部门全列了一遍，其中两个已经有人认领，
    用户照着提示发了一句「绑定产品部」，得到的却是「已由李娜绑定」。
    提示应该直接告诉他哪个是空着的。
    """
    from model.supervisor import Supervisor as _S

    rows = (await session.execute(select(_S))).scalars().all()
    for row in rows:
        if row.code != "产品部":
            row.bound_open_id = None
    await session.commit()
    await _unbind(session, "产品部")

    payload = feishu_text_event(open_id=MARKET_OPEN_ID, text="我要绑定", message_id="om_help_1")
    body = (await client.post("/api/v1/feishu/webhook", json=payload)).json()
    assert body["detail"]["action"] == "bind_help"
    reply = body["detail"]["reply"]
    assert "产品部" in reply
    assert "技术部" not in reply and "市场部" not in reply


async def test_bind_help_when_nothing_left_to_bind(session, client, synced) -> None:
    """所有部门都有人认领时，别让人再去试一遍注定失败的绑定。"""
    payload = feishu_text_event(open_id=MARKET_OPEN_ID, text="我要绑定", message_id="om_help_2")
    body = (await client.post("/api/v1/feishu/webhook", json=payload)).json()
    assert body["detail"]["action"] == "bind_help"
    assert "都已经有人认领" in body["detail"]["reply"]


async def test_hr_can_unbind_a_department(session, client, synced, settings) -> None:
    """绑错人了要能退回：HR 说「解绑产品部」，号清掉、职位快照同步重置。

    绑定失败的三条回话都写着「让 HR 跟我说一句『解绑xx』」，
    这句话背后必须有真实实现，否则指引等于骗人。
    """
    settings.hr_feishu_open_id = "ou_mock_hr"
    # 本用例只验证「解绑」权限，先把首次绑定的 HR 确认闸门关掉
    settings.supervisor_binding_require_hr_confirm = False
    await _unbind(session, "产品部")
    bind = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_ub_1")
    assert (await client.post("/api/v1/feishu/webhook", json=bind)).json()["detail"]["action"] == "supervisor_bound"

    unbind = feishu_text_event(open_id="ou_mock_hr", text="解绑产品部", message_id="om_ub_2")
    body = (await client.post("/api/v1/feishu/webhook", json=unbind)).json()
    assert body["detail"]["action"] == "supervisor_unbound"
    await session.commit()

    row = await _supervisor(session, "产品部")
    assert row.bound_open_id is None
    assert row.chat_id == ""
    positions = await PositionRepository(session).list_active()
    assert all(p.supervisor_open_id == "" for p in positions if p.department == "产品部")

    actions = {
        e.action for e in (await session.execute(select(Event))).scalars()
    }
    assert "supervisor.unbound" in actions


async def test_only_hr_can_unbind(session, client, synced, settings) -> None:
    """别人喊「解绑」不算数——绑错部门等于把简历发错人，摘号必须是 HR 的动作。"""
    settings.hr_feishu_open_id = "ou_mock_hr"
    settings.supervisor_binding_require_hr_confirm = False
    await _unbind(session, "产品部")
    bind = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_ub_3")
    await client.post("/api/v1/feishu/webhook", json=bind)

    attempt = feishu_text_event(open_id=MARKET_OPEN_ID, text="解绑产品部", message_id="om_ub_4")
    body = (await client.post("/api/v1/feishu/webhook", json=attempt)).json()
    assert body["detail"]["action"] == "unbind_denied"
    await session.commit()
    assert (await _supervisor(session, "产品部")).bound_open_id == PRODUCT_OPEN_ID


async def test_bound_supervisor_can_schedule_directly(session, client, synced, settings) -> None:
    """绑定完就能用——不用改配置、不用重启。

    这是整条路线 2 的目的：HR 把主管拉进群，说一句「回一句绑定产品部」，
    剩下的系统自己接住。
    """
    from tests.conftest import drop_resume_email, resume_text
    from datetime import datetime, timedelta

    await _unbind(session, "产品部")
    bind = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_bind_e")
    assert (await client.post("/api/v1/feishu/webhook", json=bind)).json()["detail"]["action"] == "supervisor_bound"

    drop_resume_email(
        settings,
        resume=resume_text(
            name="赵产品",
            email="zhaoproduct@example.com",
            phone="13700001111",
            school="中国人民大学",
            major="工商管理",
            years=6,
            skills="需求分析、PRD、数据分析、Axure、版本规划、竞品分析",
            projects=("负责 B 端中台 0 到 1 建设", "主导增长实验，转化率提升 20%"),
        ),
        sender="zhaoproduct@example.com",
        subject="应聘产品经理-赵产品",
        filename="赵产品-产品经理.txt",
    )
    cycle = (await client.post("/api/v1/recruitment/run")).json()
    assert cycle["ingested"] >= 1

    when = (datetime.now() + timedelta(days=3)).strftime("%Y年%m月%d日 15:00")
    schedule = feishu_text_event(
        open_id=PRODUCT_OPEN_ID,
        text=f"赵产品可以，约 {when} 面试",
        message_id="om_bind_schedule",
    )
    body = (await client.post("/api/v1/feishu/webhook", json=schedule)).json()
    assert body["detail"]["action"] == "interview_scheduled"
    assert "赵产品" in body["detail"]["candidate_names"]


async def test_unbound_supervisor_in_direct_push_fails_loudly(session, client, synced, settings) -> None:
    """私聊推送 + 主管没绑号：宁可整条标失败并通知 HR，也不要发出去了没人收到。

    群推送模式下没有 open_id 也能发到群里，所以这条只在私聊模式下成立——
    也正是「上线后第一步」最可能的形态：HR 拉群、主管还没认领。
    """
    from tests.conftest import drop_resume_email, resume_text

    # 每轮闭环开头都会从 YAML 重新同步一次，所以光把库里的号清空是不够的
    # （配置里那行 ou_mock_zhangwei 会把它写回去）。这里准备一份「技术部没填 open_id」
    # 的配置，让这一轮的同步结果就是「未绑定」。
    source = Path(settings.config_path).read_text(encoding="utf-8")
    patched = source.replace("feishu_open_id: ou_mock_zhangwei", "feishu_open_id: ''")
    assert patched != source, "测试配置里没有找到技术部主管的 open_id"
    patched_path = settings.var_dir / "positions.unbound.yaml"
    patched_path.parent.mkdir(parents=True, exist_ok=True)
    patched_path.write_text(patched, encoding="utf-8")
    settings.config_path = patched_path
    # 从零建行，模拟「刚上线、主管还没认领」的那条记录（旧行会被「不清空配置值」的规则保住）
    await session.execute(delete(Supervisor).where(Supervisor.code == "技术部"))
    await session.commit()

    settings.feishu_push_target = "user"
    settings.hr_feishu_open_id = "ou_mock_hr"

    drop_resume_email(
        settings,
        resume=resume_text(
            name="钱后端",
            email="qianbackend@example.com",
            phone="13700002222",
            school="北京理工大学",
            major="计算机科学与技术",
            years=6,
            skills="Python、FastAPI、PostgreSQL、Redis、Docker、Kubernetes",
            projects=("主导招聘系统重构，QPS 提升 3 倍", "设计多活容灾方案"),
        ),
        sender="qianbackend@example.com",
        subject="应聘高级后端工程师-钱后端",
        filename="钱后端-高级后端工程师.txt",
    )
    cycle = (await client.post("/api/v1/recruitment/run")).json()
    package = next(p for p in cycle["packages"] if p["position_code"] == "backend_senior")
    # 飞书画不出号来，但邮箱副本仍走通了，所以整条不算「全失败」；关键是 error 里
    # 必须说清是飞书没发出去，且不能把同一句话拼两遍。
    assert "还没绑定飞书账号" in package["error"]
    assert package["error"].count("还没绑定飞书账号") == 1

    rows = (
        await session.execute(select(Event).where(Event.action == "dispatch.supervisor_unbound"))
    ).scalars().all()
    assert len(rows) == 1
    assert rows[0].detail["department"] == "技术部"


async def test_first_bind_requires_hr_confirmation(session, client, synced, settings) -> None:
    """G-07：首次绑定先挂起，HR 确认前申请人既收不到简历、也不能排期。"""
    settings.hr_feishu_open_id = "ou_mock_hr"
    await _unbind(session, "产品部")

    bind = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_appr_1")
    body = (await client.post("/api/v1/feishu/webhook", json=bind)).json()
    assert body["detail"]["action"] == "bind_pending"
    await session.commit()
    assert (await _supervisor(session, "产品部")).bound_open_id is None

    # 确认前仍是「陌生人」：说排期指令会被拒绝，不会发出任何面试通知。
    schedule = feishu_text_event(
        open_id=PRODUCT_OPEN_ID, text="通知张三，明天下午3点面试", message_id="om_appr_2"
    )
    assert (
        await client.post("/api/v1/feishu/webhook", json=schedule)
    ).json()["detail"]["action"] == "supervisor_unknown"

    approve = feishu_text_event(
        open_id="ou_mock_hr", text="同意绑定产品部", message_id="om_appr_3"
    )
    body = (await client.post("/api/v1/feishu/webhook", json=approve)).json()
    assert body["detail"]["action"] == "supervisor_bound"
    await session.commit()
    assert (await _supervisor(session, "产品部")).bound_open_id == PRODUCT_OPEN_ID


async def test_hr_can_reject_binding(session, client, synced, settings) -> None:
    settings.hr_feishu_open_id = "ou_mock_hr"
    await _unbind(session, "产品部")

    bind = feishu_text_event(open_id=PRODUCT_OPEN_ID, text="绑定产品部", message_id="om_rej_1")
    assert (await client.post("/api/v1/feishu/webhook", json=bind)).json()["detail"]["action"] == "bind_pending"

    reject = feishu_text_event(
        open_id="ou_mock_hr", text="拒绝绑定产品部", message_id="om_rej_2"
    )
    body = (await client.post("/api/v1/feishu/webhook", json=reject)).json()
    assert body["detail"]["action"] == "bind_rejected"
    await session.commit()
    assert (await _supervisor(session, "产品部")).bound_open_id is None

