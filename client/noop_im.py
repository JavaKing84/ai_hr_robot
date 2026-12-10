"""纯邮件模式下的空 IM 客户端。

``IM_CHANNEL=email`` 时容器仍需要一个 ``container.feishu`` 占位对象，
避免业务层在每个调用点都判空。所有发送方法都返回失败结果、不产生外部请求，
也不会写“看起来像发送成功”的 mock 消息；通知层在调用前已按
``settings.im_enabled`` 跳过 IM 分支。
"""

from __future__ import annotations

from pathlib import Path

from client.feishu import FeishuSendResult


class NoopChatClient:
    mode = "disabled"

    def __init__(self, settings: object | None = None) -> None:
        self.settings = settings

    def _disabled(self) -> FeishuSendResult:
        return FeishuSendResult(ok=False, mode="disabled", error="IM 未启用（email-only）")

    async def push_text(self, open_id: str, text: str) -> FeishuSendResult:
        return self._disabled()

    async def push_text_to_chat(self, chat_id: str, text: str) -> FeishuSendResult:
        return self._disabled()

    async def push_file(
        self, open_id: str, file_path: str | Path, *, file_name: str | None = None, chat_id: str = ""
    ) -> FeishuSendResult:
        return self._disabled()

    async def send_text(self, open_id: str, text: str) -> FeishuSendResult:
        return self._disabled()

    async def send_group_text(self, text: str, *, at_all: bool = False) -> FeishuSendResult:
        return self._disabled()

    async def send_group_file(
        self, file_path: str | Path, *, file_name: str | None = None, chat_id: str = ""
    ) -> FeishuSendResult:
        return self._disabled()

    async def send_file(
        self, open_id: str, file_path: str | Path, *, file_name: str | None = None
    ) -> FeishuSendResult:
        return self._disabled()

    async def download_resource(self, *args: object, **kwargs: object) -> bytes:
        return b""

    async def list_chat_messages(self, *args: object, **kwargs: object) -> list[dict]:
        return []

    def normalize_event(self, payload: object) -> None:
        return None


__all__ = ["NoopChatClient"]
