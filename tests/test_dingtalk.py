"""钉钉客户端测试：入站归一、出站路由、失败翻译、容器切换。

全部走 mock 模式或 ``httpx.MockTransport`` 假响应——不出网，不需要真实凭证。
这些用例保护的是「换平台时业务层没有感知」这件事，所以断言集中在**方法名、
返回值、错误文案**这三处，而不是钉钉接口的内部细节。
"""

from __future__ import annotations

import json
from datetime import datetime, timezone

import httpx
import pytest

from client.dingtalk import DingTalkClient
from client.feishu import FeishuClient
from config.settings import Settings
from core.deps import _build_chat_client
from core.exceptions import ConfigurationError
from schema.message import InboundMessage

# ---------------------------------------------------------------- 构造用例数据


def group_text_message(**overrides) -> dict:
    """一条典型的「群里 @机器人 说话」事件（Stream SDK 给的原样消息体）。"""
    payload = {
        "conversationId": "cid_tech_group",
        "conversationType": "2",
        "conversationTitle": "技术部群",
        "msgId": "msg_001",
        "senderId": "$:LWCP_v1:$abc",
        "senderStaffId": "manager_001",
        "senderNick": "张伟",
        "createAt": "1767225889000",
        "msgtype": "text",
        "text": {"content": " @招聘助手 安排张明周三下午两点面试"},
        "robotCode": "ding_robot",
    }
    payload.update(overrides)
    return payload


def single_chat_message(**overrides) -> dict:
    return group_text_message(
        conversationId="cid_single_001", conversationType="1", **overrides
    )


def file_message(**overrides) -> dict:
    payload = group_text_message(
        msgId="msg_file_001",
        msgtype="file",
        text=None,
        content={
            "downloadCode": "dc_abc123",
            "fileName": "张三-简历.pdf",
            "fileSize": "20480",
        },
    )
    payload.update(overrides)
    return payload


def live_settings(settings: Settings, **overrides) -> Settings:
    """在测试夹具基础上打开 live 模式并补齐凭证。"""
    values = {
        "dingtalk_mode": "live",
        "dingtalk_app_key": "key_xxx",
        "dingtalk_app_secret": "secret_xxx",
        "dingtalk_robot_code": "robot_xxx",
    }
    values.update(overrides)
    return settings.model_copy(update=values)


def install_transport(client: DingTalkClient, handler) -> None:
    """把 client 的 HTTP 通道换成假实现，避免真出网。"""
    client._http = httpx.AsyncClient(transport=httpx.MockTransport(handler))


def ok_json(payload: dict, status: int = 200) -> httpx.Response:
    return httpx.Response(status, json=payload)


# ---------------------------------------------------------------- 入站归一


def test_normalize_group_text(settings: Settings) -> None:
    client = DingTalkClient(settings)
    inbound = client.normalize_event(group_text_message())
    assert isinstance(inbound, InboundMessage)
    assert inbound.channel == "dingtalk"
    assert inbound.sender_id == "manager_001"
    assert inbound.sender_name == "张伟"
    assert inbound.thread_id == "cid_tech_group"
    assert inbound.message_id == "msg_001"
    assert inbound.kind == "text"


def test_normalize_strips_mention_prefix(settings: Settings) -> None:
    """「@招聘助手 安排面试」→「安排面试」，否则意图识别会拿到一句以 @ 开头的话。"""
    client = DingTalkClient(settings)
    inbound = client.normalize_event(group_text_message())
    assert inbound is not None
    assert not inbound.text.startswith("@")
    assert inbound.text == "安排张明周三下午两点面试"


def test_normalize_keeps_at_inside_sentence(settings: Settings) -> None:
    """正文中间出现的 @ 不能被误删（只有开头那段是「@机器人」）。"""
    client = DingTalkClient(settings)
    payload = group_text_message()
    payload["text"] = {"content": "@招聘助手 把这个发给 zhang@example.com"}
    inbound = client.normalize_event(payload)
    assert inbound is not None
    assert "zhang@example.com" in inbound.text


def test_normalize_accepts_wrapped_payload(settings: Settings) -> None:
    """不同 Stream SDK 版本会给不同包装：data 是 json 字符串 / 多一层 event。"""
    client = DingTalkClient(settings)
    inner = group_text_message()

    wrapped_str = client.normalize_event({"data": json.dumps(inner)})
    assert wrapped_str is not None and wrapped_str.sender_id == "manager_001"

    wrapped_event = client.normalize_event({"event": inner})
    assert wrapped_event is not None and wrapped_event.message_id == "msg_001"


def test_normalize_without_staff_id_returns_none(settings: Settings) -> None:
    """测试群拿不到 senderStaffId（官方限制），必须返回 None 而不是伪造身份。"""
    client = DingTalkClient(settings)
    payload = group_text_message(senderStaffId="")
    assert client.normalize_event(payload) is None


def test_normalize_file_message(settings: Settings) -> None:
    client = DingTalkClient(settings)
    inbound = client.normalize_event(file_message())
    assert inbound is not None
    assert inbound.kind == "file"
    assert len(inbound.attachments) == 1
    attachment = inbound.attachments[0]
    assert attachment.filename == "张三-简历.pdf"
    # downloadCode 暂存在 path，业务层下载时按 file_key 传回来
    assert attachment.path == "dc_abc123"


def test_normalize_create_at_is_naive_utc(settings: Settings) -> None:
    """钉钉 createAt 是毫秒，统一转成 naive UTC（与飞书客户端一致）。"""
    client = DingTalkClient(settings)
    inbound = client.normalize_event(group_text_message())
    assert inbound is not None
    expected = datetime.fromtimestamp(1767225889, tz=timezone.utc).replace(tzinfo=None)
    assert inbound.received_at == expected
    assert inbound.received_at.tzinfo is None


def test_normalize_single_chat_does_not_learn_group_id(settings: Settings) -> None:
    """单聊的 conversationId 不能当群 ID 用，否则发群会发到一个不存在的会话。"""
    client = DingTalkClient(settings)
    client.normalize_event(single_chat_message())
    assert client._learned_chat_id == ""


# ---------------------------------------------------------------- 出站（mock）


async def test_mock_send_text(settings: Settings) -> None:
    client = DingTalkClient(settings)
    result = await client.send_text("manager_001", "你好")
    assert result.ok is True
    assert result.mode == "mock"
    assert result.message_id.startswith("mock-dingtalk")


async def test_push_text_goes_to_single_chat(settings: Settings) -> None:
    """飞书那边 push_text 会按配置决定发群还是私聊；钉钉统一按人发（单聊）。"""
    client = DingTalkClient(settings)
    result = await client.push_text("manager_001", "请确认面试名单")
    assert result.ok is True
    assert result.message_id.startswith("mock-dingtalk-user")


async def test_group_text_without_chat_id_fails_loudly(settings: Settings) -> None:
    """没有群 ID 时必须 ok=False 且说清怎么办——不能静默退回私聊。"""
    client = DingTalkClient(settings)
    result = await client.send_group_text("今日摘要")
    assert result.ok is False
    assert "群会话" in result.error


async def test_group_text_uses_learned_chat_id(settings: Settings) -> None:
    """群里 @过一次之后，群 ID 就学到了，之后发群无需人工配置。"""
    client = DingTalkClient(settings)
    client.normalize_event(group_text_message())
    result = await client.send_group_text("今日摘要")
    assert result.ok is True
    assert "chat" in result.message_id


async def test_group_file_requires_chat_id(settings: Settings, tmp_path) -> None:
    client = DingTalkClient(settings)
    package = tmp_path / "技术部简历.zip"
    package.write_bytes(b"PK\x03\x04fake")
    missing = await client.send_group_file(package)
    assert missing.ok is False
    provided = await client.send_group_file(package, chat_id="cid_tech_group")
    assert provided.ok is True


async def test_download_in_mock_mode_raises(settings: Settings) -> None:
    client = DingTalkClient(settings)
    with pytest.raises(ConfigurationError):
        await client.download_resource("msg_001", "dc_abc123")


async def test_list_chat_messages_is_empty(settings: Settings) -> None:
    """钉钉没有拉取群历史的接口——恒空，让调用方走进「无历史」分支而不是报错。"""
    client = DingTalkClient(settings)
    assert await client.list_chat_messages() == []


# ---------------------------------------------------------------- 出站（live）
# 用假响应验证「成功怎么判、失败怎么翻译」，不验证钉钉侧的字段语义。


async def test_live_requires_credentials(settings: Settings) -> None:
    client = DingTalkClient(settings.model_copy(update={"dingtalk_mode": "live"}))
    with pytest.raises(ConfigurationError) as excinfo:
        await client.send_text("manager_001", "你好")
    assert "DINGTALK_APP_KEY" in str(excinfo.value)


async def test_live_send_group_text_success(settings: Settings) -> None:
    client = DingTalkClient(live_settings(settings))
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        if request.url.path.endswith("/oauth2/accessToken"):
            return ok_json({"accessToken": "tok_abc", "expireIn": 7200})
        return ok_json({"processQueryKey": "pqk_001"})

    install_transport(client, handler)
    result = await client.send_group_text("hi", **{"at_all": False})
    # 没有群 ID 时会在发请求前就返回，所以先喂一条入站消息把群 ID 学下来
    assert result.ok is False

    client.normalize_event(group_text_message())
    result = await client.send_group_text("hi")
    assert result.ok is True
    assert result.message_id == "pqk_001"
    assert result.mode == "live"
    sent = [r for r in seen if r.url.path.endswith("/groupMessages/send")]
    assert sent, "应该真的发了群消息"
    body = json.loads(sent[-1].content)
    assert body["openConversationId"] == "cid_tech_group"
    assert body["msgKey"] == "sampleText"
    assert sent[-1].headers["x-acs-dingtalk-access-token"] == "tok_abc"


async def test_live_send_failure_is_translated_to_result(settings: Settings) -> None:
    """HTTP 4xx 不能抛异常打断整轮流程，要变成 ok=False 交给业务层记 *_failed。"""
    client = DingTalkClient(live_settings(settings))

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth2/accessToken"):
            return ok_json({"accessToken": "tok_abc", "expireIn": 7200})
        return httpx.Response(403, json={"code": "Forbidden", "message": "no permission"})

    install_transport(client, handler)
    result = await client.send_text("manager_001", "hi")
    assert result.ok is False
    assert "403" in result.error


async def test_live_upload_failure_returns_not_ok(settings: Settings, tmp_path) -> None:
    client = DingTalkClient(live_settings(settings))
    package = tmp_path / "简历包.zip"
    package.write_bytes(b"PK\x03\x04fake")

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth2/accessToken"):
            return ok_json({"accessToken": "tok_abc", "expireIn": 7200})
        return ok_json({"errcode": 40035, "errmsg": "media too large"})

    install_transport(client, handler)
    result = await client.send_group_file(package, chat_id="cid_tech_group")
    assert result.ok is False
    assert "media too large" in result.error


async def test_live_upload_and_send_file_uses_zip_type(settings: Settings, tmp_path) -> None:
    """压缩包必须按 sampleFile 发，且 fileType 要落成 zip，否则钉钉侧不认。"""
    client = DingTalkClient(live_settings(settings))
    package = tmp_path / "技术部简历包.zip"
    package.write_bytes(b"PK\x03\x04fake")
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        if request.url.path.endswith("/oauth2/accessToken"):
            return ok_json({"accessToken": "tok_abc", "expireIn": 7200})
        if request.url.path.endswith("/media/upload"):
            return ok_json({"errcode": 0, "media_id": "@media_001"})
        return ok_json({"processQueryKey": "pqk_file"})

    install_transport(client, handler)
    result = await client.send_group_file(package, chat_id="cid_tech_group")
    assert result.ok is True
    sent = [r for r in calls if r.url.path.endswith("/groupMessages/send")][-1]
    body = json.loads(sent.content)
    assert body["msgKey"] == "sampleFile"
    param = json.loads(body["msgParam"])
    assert param["mediaId"] == "@media_001"
    assert param["fileType"] == "zip"
    assert param["fileName"] == "技术部简历包.zip"


# ---------------------------------------------------------------- 容器切换


def test_container_builds_dingtalk_client(settings: Settings) -> None:
    client = _build_chat_client(settings.model_copy(update={"im_channel": "dingtalk"}))
    assert isinstance(client, DingTalkClient)


def test_container_builds_feishu_client_by_default(settings: Settings) -> None:
    assert isinstance(_build_chat_client(settings), FeishuClient)


def test_chat_channel_follows_im_channel(settings: Settings) -> None:
    assert settings.chat_channel == "feishu"
    dingtalk = settings.model_copy(update={"im_channel": "dingtalk"})
    assert dingtalk.chat_channel == "dingtalk"
    assert dingtalk.im_is_dingtalk is True


def test_client_id_falls_back_to_app_key(settings: Settings) -> None:
    only_key = settings.model_copy(update={"dingtalk_app_key": "key_xxx", "dingtalk_client_id": ""})
    assert only_key.dingtalk_client_id_value == "key_xxx"
    both = settings.model_copy(
        update={"dingtalk_app_key": "key_xxx", "dingtalk_client_id": "cid_yyy"}
    )
    assert both.dingtalk_client_id_value == "cid_yyy"


def test_robot_code_falls_back_to_client_id(settings: Settings) -> None:
    """RobotCode 留空时用 Client ID——官方文档写明两者是同一个值。

    这条用例存在的意义：逼使用者抄一个「和上一行完全一样」的值，
    只会多一个填错的地方，不会多一分安全性。
    """
    empty = settings.model_copy(
        update={"dingtalk_app_key": "ding_appkey_001", "dingtalk_robot_code": ""}
    )
    assert empty.dingtalk_robot_code_value == "ding_appkey_001"

    explicit = empty.model_copy(update={"dingtalk_robot_code": "ding_explicit"})
    assert explicit.dingtalk_robot_code_value == "ding_explicit"


def test_live_mode_needs_only_two_credentials(settings: Settings) -> None:
    """live 模式只校验 AppKey / Secret，不再要求单独填 RobotCode。"""
    dingtalk = settings.model_copy(
        update={
            "im_channel": "dingtalk",
            "dingtalk_mode": "live",
            "dingtalk_app_key": "ding_appkey_001",
            "dingtalk_app_secret": "",
            "dingtalk_robot_code": "",
        }
    )
    with pytest.raises(ConfigurationError) as exc:
        DingTalkClient(dingtalk)._require_credentials()
    message = str(exc.value)
    assert "DINGTALK_APP_SECRET" in message
    assert "DINGTALK_ROBOT_CODE" not in message


# ---------------------------------------------------------------- 群推送与 @
async def test_push_text_uses_group_when_configured(settings: Settings) -> None:
    """``PUSH_TARGET=group`` 时与飞书语义一致：优先发群，而不是发单聊。"""
    client = DingTalkClient(
        live_settings(settings, dingtalk_chat_id="cid_tech_group", dingtalk_push_target="group")
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/oauth2/accessToken"):
            return ok_json({"accessToken": "tok", "expireIn": 7200})
        return ok_json({"processQueryKey": "pq_001"})

    install_transport(client, handler)
    result = await client.push_text("manager_001", "今日摘要")

    assert result.ok is True
    body = json.loads(requests[-1].content)
    assert body["openConversationId"] == "cid_tech_group"
    assert "userIds" not in body


async def test_group_text_carries_mentions_and_at_all(settings: Settings) -> None:
    """``DINGTALK_MENTION_USER_IDS`` 不再只是配置项：要真的进 msgParam。"""
    client = DingTalkClient(
        live_settings(
            settings,
            dingtalk_chat_id="cid_tech_group",
            dingtalk_mention_user_ids="u1, u2",
        )
    )
    requests: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        if request.url.path.endswith("/oauth2/accessToken"):
            return ok_json({"accessToken": "tok", "expireIn": 7200})
        return ok_json({"processQueryKey": "pq_001"})

    install_transport(client, handler)
    await client.send_group_text("请确认", at_all=True)

    body = json.loads(requests[-1].content)
    params = json.loads(body["msgParam"])
    assert params["content"] == "请确认"
    assert params["atUserIds"] == ["u1", "u2"]
    assert params["atAll"] is True


async def test_token_invalidated_and_retried_on_401(settings: Settings) -> None:
    """accessToken 被后台重置时应清缓存重取一次，而不是记成业务失败。"""
    import time

    client = DingTalkClient(live_settings(settings, dingtalk_chat_id="cid_tech_group"))
    client._token = "stale"
    client._token_expire_at = time.time() + 3600
    tokens: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.url.path.endswith("/oauth2/accessToken"):
            return ok_json({"accessToken": "fresh", "expireIn": 7200})
        tokens.append(request.headers.get("x-acs-dingtalk-access-token", ""))
        if len(tokens) == 1:
            return httpx.Response(401, json={"message": "token expired"})
        return ok_json({"processQueryKey": "pq_002"})

    install_transport(client, handler)
    result = await client.send_group_text("hello")

    assert result.ok is True
    assert tokens == ["stale", "fresh"]


# ---------------------------------------------------------------- 渠道级绑定
async def test_binding_survives_channel_switch(session, settings: Settings) -> None:
    """飞书/钉钉绑定各自保留，切换渠道只换投影，不丢另一边的数据。"""
    from model.supervisor import Supervisor
    from repository.position import SupervisorRepository

    repository = SupervisorRepository(session)
    supervisor = Supervisor(
        name="张伟",
        title="张总",
        department="切换测试部",
        code="channel-switch-test",
        email="switch@example.com",
    )
    session.add(supervisor)
    await session.flush()

    await repository.upsert_binding(
        supervisor, channel="feishu", external_user_id="ou_feishu_1", chat_id="oc_feishu"
    )
    await repository.upsert_binding(
        supervisor, channel="dingtalk", external_user_id="staff_ding_1", chat_id="cid_ding"
    )

    await repository.activate_channel("feishu")
    assert supervisor.bound_open_id == "ou_feishu_1"
    assert supervisor.chat_id == "oc_feishu"

    await repository.activate_channel("dingtalk")
    assert supervisor.bound_open_id == "staff_ding_1"
    assert supervisor.chat_id == "cid_ding"

    binding = await repository.get_binding(supervisor.id, "feishu")
    assert binding is not None and binding.external_user_id == "ou_feishu_1"
