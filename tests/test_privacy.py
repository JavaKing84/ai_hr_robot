"""合规与安全出口测试：软删除 / 导出 / 抹除、面试通知撤回、排期冲突。

守住的不变量：

1. 软删除的人从所有业务视图消失，但事件流水还在（可审计）；
   挂起的面试草稿一并作废——「人删了、确认一点邮件又发出去」是事故。
2. 导出是「把数据还给本人」：字段、事件、收发记录齐全，动作本身留痕。
3. purge 只动过期的软删除行，幂等，PII 抹空、原件删除、骨架保留。
4. 撤回：草稿作废（候选人无感知）；已发出的补撤销邮件，发不出去则保持原状态
   ——绝不出现「候选人以为面试有效、系统当他没约」。
5. 排期冲突：同部门同一时间已约了别人，不静默强排，回执点名冲突。
"""

from __future__ import annotations

import json
from datetime import datetime
from pathlib import Path

from sqlalchemy import select

from model.candidate import Candidate, CandidateStatus
from tests.conftest import drop_resume_email, feishu_text_event, resume_text

BACKEND_SUPERVISOR = "ou_mock_zhangwei"


async def _one_cycle(client, settings) -> dict:
    """一份能过筛选的简历 + 一轮闭环。"""
    drop_resume_email(
        settings,
        resume=resume_text(),
        sender="zhangming@example.com",
        subject="应聘高级后端工程师-张明",
        filename="张明-高级后端工程师.txt",
    )
    response = await client.post("/api/v1/recruitment/run")
    assert response.status_code == 200, response.text
    return response.json()


async def _candidate_id(client, name: str = "张明") -> int:
    rows = (await client.get("/api/v1/recruitment/candidates", params={"name": name})).json()["items"]
    assert rows, "候选人不存在"
    return rows[0]["id"]


async def _schedule(client, text: str, message_id: str) -> None:
    response = await client.post(
        "/api/v1/feishu/webhook",
        json=feishu_text_event(
            open_id=BACKEND_SUPERVISOR, text=text, message_id=message_id
        ),
    )
    assert response.status_code == 200, response.text


async def test_soft_delete_hides_candidate_and_keeps_audit_trail(
    client, settings, services
) -> None:
    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)

    deleted = await client.request(
        "DELETE",
        f"/api/v1/recruitment/candidates/{candidate_id}",
        json={"reason": "本人发邮件要求删除数据"},
    )
    assert deleted.status_code == 200, deleted.text

    # 业务视图里查不到他了
    remaining = (await client.get("/api/v1/recruitment/candidates")).json()["items"]
    assert all(c["id"] != candidate_id for c in remaining)

    # 但留痕还在：谁删的、为什么删的
    events = (await client.get(f"/api/v1/recruitment/candidates/{candidate_id}/events")).json()
    assert any(e["action"] == "candidate.soft_deleted" for e in events), events

    # 重复删除要明确拒绝，不能静默成功
    again = await client.request("DELETE", f"/api/v1/recruitment/candidates/{candidate_id}")
    assert again.status_code == 409, again.text


async def test_soft_delete_cancels_pending_interview_draft(client, settings, services) -> None:
    """人都删了，HR 之后点「确认」，邮件不能再发出去。"""
    # 本用例要的就是「草稿挂起」这个中间态，闸门必须开
    settings.interview_notice_require_confirm = True
    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)

    # 主管给名单 → 闸门开启，只产生草稿
    await _schedule(client, "请通知张明，下周三下午14:00面试", "om_sched_1")
    row = (
        await services.session.execute(select(Candidate).where(Candidate.id == candidate_id))
    ).scalars().one()
    assert row.status == CandidateStatus.INTERVIEW_PENDING_CONFIRM, row.status

    deleted = await client.delete(f"/api/v1/recruitment/candidates/{candidate_id}")
    assert deleted.status_code == 200, deleted.text

    drafts = await services.notification.pending_interview_notices()
    assert all(d.candidate_id != candidate_id for d in drafts), "草稿必须一并作废"

    # HR 此时确认剩余草稿，不能再把已删的人发出去
    from model.message import Message

    records = (
        await services.session.execute(
            select(Message).where(
                Message.candidate_id == candidate_id, Message.status == "pending_approval"
            )
        )
    ).scalars().all()
    assert records == [], "该候选人的草稿应全部 cancelled"


async def test_restore_puts_candidate_back(client, settings) -> None:
    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)

    await client.delete(f"/api/v1/recruitment/candidates/{candidate_id}")
    restored = await client.post(f"/api/v1/recruitment/candidates/{candidate_id}/restore")
    assert restored.status_code == 200, restored.text

    rows = (await client.get("/api/v1/recruitment/candidates")).json()["items"]
    assert any(c["id"] == candidate_id for c in rows)

    # 没删过就恢复 → 明确 409
    conflict = await client.post(f"/api/v1/recruitment/candidates/{candidate_id}/restore")
    assert conflict.status_code == 409, conflict.text


async def test_export_returns_everything_and_is_audited(client, settings) -> None:
    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)

    exported = await client.get(f"/api/v1/recruitment/candidates/{candidate_id}/export")
    assert exported.status_code == 200, exported.text
    payload = exported.json()

    path = Path(payload["export_path"])
    assert path.exists(), f"导出文件必须真实落盘: {path}"
    data = json.loads(path.read_text(encoding="utf-8"))
    assert data["candidate"]["name"] == "张明"
    assert data["events"], "事件流水必须随数据一起导出"

    events = (await client.get(f"/api/v1/recruitment/candidates/{candidate_id}/events")).json()
    assert any(e["action"] == "candidate.exported" for e in events), "导出动作本身要留痕"


async def test_purge_is_scoped_and_idempotent(client, settings, services) -> None:
    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)

    deleted = await client.request("DELETE", f"/api/v1/recruitment/candidates/{candidate_id}")
    assert deleted.status_code == 200

    # 把删除时间回拨到保留期外（比缩短保留期更真实：模拟「删了半年没人清」）
    from core.timeparse import now_utc_naive
    from datetime import timedelta

    row = (
        await services.session.execute(select(Candidate).where(Candidate.id == candidate_id))
    ).scalars().one()
    row.deleted_at = now_utc_naive() - timedelta(days=services.privacy.settings.candidate_retention_days + 1)
    await services.session.commit()

    first = await client.post("/api/v1/recruitment/privacy/purge")
    assert first.status_code == 200, first.text
    assert first.json()["purged"] == 1

    # API 在独立会话里提交，本会话必须重读才能看到新值
    services.session.expire_all()
    row = (
        await services.session.execute(select(Candidate).where(Candidate.id == candidate_id))
    ).scalars().one()
    assert row.email == "" and row.name == "已删除", "PII 必须抹空"
    assert row.score is not None, "统计骨架字段保留"

    second = await client.post("/api/v1/recruitment/privacy/purge")
    assert second.json()["purged"] == 0, "重复执行必须幂等"


async def test_withdraw_draft_cancels_without_candidate_ever_knowing(
    client, settings, services
) -> None:
    settings.interview_notice_require_confirm = True
    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)
    await _schedule(client, "请通知张明，下周三下午14:00面试", "om_wd_1")

    withdrawn = await client.post(
        f"/api/v1/recruitment/candidates/{candidate_id}/withdraw-notice",
        json={"reason": "时间定错了"},
    )
    assert withdrawn.status_code == 200, withdrawn.text

    row = (
        await services.session.execute(select(Candidate).where(Candidate.id == candidate_id))
    ).scalars().one()
    assert row.status == CandidateStatus.SUPERVISOR_FEEDBACK, "草稿撤回：主管反馈保留，仅撤销执行"
    assert row.interview_time is None

    events = (await client.get(f"/api/v1/recruitment/candidates/{candidate_id}/events")).json()
    assert any(e["action"] == "interview.notice_withdrawn" for e in events)


async def test_withdraw_notified_sends_cancellation_email(client, settings, services) -> None:
    from tests.conftest import read_outbox

    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)

    # 直接把人置成「已通知」，模拟确认后的状态
    row = (
        await services.session.execute(select(Candidate).where(Candidate.id == candidate_id))
    ).scalars().one()
    row.status = CandidateStatus.INTERVIEW_NOTIFIED
    row.interview_time = datetime(2026, 11, 25, 14, 0)
    await services.session.commit()

    withdrawn = await client.post(
        f"/api/v1/recruitment/candidates/{candidate_id}/withdraw-notice",
        json={"reason": "岗位暂停招聘"},
    )
    assert withdrawn.status_code == 200, withdrawn.text

    services.session.expire_all()
    row = (
        await services.session.execute(select(Candidate).where(Candidate.id == candidate_id))
    ).scalars().one()
    assert row.status == CandidateStatus.SUPERVISOR_FEEDBACK, "已通知撤回应回到等重新安排"
    assert row.interview_time is None

    outbox = read_outbox(settings)
    assert any("撤销" in mail.subject for mail in outbox), "必须补一封撤销邮件"


async def test_withdraw_wrong_state_is_rejected(client, settings) -> None:
    await _one_cycle(client, settings)
    candidate_id = await _candidate_id(client)
    response = await client.post(
        f"/api/v1/recruitment/candidates/{candidate_id}/withdraw-notice"
    )
    assert response.status_code == 409, "未在面试流程里的人不能「撤回」"


async def test_schedule_conflict_is_reported_not_silently_forced(
    client, settings, services
) -> None:
    """同部门同一时间已约了人，再约别人必须点名冲突，而不是悄悄排上。"""
    # 两个部门各来一份简历？不需要——同一岗位两条流程即可：第一轮张明，
    # 再造一份李四（同部门 backend），分别约到同一时间。
    drop_resume_email(
        settings,
        resume=resume_text(),
        sender="zhangming@example.com",
        subject="应聘高级后端工程师-张明",
        filename="张明-高级后端工程师.txt",
    )
    drop_resume_email(
        settings,
        resume=resume_text(
            name="李四",
            email="lisi@example.com",
            phone="13800002222",
            school="北京邮电大学",
            years=5,
            skills="Python、Java、MySQL、Redis、微服务",
            projects=("负责订单系统性能优化，接口耗时下降 60%", "主导微服务拆分与灰度发布"),
        ),
        sender="lisi@example.com",
        subject="应聘高级后端工程师-李四",
        filename="李四-高级后端工程师.txt",
    )
    await client.post("/api/v1/recruitment/run")

    await _schedule(client, "请通知张明，下周三下午14:00面试", "om_cf_1")
    # 张明挂起为草稿（也算占坑）
    await _schedule(client, "请通知李四，下周三下午14:00面试", "om_cf_2")

    messages = (
        await client.get("/api/v1/recruitment/messages", params={"channel": "feishu", "direction": "outbound"})
    ).json()
    assert any("时间冲突未安排" in m["body"] for m in messages), [
        m["body"] for m in messages
    ]

    # 冲突的人没被排上
    lisi = (await client.get("/api/v1/recruitment/candidates", params={"name": "李四"})).json()["items"][0]
    assert lisi["status"] != "interview_notified"
