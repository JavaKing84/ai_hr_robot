"""钉钉连通性探测——只做一件事：收到消息就原样回一句。

为什么先写这个而不是直接接进主服务：
    接进主服务后，「收不到消息」有五种可能（凭证错、Stream 没开、权限没发版、
    机器人没进群、业务层异常）。这个脚本把后两种全部排除，只剩「平台通不通」。
    它通了，再接主服务；它不通，改主服务也没用。

它不碰数据库、不碰业务逻辑、不写任何文件。

用法::

    python scripts/dingtalk_probe.py

然后在钉钉群里 @机器人 说一句话，终端会打印收到的字段，群里会收到回执。
Ctrl+C 退出。
"""

from __future__ import annotations

import logging
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

import dingtalk_stream  # noqa: E402

from config.settings import get_settings  # noqa: E402

# Windows 控制台默认 GBK，中文和 emoji 打不出来会直接抛 UnicodeEncodeError
if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")


class ProbeHandler(dingtalk_stream.AsyncChatbotHandler):
    """继承 AsyncChatbotHandler 而不是 ChatbotHandler 的原因：

    钉钉要求 3 秒内 ack，否则重投。基类 ``ChatbotHandler.process`` 是 async 且被
    await，业务慢一点就会触发重投；这个子类把 process 丢进线程池、立刻回 ack。
    正式接入时同样要用它，所以这里就按最终形态写。
    """

    def process(self, callback: dingtalk_stream.CallbackMessage):
        try:
            message = dingtalk_stream.ChatbotMessage.from_dict(callback.data)
        except Exception as exc:  # noqa: BLE001 - 探测脚本：任何解析失败都只打印
            print(f"[!] 解析消息失败：{type(exc).__name__}: {exc}", flush=True)
            return

        staff_id = (message.sender_staff_id or "").strip()
        text = (message.text.content or "").strip() if message.text else ""

        print("\n" + "=" * 60, flush=True)
        print(f"收到消息  msgId     : {message.message_id}", flush=True)
        print(f"         发送人    : {message.sender_nick}", flush=True)
        print(f"         员工工号  : {staff_id or '（空，测试群拿不到，官方限制）'}", flush=True)
        print(f"         群 ID      : {message.conversation_id}", flush=True)
        print(f"         会话类型  : {message.conversation_type}（1=单聊 2=群聊）", flush=True)
        print(f"         是否 @我   : {message.is_in_at_list}", flush=True)
        print(f"         消息类型  : {message.message_type}", flush=True)
        print(f"         正文      : {text or '（非文本消息，正文为空）'}", flush=True)
        print("=" * 60, flush=True)

        if not staff_id:
            # 这不是错误，但会影响正式接入：没有工号就无法认人。
            print("[!] 拿不到 senderStaffId —— 这是测试群/调试模式的已知限制，"
                  "正式群才会带。", flush=True)

        reply = f"收到：{text}" if text else "收到（但你发的不是文字消息）"
        try:
            self.reply_text(reply, message)
            print("[✓] 已回到群里", flush=True)
        except Exception as exc:  # noqa: BLE001
            print(f"[!] 回执失败：{type(exc).__name__}: {exc}（多半是 qyapi_robot_sendmsg 没开通或没发版）",
                  flush=True)


def main() -> int:
    settings = get_settings()

    client_id = settings.dingtalk_client_id_value
    client_secret = (settings.dingtalk_app_secret or "").strip()

    missing = [
        name
        for name, value in (
            ("DINGTALK_APP_KEY（Client ID）", client_id),
            ("DINGTALK_APP_SECRET（Client Secret）", client_secret),
        )
        if not value
    ]
    if missing:
        print("还差配置项：" + "、".join(missing), file=sys.stderr)
        print("去 .env 里补上，取值见「基础信息 → 凭证与基础信息」。", file=sys.stderr)
        return 2

    logging.basicConfig(
        level=logging.INFO,
        format="%(asctime)s %(levelname)s %(name)s %(message)s",
    )

    credential = dingtalk_stream.Credential(client_id, client_secret)
    client = dingtalk_stream.DingTalkStreamClient(credential)
    client.register_callback_handler(dingtalk_stream.ChatbotMessage.TOPIC, ProbeHandler())

    print("正在连接钉钉 Stream……", flush=True)
    print("连上之后：打开钉钉群 → @机器人 说一句话", flush=True)
    print("（群里 @ 收不到文件是官方限制；文字一定收得到）", flush=True)
    print("Ctrl+C 退出\n", flush=True)

    try:
        client.start_forever()
    except KeyboardInterrupt:
        print("\n已退出。", flush=True)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
