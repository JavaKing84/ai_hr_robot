"""P0-C：主管在飞书里直接发简历文件。

保护的不变量：
- 文件消息能落到 ``ingestion.ingest_resume_bytes``，来源标记为 ``feishu_file``；
- 新入库的人**不进入本轮排期池**：同条消息里点名他只回「下一轮派发后可约」；
- 重复、空文件、不支持格式、超大、下载失败都只回一句话，回调永远 200；
- 入库抛异常时不冒泡成 500。
"""

from __future__ import annotations

import json
import uuid
from datetime import datetime

from sqlalchemy import select
from api.v1.feishu import _file_key, _file_name, _file_size
from model.candidate import Candidate, CandidateStatus
from model.message import Channel, Direction, Message
from schema.message import InboundMessage
from tests.conftest import resume_text

NOW = datetime(2026, 11, 20, 10, 0, 0)
SUPERVISOR = "ou_mock_zhangwei"


def _file_event(
    *,
    filename: str = "张明-高级后端工程师.txt",
    file_key: str = "file_v1_test",
    file_size: int = 1024,
    message_id: str | None = None,
) -> dict:
    return {
        "schema": "2.0",
        "header": {
            "event_id": uuid.uuid4().hex,
            "event_type": "im.message.receive_v1",
            "create_time": str(int(datetime.now().timestamp() * 1000)),
            "token": "",
        },
        "event": {
            "sender": {"sender_id": {"open_id": SUPERVISOR}, "sender_type": "user"},
            "message": {
                "message_id": message_id or f"om_file_{uuid.uuid4().hex[:10]}",
                "chat_id": "oc_test_1",
                "message_type": "file",
                "content": json.dumps(
                    {"file_key": file_key, "file_name": filename, "file_size": file_size},
                    ensure_ascii=False,
                ),
            },
        },
    }


def _inbound(*, text: str = "", message_id: str | None = None) -> InboundMessage:
    return InboundMessage(
        channel="feishu",
        sender_id=SUPERVISOR,
        sender_name="张伟",
        text=text,
        message_id=message_id or f"om_file_{uuid.uuid4().hex[:10]}",
        received_at=NOW,
    )


def test_file_meta_parsing() -> None:
    payload = _file_event(filename="a.pdf", file_key="fk", file_size=2048)
    assert _file_key(payload) == "fk"
    assert _file_name(payload) == "a.pdf"
    assert _file_size(payload) == 2048
    # 文本消息不能被当成文件
    payload["event"]["message"]["message_type"] = "text"
    assert _file_key(payload) == ""
    assert _file_name(payload) == ""
    assert _file_size(payload) == 0


async def test_webhook_file_ingested(client, container, monkeypatch) -> None:
    """Webhook 收到 txt 简历 → 入库 → 回执；不回「没有这个人」。"""
    calls: list[tuple[str, str, str]] = []

    async def fake_download(message_id: str, file_key: str, *, resource_type: str = "file") -> bytes:
        calls.append((message_id, file_key, resource_type))
        return resume_text().encode("utf-8")

    monkeypatch.setattr(container.feishu, "download_resource", fake_download)

    response = await client.post(
        "/api/v1/feishu/webhook", json=_file_event(filename="张明.txt")
    )
    assert response.status_code == 200
    detail = response.json()["detail"]
    assert detail["action"] == "resume_file_ingested"
    assert "已收到「张明」的简历" in detail["reply"]
    assert "下一轮派发后可约" in detail["reply"]
    assert calls and calls[0][2] == "file"

    async with container.session_factory() as session:
        rows = (await session.execute(select(Candidate).where(Candidate.name == "张明"))).scalars().all()
    assert len(rows) == 1
    assert rows[0].source == "feishu_file"
    assert rows[0].position_code == "backend_senior"


async def test_webhook_duplicate_file_not_reingested(client, container, monkeypatch) -> None:
    async def fake_download(message_id: str, file_key: str, *, resource_type: str = "file") -> bytes:
        return resume_text().encode("utf-8")

    monkeypatch.setattr(container.feishu, "download_resource", fake_download)

    first = await client.post("/api/v1/feishu/webhook", json=_file_event(filename="张明.txt"))
    assert first.status_code == 200
    second = await client.post("/api/v1/feishu/webhook", json=_file_event(filename="张明.txt"))
    assert second.status_code == 200
    assert "之前已经收过这份简历" in second.json()["detail"]["reply"]

    async with container.session_factory() as session:
        rows = (await session.execute(select(Candidate).where(Candidate.name == "张明"))).scalars().all()
    assert len(rows) == 1


async def test_webhook_rejects_unsupported_suffix_without_download(
    client, container, monkeypatch
) -> None:
    called = False

    async def fake_download(message_id: str, file_key: str, *, resource_type: str = "file") -> bytes:
        nonlocal called
        called = True
        return b"should not download"

    monkeypatch.setattr(container.feishu, "download_resource", fake_download)

    response = await client.post(
        "/api/v1/feishu/webhook", json=_file_event(filename="病毒.exe", file_size=10)
    )
    assert response.status_code == 200
    detail = response.json()["detail"]
    assert detail["action"] == "resume_file_rejected"
    assert "不支持" in detail["reply"]
    assert called is False


async def test_webhook_rejects_oversize_without_download(client, container, monkeypatch) -> None:
    called = False

    async def fake_download(message_id: str, file_key: str, *, resource_type: str = "file") -> bytes:
        nonlocal called
        called = True
        return b"x"

    monkeypatch.setattr(container.feishu, "download_resource", fake_download)

    response = await client.post(
        "/api/v1/feishu/webhook",
        json=_file_event(filename="张明.pdf", file_size=21 * 1024 * 1024),
    )
    assert response.status_code == 200
    assert "超过 20MB" in response.json()["detail"]["reply"]
    assert called is False


async def test_webhook_download_failure_is_not_500(client, container, monkeypatch) -> None:
    async def blowing_up(message_id: str, file_key: str, *, resource_type: str = "file") -> bytes:
        raise RuntimeError("network down")

    monkeypatch.setattr(container.feishu, "download_resource", blowing_up)

    response = await client.post("/api/v1/feishu/webhook", json=_file_event(filename="张明.pdf"))
    assert response.status_code == 200
    detail = response.json()["detail"]
    assert detail["action"] == "resume_file_rejected"
    assert "下载失败" in detail["reply"]


async def test_empty_file_is_rejected(services) -> None:
    outcome = await services.feedback.handle_file(_inbound(), b"", "张明.pdf")
    assert outcome.action == "resume_file_rejected"
    assert "空的" in outcome.reply_text


async def test_ingest_exception_is_caught(services, monkeypatch) -> None:
    async def exploding(*args, **kwargs):
        raise RuntimeError("boom")

    monkeypatch.setattr(services.ingestion, "ingest_resume_bytes", exploding)

    outcome = await services.feedback.handle_file(
        _inbound(), resume_text().encode("utf-8"), "张明.txt"
    )
    assert outcome.action == "resume_file_rejected"
    assert "入库失败" in outcome.reply_text


async def test_handle_file_message_downloads_and_ingests(services) -> None:
    """主动拉群与 webhook 共用入口：校验通过后下载并入库。"""
    inbound = _inbound()
    calls: list[tuple[str, str]] = []

    async def download(message_id: str, file_key: str) -> bytes:
        calls.append((message_id, file_key))
        return resume_text().encode("utf-8")

    outcome = await services.feedback.handle_file_message(
        inbound, file_key="fk_test", filename="张明.txt", size=1024, download=download
    )

    assert outcome.action == "resume_file_ingested"
    assert calls == [(inbound.message_id, "fk_test")]
    items, _ = await services.candidates.search(name="张明")
    assert len(items) == 1


async def test_handle_file_message_rejects_before_download(services) -> None:
    called = False

    async def download(message_id: str, file_key: str) -> bytes:
        nonlocal called
        called = True
        return b"x"

    outcome = await services.feedback.handle_file_message(
        _inbound(), file_key="fk_test", filename="病毒.exe", size=10, download=download
    )

    assert outcome.action == "resume_file_rejected"
    assert called is False


async def test_new_candidate_named_in_same_message_is_not_scheduled(services) -> None:
    """红线：发简历 + 「通知张明面试」→ 只入库，不回执排期。"""
    inbound = _inbound(text="请通知张明，下周三下午 14:00 来公司面试")
    outcome = await services.feedback.handle_file(
        inbound, resume_text().encode("utf-8"), "张明.txt"
    )

    assert outcome.action == "resume_file_ingested"
    assert outcome.detail.get("deferred") is True
    assert "下一轮派发后可约" in outcome.reply_text

    items, _ = await services.candidates.search(name="张明")
    assert len(items) == 1
    assert items[0].status not in (
        CandidateStatus.DISPATCHED,
        CandidateStatus.SUPERVISOR_FEEDBACK,
        CandidateStatus.INTERVIEW_NOTIFIED,
        CandidateStatus.INTERVIEW_PENDING_CONFIRM,
    )
    # 没有生成任何面试通知（出站消息里不出现面试安排）
    outbound = (
        await services.session.execute(
            select(Message).where(
                Message.channel == Channel.FEISHU, Message.direction == Direction.OUTBOUND
            )
        )
    ).scalars().all()
    assert not any("面试通知" in (m.body or "") for m in outbound)


async def test_separate_text_message_explains_new_candidate(services) -> None:
    """先发文件、再单独说「通知张明面试」：解释成「已入库，下一轮派发后可约」。"""
    await services.feedback.handle_file(
        _inbound(), resume_text().encode("utf-8"), "张明.txt"
    )

    outcome = await services.feedback.handle(
        _inbound(text="请通知张明，下周三下午 14:00 来公司面试")
    )
    assert "已入库，下一轮派发后可约" in outcome.reply_text
