"""钉钉客户端：企业内部应用机器人。

**为什么返回类型还叫 ``FeishuSendResult``**：业务层（``notification.py`` /
``ingestion.py``）只读 ``.ok / .mode / .message_id / .error`` 四个字段，复用同一个
结果类型可以让「换平台」对业务层完全透明——属性名不变、类型不变、判断分支不变。
等真有第三个平台要接时再抽公共基类；现在抽就是为重构而重构。

**身份映射（最容易搞混的一处）**

======================  ==========================================
飞书那边叫什么          钉钉这边实际是什么
======================  ==========================================
``open_id``             **staffId**（企业内 userId，后台通讯录可见）
``chat_id``             **openConversationId**（群会话 ID，由入站事件带回）
======================  ==========================================

业务层的方法签名沿用 ``open_id`` / ``chat_id`` 这两个参数名（不动业务代码的代价），
但传进来的值在钉钉这边就是 userId / conversationId。好处是钉钉比飞书省事：
飞书的 ``chat_id`` 要人抄进 ``.env``，钉钉的群 ID 跟着第一条消息自己回来。

**两种模式**：``DINGTALK_MODE=live`` 真调开放平台；``mock`` 不发网络请求，
只返回合成 message_id（与飞书 mock 同一套约定，演练时不会真的发到群里）。
"""

from __future__ import annotations

import asyncio
import json
import time
import uuid
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

import httpx

from client.feishu import FeishuSendResult
from config.settings import Settings
from core.exceptions import ConfigurationError
from core.logging import get_logger, log_extra
from schema.message import Attachment, InboundMessage

logger = get_logger(__name__)

API_BASE = "https://api.dingtalk.com"
OAPI_BASE = "https://oapi.dingtalk.com"

#: Stream 长连接订阅的机器人消息 topic（Step 2 接长连接时用）
STREAM_TOPIC_BOT_MESSAGE = "/v1.0/im/bot/messages/get"

#: sampleFile 的 fileType 只认这几种，其余一律按 file 传（fileName 带扩展名即可）
_FILE_TYPE_BY_SUFFIX = {
    ".zip": "zip",
    ".pdf": "pdf",
    ".doc": "doc",
    ".docx": "docx",
    ".xls": "xls",
    ".xlsx": "xlsx",
    ".ppt": "ppt",
    ".pptx": "pptx",
    ".rar": "rar",
}

#: 群消息在被 @ 时，正文里会残留「@机器人名」这段文本，解析前先剔掉
_AT_PREFIX_HINTS = ("@", "＠")


class DingTalkClient:
    """与 ``FeishuClient`` 同名方法的钉钉实现（鸭子类型，业务层不感知）。"""

    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self._http: httpx.AsyncClient | None = None
        self._token = ""
        self._token_expire_at = 0.0
        self._token_lock = asyncio.Lock()
        #: 运行时学到的群会话 ID。钉钉没有「把群 ID 写进配置」这一步，
        #: 第一次在群里 @机器人 时它就跟着事件回来了，这里先记住，进程内可用。
        self._learned_chat_id = ""

    # ------------------------------------------------------------ 基础装配
    @property
    def mode(self) -> str:
        return self.settings.dingtalk_mode

    @property
    def live(self) -> bool:
        return self.settings.dingtalk_live

    def _require_credentials(self) -> None:
        missing = [
            key
            for key, value in (
                ("DINGTALK_APP_KEY", self.settings.dingtalk_app_key),
                ("DINGTALK_APP_SECRET", self.settings.dingtalk_app_secret),
            )
            if not (value or "").strip()
        ]
        if missing:
            raise ConfigurationError(
                "缺少 " + " / ".join(missing) + "，无法使用 DINGTALK_MODE=live"
            )

    def _client(self) -> httpx.AsyncClient:
        if self._http is None:
            self._http = httpx.AsyncClient(timeout=httpx.Timeout(15.0, connect=5.0))
        return self._http

    async def aclose(self) -> None:
        if self._http is not None:
            await self._http.aclose()
            self._http = None

    # ------------------------------------------------------------ access_token
    def _invalidate_token(self) -> None:
        self._token = ""
        self._token_expire_at = 0.0

    async def _access_token(self) -> str:
        """企业内应用 accessToken，有效期约 7200 秒，本地缓存到过期前 5 分钟。"""
        if self._token and time.time() < self._token_expire_at - 300:
            return self._token
        async with self._token_lock:
            if self._token and time.time() < self._token_expire_at - 300:
                return self._token
            self._require_credentials()
            try:
                response = await self._client().post(
                    f"{API_BASE}/v1.0/oauth2/accessToken",
                    json={
                        "appKey": self.settings.dingtalk_app_key,
                        "appSecret": self.settings.dingtalk_app_secret,
                    },
                )
            except httpx.HTTPError as exc:
                raise ConfigurationError(f"获取钉钉 accessToken 失败：{type(exc).__name__}: {exc}") from exc
            if response.status_code >= 400:
                raise ConfigurationError(
                    f"获取钉钉 accessToken 失败：HTTP {response.status_code} {response.text[:200]}"
                )
            payload = response.json()
            token = str(payload.get("accessToken") or "").strip()
            if not token:
                raise ConfigurationError(f"钉钉返回的 accessToken 为空：{payload}")
            self._token = token
            self._token_expire_at = time.time() + float(payload.get("expireIn") or 7200)
            return token

    # ------------------------------------------------------------ 出站：统一入口
    async def push_text(self, open_id: str, text: str) -> FeishuSendResult:
        """按 ``DINGTALK_PUSH_TARGET`` 决定发群还是发个人单聊。

        与飞书保持同一语义：默认 group。钉钉的群 ID 需要入站消息带回或显式配置，
        拿不到时退回单聊并把原因写进日志，避免整条业务链因为一个群 ID 卡死。
        """
        if self.settings.dingtalk_group_push:
            chat = (self.settings.dingtalk_chat_id or self._learned_chat_id or "").strip()
            if chat:
                return await self._send_group_text(chat, text)
            logger.warning(
                "dingtalk.push_text.no_chat_fallback_user",
                extra=log_extra(user=open_id),
            )
        return await self.send_text(open_id, text)

    async def push_text_to_chat(self, chat_id: str, text: str) -> FeishuSendResult:
        """按「会话」发：部门群、HR 群都走这里。调用方已算好该发哪个群。"""
        chat = (chat_id or "").strip()
        if not chat:
            return FeishuSendResult(ok=False, mode=self.mode, error="缺少群会话 ID")
        return await self._send_group_text(chat, text)

    async def push_file(
        self,
        open_id: str,
        file_path: str | Path,
        *,
        file_name: str | None = None,
        chat_id: str = "",
    ) -> FeishuSendResult:
        if (chat_id or "").strip():
            return await self.send_group_file(file_path, file_name=file_name, chat_id=chat_id)
        return await self.send_file(open_id, file_path, file_name=file_name)

    # ------------------------------------------------------------ 出站：群
    async def send_group_text(self, text: str, *, at_all: bool = False) -> FeishuSendResult:
        chat = (self.settings.dingtalk_chat_id or self._learned_chat_id or "").strip()
        if not chat:
            return FeishuSendResult(
                ok=False,
                mode=self.mode,
                error=(
                    "没有可用的群会话 ID：钉钉群 ID 由首次入站消息自动带回，"
                    "先让人在群里 @机器人 说一句话，或配置 DINGTALK_CHAT_ID"
                ),
            )
        return await self._send_group_text(chat, text, at_all=at_all)

    async def send_group_file(
        self,
        file_path: str | Path,
        *,
        file_name: str | None = None,
        chat_id: str = "",
    ) -> FeishuSendResult:
        chat = (chat_id or self.settings.dingtalk_chat_id or self._learned_chat_id or "").strip()
        if not chat:
            return FeishuSendResult(
                ok=False,
                mode=self.mode,
                error="缺少群会话 ID，无法发送文件（钉钉群 ID 需由首次入站消息带回）",
            )
        return await self._send_file_to(chat=chat, file_path=file_path, file_name=file_name)

    # ------------------------------------------------------------ 出站：单聊
    async def send_text(self, open_id: str, text: str) -> FeishuSendResult:
        user = (open_id or "").strip()
        if not user:
            return FeishuSendResult(ok=False, mode=self.mode, error="缺少接收人 userId")
        if not self.live:
            message_id = f"mock-dingtalk-user-{uuid.uuid4().hex[:16]}"
            logger.info(
                "dingtalk.mock.send_text",
                extra=log_extra(user=user, chars=len(text), message_id=message_id),
            )
            return FeishuSendResult(ok=True, mode="mock", message_id=message_id)

        self._require_credentials()
        return await self._post_robot(
            path="/v1.0/robot/oToMessages/batchSend",
            payload={
                "robotCode": self.settings.dingtalk_robot_code_value,
                "userIds": [user],
                "msgKey": "sampleText",
                "msgParam": json.dumps({"content": text}, ensure_ascii=False),
            },
            kind="text",
        )

    async def send_file(
        self, open_id: str, file_path: str | Path, *, file_name: str | None = None
    ) -> FeishuSendResult:
        user = (open_id or "").strip()
        if not user:
            return FeishuSendResult(ok=False, mode=self.mode, error="缺少接收人 userId")
        if not self.live:
            message_id = f"mock-dingtalk-file-{uuid.uuid4().hex[:16]}"
            logger.info(
                "dingtalk.mock.send_file",
                extra=log_extra(user=user, path=str(file_path), message_id=message_id),
            )
            return FeishuSendResult(ok=True, mode="mock", message_id=message_id)
        return await self._send_file_to(user=user, file_path=file_path, file_name=file_name)

    # ------------------------------------------------------------ 出站：底层
    async def _send_group_text(
        self, chat: str, text: str, *, at_all: bool = False
    ) -> FeishuSendResult:
        if not self.live:
            message_id = f"mock-dingtalk-chat-{uuid.uuid4().hex[:16]}"
            logger.info(
                "dingtalk.mock.send_group_text",
                extra=log_extra(chat_id=chat, chars=len(text), message_id=message_id),
            )
            return FeishuSendResult(ok=True, mode="mock", message_id=message_id)

        self._require_credentials()
        params: dict[str, Any] = {"content": text}
        mentions = self.settings.dingtalk_mention_users
        if mentions:
            params["atUserIds"] = mentions
        if at_all:
            params["atAll"] = True
        return await self._post_robot(
            path="/v1.0/robot/groupMessages/send",
            payload={
                "robotCode": self.settings.dingtalk_robot_code_value,
                "openConversationId": chat,
                "msgKey": "sampleText",
                "msgParam": json.dumps(params, ensure_ascii=False),
            },
            kind="group_text",
        )

    async def _send_file_to(
        self,
        *,
        chat: str = "",
        user: str = "",
        file_path: str | Path,
        file_name: str | None = None,
    ) -> FeishuSendResult:
        path = Path(file_path)
        name = (file_name or path.name or "file").strip()
        if not self.live:
            message_id = f"mock-dingtalk-file-{uuid.uuid4().hex[:16]}"
            logger.info(
                "dingtalk.mock.send_file",
                extra=log_extra(chat_id=chat, user=user, name=name, message_id=message_id),
            )
            return FeishuSendResult(ok=True, mode="mock", message_id=message_id)

        self._require_credentials()
        try:
            media_id = await self._upload_media(path, name)
        except (httpx.HTTPError, ConfigurationError, OSError) as exc:
            logger.warning(
                "dingtalk.upload_failed",
                extra=log_extra(name=name, error=f"{type(exc).__name__}: {exc}"),
            )
            return FeishuSendResult(ok=False, mode=self.mode, error=f"媒体上传失败：{exc}")

        file_type = _FILE_TYPE_BY_SUFFIX.get(path.suffix.lower(), "file")
        msg_param = json.dumps(
            {"mediaId": media_id, "fileName": name, "fileType": file_type},
            ensure_ascii=False,
        )
        if chat:
            return await self._post_robot(
                path="/v1.0/robot/groupMessages/send",
                payload={
                    "robotCode": self.settings.dingtalk_robot_code_value,
                    "openConversationId": chat,
                    "msgKey": "sampleFile",
                    "msgParam": msg_param,
                },
                kind="group_file",
            )
        return await self._post_robot(
            path="/v1.0/robot/oToMessages/batchSend",
            payload={
                "robotCode": self.settings.dingtalk_robot_code_value,
                "userIds": [user],
                "msgKey": "sampleFile",
                "msgParam": msg_param,
            },
            kind="user_file",
        )

    async def _upload_media(self, path: Path, name: str) -> str:
        """上传到钉钉媒体库，返回 media_id。

        注意走的是**旧版域名** ``oapi.dingtalk.com/media/upload``（新版 v1.0 没有
        上传接口），参数用 query 里的 access_token，返回体是 ``errcode/media_id``
        而不是 HTTP 状态码——两个接口风格不一致，别按新版的习惯判断成功。
        """
        if not path.exists():
            raise ConfigurationError(f"文件不存在：{path}")
        token = await self._access_token()
        with path.open("rb") as handle:
            files = {"media": (name, handle, "application/octet-stream")}
            response = await self._client().post(
                f"{OAPI_BASE}/media/upload",
                params={"access_token": token, "type": "file"},
                files=files,
            )
        if response.status_code >= 400:
            raise ConfigurationError(f"HTTP {response.status_code} {response.text[:200]}")
        payload = response.json()
        if int(payload.get("errcode") or 0) != 0:
            raise ConfigurationError(
                f"errcode={payload.get('errcode')} {payload.get('errmsg') or ''}".strip()
            )
        media_id = str(payload.get("media_id") or "").strip()
        if not media_id:
            raise ConfigurationError(f"上传成功但没拿到 media_id：{payload}")
        return media_id

    async def _post_robot(self, *, path: str, payload: dict[str, Any], kind: str) -> FeishuSendResult:
        """统一调用机器人发消息接口，把失败翻译成 ``ok=False`` 而不是抛异常。

        为什么吞异常：``notification.py`` 里已经按 ``result.ok`` 分流（失败只记
        ``*_failed`` 事件、不推进状态）。这里抛出去会让一次发送失败打断整轮流程。

        accessToken 可能被后台重置或提前失效；遇到 401 时清缓存重取一次再试，
        避免一次「令牌过期」被记成业务发送失败、等到下一轮才发现。
        """
        last_error = ""
        for attempt in range(2):
            try:
                token = await self._access_token()
                response = await self._client().post(
                    f"{API_BASE}{path}",
                    json=payload,
                    headers={"x-acs-dingtalk-access-token": token},
                )
            except (httpx.HTTPError, ConfigurationError) as exc:
                last_error = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "dingtalk.send_failed",
                    extra=log_extra(kind=kind, error=last_error),
                )
                return FeishuSendResult(ok=False, mode=self.mode, error=last_error)

            if response.status_code == 401 and attempt == 0:
                self._invalidate_token()
                logger.info("dingtalk.token_retry", extra=log_extra(kind=kind))
                continue

            if response.status_code >= 400:
                body = response.text[:300]
                logger.warning(
                    "dingtalk.send_rejected",
                    extra=log_extra(kind=kind, status=response.status_code, body=body),
                )
                return FeishuSendResult(
                    ok=False, mode=self.mode, error=f"HTTP {response.status_code}: {body}"
                )

            try:
                data = response.json()
            except ValueError:
                data = {}
            message_id = str(
                data.get("processQueryKey") or data.get("messageId") or data.get("flowId") or ""
            )
            if not message_id:
                message_id = f"dingtalk-{uuid.uuid4().hex[:16]}"
            logger.info(
                "dingtalk.sent", extra=log_extra(kind=kind, message_id=message_id)
            )
            return FeishuSendResult(ok=True, mode="live", message_id=message_id)

        return FeishuSendResult(ok=False, mode=self.mode, error=last_error or "钉钉发送失败")

    # ------------------------------------------------------------ 入站：下载
    async def download_resource(
        self, message_id: str, file_key: str, *, resource_type: str = "file"
    ) -> bytes:
        """用 ``downloadCode`` 换下载地址再取文件。

        ``file_key`` 这里装的是钉钉的 **downloadCode**（入站解析时写入 attachment）。
        两步：POST ``/v1.0/robot/messageFiles/download`` 拿 downloadUrl → GET 那个 URL。
        """
        if not self.live:
            raise ConfigurationError("钉钉客户端处于 mock 模式，无法下载文件")
        self._require_credentials()
        token = await self._access_token()
        response = await self._client().post(
            f"{API_BASE}/v1.0/robot/messageFiles/download",
            json={"downloadCode": file_key, "robotCode": self.settings.dingtalk_robot_code_value},
            headers={"x-acs-dingtalk-access-token": token},
        )
        if response.status_code >= 400:
            raise ConfigurationError(
                f"换取下载地址失败：HTTP {response.status_code} {response.text[:200]}"
            )
        url = str(response.json().get("downloadUrl") or "").strip()
        if not url:
            raise ConfigurationError("钉钉返回的 downloadUrl 为空")
        # 下载地址带签名，**不能**交给 httpx 再拼参数，原样 GET
        file_response = await self._client().get(url)
        file_response.raise_for_status()
        return file_response.content

    # ------------------------------------------------------------ 入站：归一
    def event_type(self, payload: Mapping[str, Any]) -> str:
        """钉钉 Stream 只会推机器人消息，统一返回一个稳定的类型名。"""
        return "dingtalk.robot_message"

    def normalize_event(self, payload: Mapping[str, Any]) -> InboundMessage | None:
        """把钉钉机器人消息转成内部 ``InboundMessage``；认不出来返回 None。

        兼容三种入参形态（Stream SDK 版本不同会给不同包装）：
        1. 直接是消息体（``msgtype`` 在顶层）；
        2. ``{"data": "<json 字符串>"}``；
        3. ``{"event": {...}}``。
        """
        data = self._unwrap(payload)
        if not data:
            return None

        msg_type = str(data.get("msgtype") or data.get("msgType") or "text").strip().lower()
        # **只用 senderStaffId，绝不拿 senderId 兜底**：钉钉的 senderId 形如
        # ``$:LWCP_v1:$xxx``，是会话加密串而不是用户标识，多个人可能拿到同一个值。
        # 拿它当身份 → 所有人都被认成同一个人，是权限失控级的事故。
        # 测试群（点「调试」进入的那个）官方明确拿不到 senderStaffId，只能返回 None。
        sender_id = str(data.get("senderStaffId") or "").strip()
        sender_name = str(data.get("senderNick") or "").strip()
        conversation_id = str(data.get("conversationId") or "").strip()
        conversation_type = str(data.get("conversationType") or "").strip()
        msg_id = str(data.get("msgId") or data.get("messageId") or "").strip()

        if not sender_id:
            logger.warning(
                "dingtalk.inbound_without_staff_id",
                extra=log_extra(
                    msg_id=msg_id,
                    conversation_type=conversation_type,
                    hint="测试群拿不到 senderStaffId，请用正式企业群",
                ),
            )
            return None

        # 群聊（conversationType=2）的群 ID 是可以直接复用的发送目标，学下来
        if conversation_type == "2" and conversation_id:
            self._learned_chat_id = conversation_id

        received_at = _millis_to_utc(data.get("createAt"))

        attachments: list[Attachment] = []
        text = ""
        kind = "text"

        if msg_type == "file":
            content = data.get("content") or {}
            if isinstance(content, str):
                content = _loads(content)
            attachments.append(
                Attachment(
                    filename=str(content.get("fileName") or ""),
                    content_type="file",
                    size=int(content.get("fileSize") or 0),
                    # downloadCode 暂存在 path 字段：业务层下载时按 file_key 传回来
                    path=str(content.get("downloadCode") or ""),
                )
            )
            kind = "file"
        elif msg_type == "picture":
            content = data.get("content") or {}
            if isinstance(content, str):
                content = _loads(content)
            attachments.append(
                Attachment(
                    filename="image.png",
                    content_type="image",
                    path=str(content.get("downloadCode") or ""),
                )
            )
            kind = "file"
        else:
            text = _extract_text(data)

        return InboundMessage(
            channel="dingtalk",
            sender_id=sender_id,
            sender_name=sender_name,
            text=text,
            thread_id=conversation_id,
            message_id=msg_id,
            kind=kind,  # type: ignore[arg-type]
            received_at=received_at,
            attachments=attachments,
            raw_event=dict(payload),
        )

    def to_inbound_message(self, item: Mapping[str, Any]) -> InboundMessage:
        """轮询通道用。钉钉**没有**拉取历史消息的接口，这个方法只为接口对齐而存在。"""
        message = self.normalize_event(item)
        if message is None:
            raise ConfigurationError("无法把该钉钉消息归一成 InboundMessage")
        return message

    async def list_chat_messages(self, *args: Any, **kwargs: Any) -> list[dict[str, Any]]:
        """钉钉不提供「拉取群历史消息」接口，恒返回空列表。

        后果（方案文档 §三 已记录）：Stream 掉线期间的消息**永久丢失**，
        不能像飞书那样轮询补偿。所以关键指令必须靠回执确认。
        """
        return []

    # ------------------------------------------------------------ 内部工具
    @staticmethod
    def _unwrap(payload: Mapping[str, Any]) -> dict[str, Any]:
        data: Any = payload
        for _ in range(3):
            if not isinstance(data, Mapping):
                return {}
            raw = data.get("data")
            if isinstance(raw, str) and raw.strip().startswith("{"):
                parsed = _loads(raw)
                if not parsed:
                    return {}
                data = parsed
                continue
            event = data.get("event")
            if isinstance(event, Mapping):
                data = event
                continue
            break
        return dict(data) if isinstance(data, Mapping) else {}


# ---------------------------------------------------------------- 模块级工具


def _loads(raw: Any) -> dict[str, Any]:
    if isinstance(raw, dict):
        return raw
    if not isinstance(raw, str) or not raw.strip():
        return {}
    try:
        value = json.loads(raw)
    except json.JSONDecodeError:
        return {}
    return value if isinstance(value, dict) else {}


def _millis_to_utc(raw: Any) -> datetime:
    """钉钉 ``createAt`` 是**毫秒**时间戳（字符串或数字），缺失则用当前时间。

    统一返回 **naive UTC**，与飞书客户端保持一致——库里存的是 naive UTC，
    由 ``UTCDateTime`` 负责转换，业务层不需要感知时区。
    """
    if raw:
        try:
            return datetime.fromtimestamp(int(str(raw).strip()) / 1000, tz=timezone.utc).replace(
                tzinfo=None
            )
        except (TypeError, ValueError):
            pass
    return datetime.now(timezone.utc).replace(tzinfo=None)


def _extract_text(data: Mapping[str, Any]) -> str:
    """取出正文并剔掉「@机器人名」残留。

    钉钉群消息的 content 长这样：`` @招聘助手 安排面试``——@ 部分是一段纯文本，
    不剔掉会让意图识别拿到一句以 @ 开头的话，命中率下降。
    """
    content = data.get("content") or data.get("text")
    if isinstance(content, str):
        parsed = _loads(content)
        content = parsed if parsed else {"content": content}
    if not isinstance(content, Mapping):
        return ""
    text = str(content.get("content") or content.get("text") or "").strip()
    for hint in _AT_PREFIX_HINTS:
        while text.startswith(hint):
            # 只削掉开头的「@xxx 」，遇到正文里正常的 @（邮箱等）不动
            parts = text.split(maxsplit=1)
            text = parts[1].strip() if len(parts) > 1 else ""
    return text


__all__ = ["DingTalkClient", "STREAM_TOPIC_BOT_MESSAGE"]
