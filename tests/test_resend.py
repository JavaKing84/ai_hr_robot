"""Resend 入站链路：验签、幂等、状态机（外部 API 全部 mock）。"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import pytest
from svix.webhooks import Webhook

from client.mailbox import InboundEmail
from client.resend import WebhookVerificationError, verify_webhook
from config.settings import Settings

SECRET = "whsec_" + "MfKQ9r8GKYqrTwjUPD8ILPZIo2LaLaSw"


def _signed(payload: dict) -> tuple[bytes, dict[str, str]]:
    raw = json.dumps(payload, ensure_ascii=False, separators=(",", ":")).encode("utf-8")
    msg_id = "msg_test_resend_1"
    timestamp = datetime.now(timezone.utc)
    signature = Webhook(SECRET).sign(msg_id, timestamp, raw.decode("utf-8"))
    headers = {
        "svix-id": msg_id,
        "svix-timestamp": str(int(timestamp.timestamp())),
        "svix-signature": signature,
        "content-type": "application/json",
    }
    return raw, headers


def test_verify_webhook_accepts_valid_signature() -> None:
    raw, headers = _signed({"type": "email.received", "data": {"email_id": "e1"}})
    payload = verify_webhook(raw, headers, SECRET)
    assert payload["type"] == "email.received"


def test_verify_webhook_rejects_tampered_body() -> None:
    raw, headers = _signed({"type": "email.received", "data": {"email_id": "e1"}})
    tampered = raw.replace(b"e1", b"e2")
    with pytest.raises(WebhookVerificationError):
        verify_webhook(tampered, headers, SECRET)


def test_verify_webhook_requires_secret() -> None:
    raw, headers = _signed({"type": "email.received"})
    with pytest.raises(WebhookVerificationError):
        verify_webhook(raw, headers, "")


async def test_enqueue_is_idempotent(container) -> None:
    from service.resend_inbound import ResendInboundService

    payload = {
        "type": "email.received",
        "data": {"email_id": "email-1", "message_id": "<m1@test>"},
    }
    async with container.session_factory() as session:
        service = ResendInboundService(session, container)
        first = await service.enqueue(payload, event_id="evt-1")
        second = await service.enqueue(payload, event_id="evt-1")
        await service.aclose()
    assert first is not None
    assert second is None


async def test_process_event_marks_processed(container, monkeypatch) -> None:
    from service import resend_inbound

    class FakeClient:
        def __init__(self, settings):
            self.settings = settings

        async def fetch_inbound(self, email_id: str) -> InboundEmail:
            return InboundEmail(
                message_id="<unknown-1@test>",
                subject="hello",
                from_address="stranger@example.com",
                body_text="你好",
            )

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(resend_inbound, "ResendClient", FakeClient)
    async with container.session_factory() as session:
        service = resend_inbound.ResendInboundService(session, container)
        event = await service.enqueue(
            {"type": "email.received", "data": {"email_id": "email-2"}},
            event_id="evt-2",
        )
        assert event is not None
        status = await service.process_event(event)
        await service.aclose()
    assert status == "processed"


async def test_failed_event_counts_one_attempt_per_call(container, monkeypatch) -> None:
    """一次失败只能记一次尝试，否则 5 次上限实际 3 次就进 dead。"""
    from service import resend_inbound

    class BoomClient:
        def __init__(self, settings):
            self.settings = settings

        async def fetch_inbound(self, email_id: str) -> InboundEmail:
            raise RuntimeError("network down")

        async def aclose(self) -> None:
            return None

    monkeypatch.setattr(resend_inbound, "ResendClient", BoomClient)
    async with container.session_factory() as session:
        service = resend_inbound.ResendInboundService(session, container)
        event = await service.enqueue(
            {"type": "email.received", "data": {"email_id": "email-boom"}},
            event_id="evt-boom",
        )
        assert event is not None
        first = await service.process_event(event)
        second = await service.process_event(event)
        await session.refresh(event)
        assert first == "retryable"
        assert second == "retryable"
        assert event.attempts == 2, "两次失败应只累计 2 次尝试"
        await service.aclose()


async def test_download_attachment_rejects_oversize(monkeypatch) -> None:
    import httpx

    from client import resend as resend_module
    from client.resend import ResendClient, ResendError

    monkeypatch.setattr(resend_module, "MAX_ATTACHMENT_BYTES", 4)
    transport = httpx.MockTransport(lambda request: httpx.Response(200, content=b"12345"))
    client = ResendClient(
        Settings(_env_file=None, resend_api_key="re_test"),
        client=httpx.AsyncClient(transport=transport),
    )
    with pytest.raises(ResendError, match="超过"):
        await client.download_attachment(
            {"download_url": "https://files.example.com/a", "filename": "a.bin"}
        )
    await client.aclose()


async def test_fetch_inbound_maps_headers_and_attachments(monkeypatch) -> None:
    from client.mailbox import MailAttachment
    from client.resend import ResendClient

    client = ResendClient(Settings(_env_file=None, resend_api_key="re_test"))

    async def fake_detail(email_id: str) -> dict:
        return {
            "id": email_id,
            "created_at": "2026-12-10T10:00:00Z",
            "from": "boss@corp.example.com",
            "to": ["hr@corp.example.com"],
            "cc": [],
            "subject": "回复：简历包",
            "text": "请通知张三，下周三下午 14:00 面试",
            "headers": {
                "from": "张总 <boss@corp.example.com>",
                "message-id": "<reply-1@corp.example.com>",
                "in-reply-to": "<root-1@corp.example.com>",
                "references": "<root-1@corp.example.com>",
            },
            "attachments": [],
        }

    async def fake_attachments(email_id: str) -> list[dict]:
        return [{"filename": "cv.pdf", "content_type": "application/pdf", "download_url": "http://x"}]

    async def fake_download(meta: dict) -> MailAttachment:
        return MailAttachment(filename=meta["filename"], data=b"pdf")

    monkeypatch.setattr(client, "get_received_email", fake_detail)
    monkeypatch.setattr(client, "list_attachments", fake_attachments)
    monkeypatch.setattr(client, "download_attachment", fake_download)

    email = await client.fetch_inbound("e1")
    assert email.from_address == "boss@corp.example.com"
    assert email.from_name == "张总"
    assert email.message_id == "<reply-1@corp.example.com>"
    assert email.in_reply_to == "<root-1@corp.example.com>"
    assert email.references == ["<root-1@corp.example.com>"]
    assert email.attachments and email.attachments[0].filename == "cv.pdf"
    await client.aclose()


async def test_webhook_rejects_bad_signature(client) -> None:
    response = await client.post(
        "/api/v1/webhooks/resend",
        content=b'{"type":"email.received"}',
        headers={
            "svix-id": "msg-bad",
            "svix-timestamp": str(int(datetime.now(timezone.utc).timestamp())),
            "svix-signature": "v1,bad",
        },
    )
    assert response.status_code == 401


async def test_webhook_accepts_valid_and_queues(client, monkeypatch) -> None:
    """合法签名 → 202；后台处理被替换为 no-op，只验证入队。"""
    import api.v1.resend as route

    called: list[int] = []

    async def fake_process(event_id: int) -> None:
        called.append(event_id)

    monkeypatch.setattr(route, "_process_event", fake_process)
    # 路由读的是当前容器 settings；直接改测试容器的密钥。
    from core.deps import get_container

    get_container().settings.resend_webhook_secret = SECRET

    raw, headers = _signed(
        {
            "type": "email.received",
            "created_at": "2026-12-10T00:00:00Z",
            "data": {"email_id": "email-3", "message_id": "<m3@test>"},
        }
    )
    response = await client.post("/api/v1/webhooks/resend", content=raw, headers=headers)
    assert response.status_code == 202, response.text
    assert response.json()["queued"] is True
