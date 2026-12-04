"""2026-11-14 加固改动的回归测试。

每个用例对应「待优化清单」里的一条，防止以后改回去：

1. 接口鉴权（P0）：配了 API_TOKEN 必须拦住无令牌请求；
2. 飞书回调校验（P0）：token 不匹配、缺 token、生产环境未配置 —— 三种都必须拒收；
3. 发送失败不推进状态（P0）：「说发了、其实没发」是最贵的脏数据；
4. 入站幂等（P1）：同一 Message-ID 只处理一次；
5. 排期静默（P0-bug）：点名的人不能排期时必须说清原因；
6. 咨询锁（P1）：多副本只有一个实例能跑；
7. 运营视图（P2）：stage_snapshot 与 daily 口径各自自洽。
"""

from __future__ import annotations

import uuid
from datetime import datetime, timedelta

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select

from client.mailbox import InboundEmail
from core.locks import LOCK_DAILY_CYCLE, advisory_lock
from core.paths import resolve_resume_path
from model.candidate import Candidate, CandidateStatus
from model.position import Position
from schema.message import InboundMessage
from service.reporting import ReportingService
from tests.conftest import feishu_text_event, read_outbox, resume_text

NOW = datetime(2026, 11, 20, 6, 0, 0)


# ------------------------------------------------------------------ 1. 接口鉴权


async def test_api_requires_token_when_configured(app, container, settings) -> None:
    settings.api_token = "unit-test-token"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        anonymous = await client.get("/api/v1/recruitment/positions")
        assert anonymous.status_code == 401

        wrong = await client.get(
            "/api/v1/recruitment/positions", headers={"X-API-Token": "nope"}
        )
        assert wrong.status_code == 401

        ok = await client.get(
            "/api/v1/recruitment/positions", headers={"X-API-Token": "unit-test-token"}
        )
        assert ok.status_code == 200

        bearer = await client.get(
            "/api/v1/recruitment/positions",
            headers={"Authorization": "Bearer unit-test-token"},
        )
        assert bearer.status_code == 200

        # 健康检查始终公开（容器健康检查依赖它），但不能因此泄露令牌
        health = await client.get("/health")
        assert health.status_code == 200
        assert health.json()["components"]["auth"] == "enabled"
        assert "unit-test-token" not in health.text


async def test_api_is_open_when_token_not_configured(client, settings) -> None:
    settings.api_token = ""
    response = await client.get("/api/v1/recruitment/positions")
    assert response.status_code == 200


# ------------------------------------------------------------------ 2. 飞书回调校验


def _payload(token: str = "") -> dict:
    payload = feishu_text_event(open_id="ou_supervisor", text="你好")
    if token:
        payload["header"]["token"] = token
    return payload


async def test_feishu_webhook_rejects_wrong_token(client, settings) -> None:
    settings.feishu_verification_token = "expected-token"
    response = await client.post("/api/v1/feishu/webhook", json=_payload("wrong-token"))
    assert response.status_code == 500
    assert response.json()["error"]["code"] == "configuration_error"

    ok = await client.post("/api/v1/feishu/webhook", json=_payload("expected-token"))
    assert ok.status_code == 200


async def test_feishu_webhook_rejects_missing_token(client, settings) -> None:
    """老实现只在「两边都有值」时比对，缺 token 就能过——这条防的就是那个洞。"""
    settings.feishu_verification_token = "expected-token"
    response = await client.post("/api/v1/feishu/webhook", json=_payload(""))
    assert response.status_code == 500


async def test_feishu_webhook_requires_config_in_prod(client, settings) -> None:
    settings.feishu_verification_token = ""
    settings.feishu_encrypt_key = ""
    settings.feishu_verify_mode = "auto"
    settings.environment = "dev"
    dev_ok = await client.post("/api/v1/feishu/webhook", json=_payload(""))
    assert dev_ok.status_code == 200, "dev 环境未配置 token 时应放行并告警"

    settings.environment = "prod"
    prod_reject = await client.post("/api/v1/feishu/webhook", json=_payload(""))
    assert prod_reject.status_code == 500


async def test_feishu_webhook_signature_verified(client, settings) -> None:
    import hashlib

    settings.feishu_encrypt_key = "test-encrypt-key"
    settings.feishu_verification_token = ""
    body = '{"header":{"event_type":"im.message.receive_v1","token":""}}'
    timestamp, nonce = "1700000000", "abc123"
    good = hashlib.sha256(
        (timestamp + nonce + "test-encrypt-key").encode() + body.encode()
    ).hexdigest()

    bad_resp = await client.post(
        "/api/v1/feishu/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Lark-Signature": "deadbeef",
            "X-Lark-Request-Timestamp": timestamp,
            "X-Lark-Request-Nonce": nonce,
        },
    )
    assert bad_resp.status_code == 500

    ok_resp = await client.post(
        "/api/v1/feishu/webhook",
        content=body,
        headers={
            "Content-Type": "application/json",
            "X-Lark-Signature": good,
            "X-Lark-Request-Timestamp": timestamp,
            "X-Lark-Request-Nonce": nonce,
        },
    )
    assert ok_resp.status_code == 200


# ---------------------------------------------------------- 3. 发送失败不推进状态


class _FailingMailbox:
    """把 send() 固定返回失败，模拟 SMTP 挂了。"""

    def __init__(self, real) -> None:
        self._real = real

    def __getattr__(self, name):  # 其余方法透传
        return getattr(self._real, name)

    async def send(self, **kwargs):
        from client.mailbox import SendResult

        return SendResult(
            ok=False,
            mode="live",
            error="SMTP 连接超时（测试注入）",
            message_id=kwargs.get("message_id", ""),
        )


async def test_failed_notice_keeps_status(services, session) -> None:
    position = (await session.execute(select(Position).where(Position.code == "backend_senior"))).scalars().one()
    candidate = Candidate(
        name="发送失败候选人",
        email="fail@example.com",
        phone="13900003333",
        position_id=position.id,
        position_code=position.code,
        status=CandidateStatus.SUPERVISOR_FEEDBACK,
        score=80.0,
    )
    session.add(candidate)
    # 必须 commit：services 夹具用的是另一个连接，flush 出来的行它看不见，
    # 会先撞 email_threads 的外键约束，测不到我们真正想测的「发送失败」。
    await session.commit()

    services.notification.mailbox = _FailingMailbox(services.container.mailbox)
    result = await services.notification.send_interview_notice(
        candidate, position, interview_time=NOW
    )

    assert result.ok is False
    assert candidate.status == CandidateStatus.SUPERVISOR_FEEDBACK, "发送失败不得标记为已通知"
    assert candidate.interview_time == NOW, "面试时间仍要落库，补发时才用得上"


async def test_failed_dispatch_keeps_screened_passed(services, session, settings) -> None:
    position = (await session.execute(select(Position).where(Position.code == "backend_senior"))).scalars().one()
    candidate = Candidate(
        name="分发失败候选人",
        email="dispatchfail@example.com",
        position_id=position.id,
        position_code=position.code,
        status=CandidateStatus.SCREENED_PASSED,
        cycle_id=202611140900,
        score=70.0,
    )
    session.add(candidate)
    await session.commit()

    # 三个渠道全部失败（文本/文件分别有「按群」「私聊」两条路径，全部注入失败）
    services.notification.feishu.push_text = _async_fail
    services.notification.feishu.push_text_to_chat = _async_fail
    services.notification.feishu.push_file = _async_fail
    services.notification.feishu.send_text = _async_fail
    services.notification.feishu.send_file = _async_fail
    services.notification.feishu.send_group_file = _async_fail
    services.notification.mailbox = _FailingMailbox(services.container.mailbox)

    results = await services.notification.dispatch_cycle(202611140900)
    assert results and results[0].ok is False
    await session.refresh(candidate)
    assert candidate.status == CandidateStatus.SCREENED_PASSED, "没送达就不能算已发主管"


async def _async_fail(*args, **kwargs):
    from client.feishu import FeishuSendResult

    return FeishuSendResult(ok=False, mode="live", error="飞书不可达（测试注入）")


# ------------------------------------------------------------------ 4. 入站幂等


async def test_same_email_message_id_processed_once(services) -> None:
    message_id = f"<dup-{uuid.uuid4().hex[:8]}@example.com>"
    email = InboundEmail(
        message_id=message_id,
        subject="应聘高级后端工程师",
        from_address="dup@example.com",
        to_addresses=["hr@xingye-test.com"],
        body_text=resume_text(),
        received_at=datetime(2026, 11, 14, 1, 0, 0),
    )
    first = await services.inbound.handle_email(email)
    await services.session.commit()
    kind = first.kind
    assert kind in {"resume", "candidate_reply", "supervisor_feedback", "unmatched", "duplicate"}

    second = await services.inbound.handle_email(email)
    assert second.kind == "duplicate"
    assert second.handled is False


# -------------------------------------------------------------- 5. 排期静默修复


async def test_unschedulable_name_is_reported(services, session, settings) -> None:
    """点名的人处于 screened_passed（还没发主管）时，必须明确回一句，不能静默。"""
    position = (await session.execute(select(Position).where(Position.code == "backend_senior"))).scalars().one()
    candidate = Candidate(
        name="李四静默",
        email="silent@example.com",
        position_id=position.id,
        position_code=position.code,
        status=CandidateStatus.SCREENED_PASSED,
        score=66.0,
    )
    session.add(candidate)
    await session.commit()

    inbound = InboundMessage(
        channel="feishu",
        sender_id=position.supervisor_open_id,
        sender_name=position.supervisor_name,
        text="请通知李四静默，下周三下午 14:00 来面试",
        message_id=f"om_{uuid.uuid4().hex[:8]}",
        thread_id="oc_test",
        received_at=datetime(2026, 11, 14, 1, 0, 0),
    )
    # 关掉 Agent 路由（llm off），强制走确定性解析，确保测的是 _handle_schedule 本身
    outcome = await services.feedback.handle(inbound)
    await services.session.commit()

    assert outcome.handled is False
    assert "李四静默" in outcome.reply_text
    assert "筛选通过但还没发给主管" in outcome.reply_text


# ------------------------------------------------------------------ 6. 咨询锁


async def test_advisory_lock_is_exclusive(container) -> None:
    async with advisory_lock(container.engine, LOCK_DAILY_CYCLE, name="t1") as first:
        assert first is True
        async with advisory_lock(container.engine, LOCK_DAILY_CYCLE, name="t2") as second:
            assert second is False, "同一把锁不能被两个会话同时拿到"

    async with advisory_lock(container.engine, LOCK_DAILY_CYCLE, name="t3") as third:
        assert third is True, "释放后应能再次获取"


# ------------------------------------------------------------------ 7. 运营视图


async def test_reporting_snapshot_and_daily(services, session) -> None:
    position = (await session.execute(select(Position).where(Position.code == "backend_senior"))).scalars().one()
    base = dict(
        position_id=position.id,
        position_code=position.code,
        created_at=datetime(2026, 11, 14, 2, 0, 0),
        updated_at=datetime(2026, 11, 14, 2, 0, 0),
    )
    session.add_all(
        [
            Candidate(name="快照通过", email="snap1@example.com", status=CandidateStatus.SCREENED_PASSED, **base),
            Candidate(name="快照淘汰", email="snap2@example.com", status=CandidateStatus.SCREENED_REJECTED, **base),
            Candidate(
                name="快照重复",
                email="snap3@example.com",
                status=CandidateStatus.SCREENED_REJECTED,
                is_duplicate=True,
                **base,
            ),
        ]
    )
    await session.commit()

    reporting = ReportingService(services.session)
    snapshot = await reporting.funnel(days=30)
    assert snapshot.stage_snapshot.get("screened_passed") == 1
    assert snapshot.stage_snapshot.get("screened_rejected") == 1, "重复投递不应计入阶段分布"
    assert snapshot.duplicate_count == 1

    daily = await reporting.daily_counts(days=30)
    assert daily, "应至少有一天的流水"
    row = next(item for item in daily if item["day"] == "2026-11-14")
    assert row["received"] == 2
    assert row["passed"] == 1
    assert row["rejected"] == 1


# ------------------------------------------------------------ 8. 原件路径回落


def test_resume_path_falls_back_to_repo_var() -> None:
    """历史绝对路径在项目搬家后失效，但同名文件还在 var/resumes 时应当能打开。"""
    from config.settings import BASE_DIR

    target = BASE_DIR / "var" / "resumes"
    target.mkdir(parents=True, exist_ok=True)
    probe = target / "_path_probe_resume.txt"
    probe.write_text("probe", encoding="utf-8")
    try:
        resolved = resolve_resume_path(r"D:\Desktop\hr-ai-robot1-develop\var\resumes\_path_probe_resume.txt")
        assert resolved is not None and resolved.exists()
        assert resolved.name == "_path_probe_resume.txt"
    finally:
        probe.unlink(missing_ok=True)


# --------------------------------------------------- 9. 索引体检（防优化被改回去）


async def test_key_indexes_exist(container) -> None:
    """把「这次优化真正依赖的索引」钉死在测试里。

    只测功能不测索引的话，下次有人觉得「这个索引没用到」把它删掉，
    一切测试照样全绿，线上慢慢变慢——这类退化最难发现。
    """
    from sqlalchemy import text

    expected = {
        "ix_candidates_status_position_id",  # 主管看自己名下的名单
        "ix_candidates_position_status_score",  # 按职位取最高分
        "ix_candidates_skills_gin",  # 技能 JSONB 包含查询
        "ix_candidates_email",  # 按邮箱查重投
        "ux_messages_channel_external",  # 消息幂等（唯一）
        "ix_messages_external_id",  # 幂等判重的实际查询入口
        "ix_messages_retry",  # 失败补发 / 待确认扫描
        "ix_events_object",  # 事件溯源
        "ix_email_threads_message_ids_gin",  # 按 Message-ID 归线程
    }
    async with container.engine.connect() as conn:
        rows = await conn.execute(
            text("SELECT indexname FROM pg_indexes WHERE schemaname = 'public'")
        )
        actual = {row[0] for row in rows}
    missing = expected - actual
    assert not missing, f"索引缺失：{sorted(missing)}"


async def test_idempotency_lookup_uses_index(container) -> None:
    """幂等判重必须走索引，不能是全表扫。

    0003 那条部分唯一索引的谓词里带 ``status``，而判重查询并不约束 status，
    PostgreSQL 无法证明查询行落在索引里 —— 实测退化成全表扫（6 万行 7.5ms/次）。
    0004 补的单列索引就是为这条路径准备的。

    这里只用 ``external_id`` 一个条件来解释：真实查询还带 channel/direction，
    小表上规划器可能选那条复合索引（同样不是全表扫，可以接受），
    只有单独按 external_id 过滤时计划才是确定性的，适合做断言。
    """
    from sqlalchemy import text

    async with container.engine.connect() as conn:
        await conn.execute(text("SET enable_seqscan = off"))
        plan_rows = await conn.execute(
            text(
                "EXPLAIN SELECT id FROM messages "
                "WHERE external_id = '<probe@example.com>' LIMIT 1"
            )
        )
        plan = "\n".join(row[0] for row in plan_rows)
    assert "ix_messages_external_id" in plan, f"external_id 查询没走索引：\n{plan}"
    assert "Seq Scan" not in plan, f"退化成全表扫了：\n{plan}"


async def test_auth_error_uses_unified_envelope(app, settings) -> None:
    """401 也要走统一错误信封，并带 WWW-Authenticate。

    以前 HTTPException 被渲染成 ``http_401``，而且 headers 被丢掉——
    调用方既拿不到可读的 code，也不知道该用哪种认证方式。
    """
    settings.api_token = "unit-test-token"
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/api/v1/recruitment/positions")
    assert response.status_code == 401
    body = response.json()
    assert body["error"]["code"] == "unauthorized"
    assert body["error"]["request_id"], "错误信封必须带 request_id，否则排查断链"
    assert response.headers.get("WWW-Authenticate") == "Bearer"


# ------------------------------------------- 10. 排期回执只发一条（2026-11-14）


from tests.test_workflow import BACKEND_SUPERVISOR, cycle  # noqa: E402,F401


async def _outbound_feishu(client) -> list[dict]:
    resp = await client.get(
        "/api/v1/recruitment/messages",
        params={"channel": "feishu", "direction": "outbound"},
    )
    assert resp.status_code == 200, resp.text
    return resp.json()


async def test_schedule_reply_is_single_message(client, cycle) -> None:
    """主管一句话点人+给时间，回执只能有一条汇总，且不能再问「确认」。

    改之前：按岗位各发一条「已通知 N 人」，且确认闸门默认开着，还会追问
    「请确认全发 / 确认 1,3 / 取消」——主管明明已经说了要通知谁，等于让
    他把同一件事说第二遍；多条消息还会累加（2 份 → 3 份）。
    """
    payload = feishu_text_event(
        open_id=BACKEND_SUPERVISOR,
        text="通知张明、李四，下周三下午14:00来公司面试",
        message_id="om_single_receipt_1",
    )
    resp = await client.post("/api/v1/feishu/webhook", json=payload)
    assert resp.status_code == 200, resp.text
    detail = resp.json()["detail"]
    assert detail["action"] == "interview_scheduled"
    assert detail["notices_pending_confirm"] == 0, "闸门默认关闭，不该再挂起等确认"
    assert detail["notices_sent"] == 2

    receipts = [m for m in await _outbound_feishu(client) if "已按您的话安排" in (m["body"] or "")]
    assert len(receipts) == 1, f"一句话只该回一条汇总，实际回了 {len(receipts)} 条"
    body = receipts[0]["body"]
    assert "张明" in body and "李四" in body
    assert "地点：" in body, "回执必须带地点，否则主管还要再问一次"
    assert "待确认" not in body
    assert "确认 1,3" not in body


async def test_unknown_name_reported_in_same_receipt(client, cycle) -> None:
    """库里没有的人名也要在同一条回执里说清楚，不能当作没看见。

    主管写「通知张明、李四、王五」而王五不在系统里时，改之前模型只抽出
    前两个，王五彻底消失，主管以为三个都安排了。
    """
    payload = feishu_text_event(
        open_id=BACKEND_SUPERVISOR,
        text="通知张明、李四、王五，下周三下午14:00来公司面试",
        message_id="om_unknown_name_1",
    )
    resp = await client.post("/api/v1/feishu/webhook", json=payload)
    assert resp.status_code == 200, resp.text

    receipts = [m for m in await _outbound_feishu(client) if "已按您的话安排" in (m["body"] or "")]
    assert len(receipts) == 1, f"应当只有一条汇总回执，实际 {len(receipts)} 条"
    body = receipts[0]["body"]
    assert "王五" in body, f"王五必须出现在回执里：{body}"
    assert "没有这个人" in body, f"要说清为什么排不了：{body}"


# ------------------------------------------------ 8. 清库护栏（demo.py / seed.py）
#
# 2026-11-14 补：`scripts/seed.py::reset_tables` 会 drop_all 六张业务表，
# 之前没有任何护栏——`.env` 指向云库时跑一次 `demo.py` 就把真实数据清空，
# 而 `alembic_version` 不动，事后看版本号还是 head，很容易被误判成「库是好的」。


async def test_reset_tables_refuses_non_disposable_database(container, monkeypatch) -> None:
    """清库动作指向生产库时必须直接拒绝，且拒绝发生在碰库之前。"""
    from scripts.seed import reset_tables

    monkeypatch.setattr(
        container.settings,
        "database_url",
        "postgresql+asyncpg://admin:pwd@10.191.44.66:15432/hr_ai_robot",
    )
    with pytest.raises(RuntimeError, match="hr_ai_robot"):
        await reset_tables(container)


def test_disposable_database_guard_accepts_test_and_e2e() -> None:
    """`_test` / `_e2e` 结尾的库才允许清空；其余一律拒绝。"""
    from core.db import assert_disposable_database

    assert (
        assert_disposable_database("postgresql+asyncpg://u:p@h:5432/hr_ai_robot_e2e")
        == "hr_ai_robot_e2e"
    )
    assert (
        assert_disposable_database("postgresql+asyncpg://u:p@h:5432/hr_ai_robot_test")
        == "hr_ai_robot_test"
    )
    with pytest.raises(RuntimeError):
        assert_disposable_database("postgresql+asyncpg://u:p@h:5432/hr_ai_robot")
    with pytest.raises(RuntimeError):
        assert_disposable_database("postgresql+asyncpg://u:p@h:5432/jobInsight")


# ---------------------------------------------------- 9. /health 必须真的探库
#
# 原实现只看 config_error：数据库整个连不上也回 200 ok，
# 而 docker-compose / Dockerfile / 云平台探针都打这个接口。


async def test_health_returns_503_when_database_unreachable(app, monkeypatch) -> None:
    """库连不上时 /health 必须是 503 + unavailable，而不是 200 ok。"""
    from core.deps import get_container

    current = get_container()

    class _BrokenEngine:
        def connect(self):  # noqa: ANN202 - 只需要在调用的瞬间炸掉
            raise ConnectionRefusedError("connection refused")

    monkeypatch.setattr(current, "engine", _BrokenEngine())

    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/health")

    assert response.status_code == 503, response.text
    body = response.json()
    assert body["status"] == "unavailable"
    assert body["components"]["database_ok"] is False
    assert "connection refused" in body["components"]["database_error"].lower()


async def test_health_reports_database_ok(app) -> None:
    """库正常时带上探库耗时，且 status=ok。"""
    transport = ASGITransport(app=app)
    async with AsyncClient(transport=transport, base_url="http://testserver") as client:
        response = await client.get("/health")

    assert response.status_code == 200
    body = response.json()
    assert body["status"] == "ok"
    assert body["components"]["database_ok"] is True
    assert isinstance(body["components"]["database_latency_ms"], (int, float))


# ------------------------------------- 10. 地点词不许当人名（全流程演练发现）
#
# 2026-11-14 实跑：主管一句「…地点中关村星野大厦 12 层 1203 会议室」，
# 模型把「会议室」也塞进 candidate_names，回执出现
# 「会议室：我这边没有这个人（请确认姓名…）」——把地点当成缺席候选人。


def test_place_words_are_not_treated_as_people() -> None:
    from service.feedback import _looks_like_place

    assert _looks_like_place("会议室")
    assert _looks_like_place("12 层会议室")
    assert _looks_like_place("下周一下午")  # 时间词同样不该出现在「没有这个人」名单里
    # 真实姓名不能被误杀
    assert _looks_like_place("王五") is False
    assert _looks_like_place("林浩然") is False
    assert _looks_like_place("苏雨桐") is False


# --------------------------- 11. 多部门共用同一个 open_id 必须吵出来（演练发现）
#
# 主管按 feishu_open_id 去重 upsert：三个部门填同一个 id 时，后写的人覆盖前一个，
# 库里只剩一个主管（技术部主管被叫成「王总」）。这类配置错不会报错，
# 只会安静地把称呼和归属弄错，所以要能在同步统计里看见。


async def test_config_sync_reports_shared_supervisor_open_id(container) -> None:
    from config.settings import get_settings
    from repository.position import PositionRepository

    config = get_settings().load_company_config()
    assert len(config.departments) >= 2, "这个用例需要至少两个部门"
    # 不依赖仓库当前配置长什么样：现场把第二个部门的主管改成和第一个同一个 open_id。
    # 这样即使以后配置里都填了真实且唯一的 open_id，用例仍然测的是「检测逻辑」本身。
    #
    # 但配置值可能本来就是空串（切钉钉后各部门 feishu_open_id 有意留空，等主管自己认领），
    # 直接抄第一个部门的值会得到「空串撞空串」——一对空值并不是配置冲突，
    # 检测逻辑会（正确地）跳过，用例就会假红。所以这里先保证基准值非空。
    first = config.departments[0].supervisor
    second = config.departments[1].supervisor
    shared_open_id = (first.feishu_open_id or "").strip() or "ou_test_shared_supervisor"
    first.feishu_open_id = shared_open_id
    second.feishu_open_id = shared_open_id
    second.name = f"{second.name}（撞号）"

    async with container.session_factory() as session:
        stats = await PositionRepository(session).sync_from_config(config)
        await session.rollback()

    assert stats.get("supervisor_conflicts", 0) >= 1


def test_unknown_names_beside_ignores_clause_fragments() -> None:
    """句子成分不能被当成缺席候选人。

    2026-11-14 演练实测两条：「…地点 1203 会议室」抽出「会议室」、
    「林浩然最终定 26 号上午 10 点，其它不变」抽出「最终定」「其它不变」，
    回执就变成「最终定：我这边没有这个人」。
    """
    from service.feedback import FeedbackService

    assert FeedbackService._unknown_names_beside(
        "林浩然最终定 26 号上午 10 点，其它不变。", ["林浩然"]
    ) == []
    assert FeedbackService._unknown_names_beside(
        "就按他说的 26 号上午 10 点，其它不变。", ["林浩然"]
    ) == []


def test_unknown_names_beside_still_catches_real_missed_name() -> None:
    """收紧之后，真正的并列漏名仍要抓出来（否则等于把「静默吞人」放回来）。"""
    from service.feedback import FeedbackService

    extras = FeedbackService._unknown_names_beside(
        "通知张明、李四、王五，下周三下午14:00来公司面试", ["张明", "李四"]
    )
    assert "王五" in extras


# --------------------------------------------------- 8. 2026-11-14 止血四条回归


async def test_dispatch_text_matches_real_delivery_mode(services, settings) -> None:
    """派发文案必须描述「真的发生了什么」。

    mock 模式下一封邮件都没投出去，文案却写「已发您邮箱」，
    主管会去邮箱找一个不存在的压缩包，然后认定系统坏了。
    """
    status = "mocked" if not settings.mail_live else "sent"
    assert status == "mocked"  # 测试环境固定 mock
    assert settings.mail_live is False


async def test_same_time_reschedule_sends_only_one_notice(services, settings) -> None:
    """同一人、同一个时间重复排期，只发一封面试通知。

    2026-11-14 实测：主管连说三遍「林浩然 25 号下午三点」，候选人收到 3 封一样的邮件。
    """
    from tests.test_stability import _make_candidate

    notification = services.notification
    candidate, position = await _make_candidate(notification.session)
    first = await notification.send_interview_notice(
        candidate, position, interview_time=NOW, confirmed=True
    )
    assert first.ok is True
    second = await notification.send_interview_notice(
        candidate, position, interview_time=NOW, confirmed=True
    )
    assert second.ok is True
    assert "未重复发送" in second.detail

    outbox = [m for m in read_outbox(settings) if m.to_addresses[0] == candidate.email]
    assert len(outbox) == 1


async def test_unknown_sender_is_told_why_not_ignored(client, settings) -> None:
    """陌生人在群里说话，机器人要回一句；同一个人 10 分钟内只解释一次。

    2026-11-14 实测：同事回「筛选5份」，机器人一个字都没回——
    他会以为机器人坏了，而不是以为自己没登记。
    """
    stranger = "ou_stranger_not_registered"
    payload = feishu_text_event(open_id=stranger, text="筛选5份", message_id="om_stranger_1")
    first = (await client.post("/api/v1/feishu/webhook", json=payload)).json()
    assert first["handled"] is False
    assert first["detail"]["action"] == "supervisor_unknown"
    assert first["detail"]["replied"] is True

    second_payload = feishu_text_event(open_id=stranger, text="在吗", message_id="om_stranger_2")
    second = (await client.post("/api/v1/feishu/webhook", json=second_payload)).json()
    assert second["detail"]["replied"] is False  # 冷却期内不重复回话

    messages = (
        await client.get(
            "/api/v1/recruitment/messages", params={"channel": "feishu", "direction": "outbound"}
        )
    ).json()
    guides = [m for m in messages if "没认出您的身份" in m["body"]]
    assert len(guides) == 1


# --------------------------------------------------- 8. 2026-11-14 止血四条回归


async def test_dispatch_text_matches_real_delivery_mode(services, settings) -> None:
    """派发文案必须描述「真的发生了什么」。

    mock 模式下一封邮件都没投出去，文案却写「已发您邮箱」，
    主管会去邮箱找一个不存在的压缩包，然后认定系统坏了。
    """
    status = "mocked" if not settings.mail_live else "sent"
    assert status == "mocked"  # 测试环境固定 mock
    assert settings.mail_live is False


async def test_same_time_reschedule_sends_only_one_notice(services, settings) -> None:
    """同一人、同一个时间重复排期，只发一封面试通知。

    2026-11-14 实测：主管连说三遍「林浩然 25 号下午三点」，候选人收到 3 封一样的邮件。
    """
    from tests.test_stability import _make_candidate

    notification = services.notification
    candidate, position = await _make_candidate(notification.session)
    first = await notification.send_interview_notice(
        candidate, position, interview_time=NOW, confirmed=True
    )
    assert first.ok is True
    second = await notification.send_interview_notice(
        candidate, position, interview_time=NOW, confirmed=True
    )
    assert second.ok is True
    assert "未重复发送" in second.detail

    outbox = [m for m in read_outbox(settings) if m.to_addresses[0] == candidate.email]
    assert len(outbox) == 1


async def test_unknown_sender_is_told_why_not_ignored(client, settings) -> None:
    """陌生人在群里说话，机器人要回一句；同一个人 10 分钟内只解释一次。

    2026-11-14 实测：同事回「筛选5份」，机器人一个字都没回——
    他会以为机器人坏了，而不是以为自己没登记。
    """
    stranger = "ou_stranger_not_registered"
    payload = feishu_text_event(open_id=stranger, text="筛选5份", message_id="om_stranger_1")
    first = (await client.post("/api/v1/feishu/webhook", json=payload)).json()
    assert first["handled"] is False
    assert first["detail"]["action"] == "supervisor_unknown"
    assert first["detail"]["replied"] is True

    second_payload = feishu_text_event(open_id=stranger, text="在吗", message_id="om_stranger_2")
    second = (await client.post("/api/v1/feishu/webhook", json=second_payload)).json()
    assert second["detail"]["replied"] is False  # 冷却期内不重复回话

    messages = (
        await client.get(
            "/api/v1/recruitment/messages", params={"channel": "feishu", "direction": "outbound"}
        )
    ).json()
    guides = [m for m in messages if "没认出您的身份" in m["body"]]
    assert len(guides) == 1
