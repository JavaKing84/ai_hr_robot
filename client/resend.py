"""Resend 邮件适配器：webhook 验签、Receiving API、出站发送。

只依赖 httpx 与 svix，不引入 Resend SDK：字段以官方 API 文档为准，
便于锁定版本、mock 测试和替换。
"""

from __future__ import annotations

import base64
import json
import re
from datetime import datetime, timezone
from email.utils import parseaddr
from html import unescape
from typing import Any, Iterable, Mapping

import httpx

from client.mailbox import InboundEmail, MailAttachment, SendResult
from config.settings import Settings
from core.logging import get_logger, log_extra

logger = get_logger(__name__)

#: 附件上限：与简历解析链路的 20MB 约定一致，防止压缩包炸弹/内存打爆。
MAX_ATTACHMENT_BYTES = 20 * 1024 * 1024


class ResendError(RuntimeError):
    """Resend API 调用失败。"""


class WebhookVerificationError(RuntimeError):
    """Svix 验签失败（签名缺失/错误/时间戳过期）。"""


def verify_webhook(raw_body: bytes, headers: Mapping[str, str], secret: str) -> dict[str, Any]:
    """使用 Svix 官方库验证 Resend webhook，返回解析后的 payload。

    ``raw_body`` 必须是请求的原始 bytes，不能是 JSON parse 后重新序列化的结果。
    """
    if not secret:
        raise WebhookVerificationError("未配置 RESEND_WEBHOOK_SECRET")
    try:
        from svix.webhooks import Webhook
    except ImportError as exc:  # pragma: no cover - 依赖缺失时给出明确原因
        raise WebhookVerificationError("未安装 svix，无法验证 Resend webhook") from exc

    try:
        # 必须用原始 bytes 验签：先 decode 再验，遇到非 UTF-8 字节会被替换字符
        # 改写，签名明明是对的也会判失败。svix 的 verify 支持 bytes，只做校验，
        # 返回 None；解析 JSON 由调用方完成。
        Webhook(secret).verify(raw_body, dict(headers))
        parsed = json.loads(raw_body)
    except Exception as exc:  # noqa: BLE001 - svix 的异常类型随版本变化
        raise WebhookVerificationError(f"签名验证失败：{type(exc).__name__}") from exc
    return parsed


def _strip_html(value: str) -> str:
    text = re.sub(r"(?is)<(script|style).*?>.*?</\1>", " ", value or "")
    text = re.sub(r"(?s)<[^>]+>", " ", text)
    return unescape(re.sub(r"\s+", " ", text)).strip()


def _parse_refs(value: str) -> list[str]:
    return [item.strip() for item in re.findall(r"<[^>]+>", value or "") if item.strip()]


class ResendClient:
    def __init__(self, settings: Settings, *, client: httpx.AsyncClient | None = None) -> None:
        self.settings = settings
        self._client = client

    def _httpx(self) -> httpx.AsyncClient:
        if self._client is None:
            self._client = httpx.AsyncClient(timeout=20.0)
        return self._client

    async def aclose(self) -> None:
        if self._client is not None:
            await self._client.aclose()
            self._client = None

    @property
    def _headers(self) -> dict[str, str]:
        key = (self.settings.resend_api_key or "").strip()
        if not key:
            raise ResendError("未配置 RESEND_API_KEY")
        return {"Authorization": f"Bearer {key}"}

    async def get_received_email(self, email_id: str) -> dict[str, Any]:
        url = f"{self.settings.resend_api_base.rstrip('/')}/emails/receiving/{email_id}"
        response = await self._httpx().get(url, headers=self._headers)
        if response.status_code >= 400:
            raise ResendError(f"读取收件失败 HTTP {response.status_code}: {response.text[:200]}")
        return response.json()

    async def list_attachments(self, email_id: str) -> list[dict[str, Any]]:
        url = f"{self.settings.resend_api_base.rstrip('/')}/emails/receiving/{email_id}/attachments"
        response = await self._httpx().get(url, headers=self._headers, params={"limit": 100})
        if response.status_code >= 400:
            raise ResendError(f"读取附件列表失败 HTTP {response.status_code}: {response.text[:200]}")
        payload = response.json()
        data = payload.get("data") if isinstance(payload, dict) else None
        return list(data or [])

    async def download_attachment(self, attachment: dict[str, Any]) -> MailAttachment:
        url = str(attachment.get("download_url") or "")
        filename = str(attachment.get("filename") or "attachment.bin")
        content_type = str(attachment.get("content_type") or "application/octet-stream")
        if not url:
            raise ResendError(f"附件 {filename} 没有 download_url")
        # 边读边计数：先整包读进内存再判断大小，遇到超大附件/压缩包炸弹时
        # 内存已经吃掉了，限制形同虚设。
        chunks: list[bytes] = []
        total = 0
        async with self._httpx().stream("GET", url) as response:
            if response.status_code >= 400:
                raise ResendError(f"下载附件失败 HTTP {response.status_code}: {filename}")
            async for chunk in response.aiter_bytes():
                total += len(chunk)
                if total > MAX_ATTACHMENT_BYTES:
                    raise ResendError(
                        f"附件超过 {MAX_ATTACHMENT_BYTES // 1024 // 1024}MB：{filename}"
                    )
                chunks.append(chunk)
        return MailAttachment(filename=filename, content_type=content_type, data=b"".join(chunks))

    async def fetch_inbound(self, email_id: str) -> InboundEmail:
        """把 Resend 收件详情转换成项目统一的 InboundEmail。"""
        detail = await self.get_received_email(email_id)
        headers = {str(k).lower(): str(v) for k, v in (detail.get("headers") or {}).items()}
        from_name, from_address = parseaddr(headers.get("from") or detail.get("from") or "")
        message_id = str(detail.get("message_id") or headers.get("message-id") or "").strip()
        if not message_id:
            message_id = f"<{email_id}@resend.local>"
        text = detail.get("text") or _strip_html(str(detail.get("html") or ""))
        created = str(detail.get("created_at") or "")
        try:
            received_at = datetime.fromisoformat(created.replace("Z", "+00:00")).astimezone(
                timezone.utc
            ).replace(tzinfo=None)
        except ValueError:
            received_at = datetime.now(timezone.utc).replace(tzinfo=None)

        attachments: list[MailAttachment] = []
        for meta in await self.list_attachments(email_id):
            attachments.append(await self.download_attachment(meta))

        return InboundEmail(
            message_id=message_id,
            subject=str(detail.get("subject") or ""),
            from_address=(from_address or str(detail.get("from") or "")).strip().lower(),
            from_name=from_name,
            to_addresses=[str(x) for x in (detail.get("to") or [])],
            cc_addresses=[str(x) for x in (detail.get("cc") or [])],
            in_reply_to=headers.get("in-reply-to", ""),
            references=_parse_refs(headers.get("references", "")),
            body_text=text,
            body_html=str(detail.get("html") or ""),
            received_at=received_at,
            attachments=attachments,
        )

    async def send_email(
        self,
        *,
        to: Iterable[str],
        subject: str,
        body_text: str,
        body_html: str = "",
        message_id: str = "",
        in_reply_to: str = "",
        references: Iterable[str] = (),
        reply_to: str = "",
        attachments: Iterable[MailAttachment] = (),
        cc: Iterable[str] = (),
    ) -> SendResult:
        recipients = [addr for addr in to if addr]
        if not recipients:
            return SendResult(ok=False, mode="resend", error="收件人为空")
        payload: dict[str, Any] = {
            "from": self.settings.resend_from_address,
            "to": recipients,
            "subject": subject,
            "text": body_text,
        }
        if body_html:
            payload["html"] = body_html
        cc_list = [addr for addr in cc if addr]
        if cc_list:
            payload["cc"] = cc_list
        if reply_to:
            payload["reply_to"] = reply_to
        headers: dict[str, str] = {}
        if message_id:
            headers["Message-ID"] = message_id
        if in_reply_to:
            headers["In-Reply-To"] = in_reply_to
        refs = [item for item in references if item]
        if refs:
            headers["References"] = " ".join(refs)
        if headers:
            payload["headers"] = headers
        files = []
        for item in attachments:
            if not item.data:
                continue
            files.append(
                {
                    "filename": item.filename,
                    "content": base64.b64encode(item.data).decode("ascii"),
                }
            )
        if files:
            payload["attachments"] = files

        url = f"{self.settings.resend_api_base.rstrip('/')}/emails"
        try:
            response = await self._httpx().post(url, headers=self._headers, json=payload)
        except Exception as exc:  # noqa: BLE001 - 网络错误返回失败结果
            return SendResult(ok=False, mode="resend", error=f"{type(exc).__name__}: {exc}"[:200])
        if response.status_code >= 400:
            return SendResult(
                ok=False,
                mode="resend",
                error=f"HTTP {response.status_code}: {response.text[:200]}",
            )
        body = response.json() if response.content else {}
        logger.info(
            "resend.send_ok",
            extra=log_extra(to=recipients, subject=subject[:60], id=body.get("id")),
        )
        return SendResult(
            ok=True,
            mode="resend",
            message_id=str(body.get("id") or message_id),
        )


__all__ = [
    "MAX_ATTACHMENT_BYTES",
    "ResendClient",
    "ResendError",
    "WebhookVerificationError",
    "verify_webhook",
]
