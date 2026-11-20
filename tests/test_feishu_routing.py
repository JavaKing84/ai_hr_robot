"""多群拓扑（G-07）：部门群、HR 协调群、未绑定兜底的路由测试。

要保护的不变量：
1. 技术部简历包的文本和文件都进技术部群，不落到全局群；
2. HR 的确认/告警进 HR 协调群；
3. 主管完全未绑定时不发全局群，而是告警 HR，候选人停在待派发。
"""

from __future__ import annotations

import uuid

from sqlalchemy import select

from client.feishu import FeishuSendResult
from model.candidate import Candidate, CandidateStatus
from model.position import Position
from model.supervisor import Supervisor
from repository.position import PositionRepository


async def _seed(services, session, container, *, bind: bool) -> tuple[Position, Candidate]:
    await PositionRepository(session).sync_from_config(container.company_config)
    supervisor = (
        await session.execute(select(Supervisor).where(Supervisor.code == "技术部"))
    ).scalars().one()
    if bind:
        supervisor.bound_open_id = "ou_tech"
        supervisor.chat_id = "oc_tech_group"
    else:
        supervisor.bound_open_id = None
        supervisor.feishu_open_id = None
        supervisor.chat_id = ""

    position = (
        await session.execute(select(Position).where(Position.code == "backend_senior"))
    ).scalars().one()
    if not bind:
        position.supervisor_open_id = ""

    candidate = Candidate(
        name="路由测试候选人",
        email="routing@example.com",
        position_id=position.id,
        position_code=position.code,
        status=CandidateStatus.SCREENED_PASSED,
        cycle_id=202611200900,
        score=80.0,
    )
    session.add(candidate)
    await session.commit()
    return position, candidate


def _ok() -> FeishuSendResult:
    return FeishuSendResult(ok=True, mode="mock", message_id=f"mock-{uuid.uuid4().hex[:8]}")


async def test_dispatch_text_and_file_go_to_department_group(
    services, session, container, monkeypatch
) -> None:
    position, _ = await _seed(services, session, container, bind=True)

    texts: list[tuple[str, str]] = []
    files: list[str] = []

    async def fake_text(chat_id: str, text: str) -> FeishuSendResult:
        texts.append((chat_id, text))
        return _ok()

    async def fake_file(*args, chat_id: str = "", **kwargs) -> FeishuSendResult:
        files.append(chat_id)
        return _ok()

    async def forbidden(*args, **kwargs):
        raise AssertionError("已绑定部门群时，不应走私聊或全局群")

    monkeypatch.setattr(services.notification.feishu, "push_text_to_chat", fake_text)
    monkeypatch.setattr(services.notification.feishu, "send_group_file", fake_file)
    monkeypatch.setattr(services.notification.feishu, "send_text", forbidden)
    monkeypatch.setattr(services.notification.feishu, "send_file", forbidden)
    monkeypatch.setattr(services.notification.feishu, "push_text", forbidden)
    monkeypatch.setattr(services.notification.feishu, "push_file", forbidden)

    results = await services.notification.dispatch_cycle(202611200900)

    assert results and results[0].ok is True
    assert texts and texts[0][0] == "oc_tech_group"
    assert "高级后端工程师" in texts[0][1]
    assert files == ["oc_tech_group"]
    assert position.code == "backend_senior"


async def test_hr_alert_goes_to_hr_group(services, settings, monkeypatch) -> None:
    settings.hr_feishu_open_id = "ou_hr"
    settings.feishu_hr_chat_id = "oc_hr_group"

    chats: list[str] = []

    async def fake_text(chat_id: str, text: str) -> FeishuSendResult:
        chats.append(chat_id)
        return _ok()

    monkeypatch.setattr(services.notification.feishu, "push_text_to_chat", fake_text)
    result = await services.notification.alert_hr("测试告警")

    assert result.ok is True
    assert chats == ["oc_hr_group"]


async def test_unbound_supervisor_stops_and_alerts_hr(
    services, session, container, settings, monkeypatch
) -> None:
    settings.hr_feishu_open_id = "ou_hr"
    settings.feishu_hr_chat_id = "oc_hr_group"
    _, candidate = await _seed(services, session, container, bind=False)

    texts: list[tuple[str, str]] = []

    async def fake_text(chat_id: str, text: str) -> FeishuSendResult:
        texts.append((chat_id, text))
        return _ok()

    async def forbidden(*args, **kwargs):
        raise AssertionError("未绑定主管时，不应把简历包发到全局群或私聊")

    monkeypatch.setattr(services.notification.feishu, "push_text_to_chat", fake_text)
    monkeypatch.setattr(services.notification.feishu, "send_text", forbidden)
    monkeypatch.setattr(services.notification.feishu, "send_file", forbidden)
    monkeypatch.setattr(services.notification.feishu, "send_group_file", forbidden)
    monkeypatch.setattr(services.notification.feishu, "push_text", forbidden)

    async def fail_mail(*args, **kwargs):
        raise RuntimeError("SMTP 不可用（测试注入）")

    monkeypatch.setattr(services.notification.mailbox, "send", fail_mail)

    results = await services.notification.dispatch_cycle(202611200900)

    assert results and results[0].ok is False
    # 只允许有一条发往 HR 群的告警，不能有任何发给主管的简历包。
    assert texts and all(chat == "oc_hr_group" for chat, _ in texts)
    assert any("绑定" in text for _, text in texts)
    await session.refresh(candidate)
    assert candidate.status == CandidateStatus.SCREENED_PASSED
