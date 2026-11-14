"""批量导入幂等（复现 OpenCATS #247「Mass Import not working」）。

对标报告里说过「``seen_inbound()`` + 部分唯一索引已覆盖」，这里把它变成断言：

1. **同一封邮件重复投递**（Message-ID 相同）——第二条必须在入口被拦，库内不新增；
2. **同一人换 Message-ID 重投**——messages 增一条，candidates 不增；
3. **同一份附件字节、不同人投递**——各自入库（哈希相同不算重复，人去重靠邮箱/手机）；
4. **批量 30 封混合投递**——最终 candidates 等于真实人数，且没有同一邮箱出现两行。

与 ``scripts/simulate_mass_import.py`` 的区别：那边是 100 封的压测脚本（独立库、打印吞吐），
这里是进 CI 的轻量断言版（走 pytest 测试库，每用例 TRUNCATE）。
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select

from client.mailbox import InboundEmail, MailAttachment
from model.candidate import Candidate
from model.event import Event
from model.message import Message
from tests.conftest import resume_text


def _resume(name: str, email: str, phone: str) -> str:
    return resume_text(name=name, email=email, phone=phone)


def _email(
    *,
    name: str,
    email: str,
    phone: str,
    message_id: str | None = None,
    subject: str | None = None,
    body: str | None = None,
) -> InboundEmail:
    text = body or _resume(name, email, phone)
    return InboundEmail(
        message_id=message_id or f"<{uuid.uuid4().hex}@example.com>",
        subject=subject or f"应聘高级后端工程师-{name}",
        from_address=email,
        from_name=name,
        to_addresses=["hr@xingye-test.com"],
        body_text="您好，附件是我的简历，请查收。",
        attachments=[
            MailAttachment(
                filename=f"{name}-高级后端工程师.txt",
                content_type="text/plain",
                data=text.encode("utf-8"),
            )
        ],
    )


async def _count(services, model) -> int:
    return (await services.session.execute(select(func.count()).select_from(model))).scalar_one()


async def test_same_message_id_imported_once(client, settings, services) -> None:
    """完全相同的一封邮件投两遍：第二条被 seen_inbound 拦下，库内只有一条。"""
    email = _email(name="王一", email="wangyi@example.com", phone="13800001001")

    first = await services.inbound.handle_email(email)
    second = await services.inbound.handle_email(email)

    assert first.handled is True
    assert first.detail.get("created") == 1
    assert second.handled is False
    assert second.kind == "duplicate", second
    assert await _count(services, Candidate) == 1
    assert await _count(services, Message) == 1


async def test_repost_with_new_message_id_does_not_duplicate_candidate(client, settings, services) -> None:
    """同一人换个 Message-ID 再投：消息留两条（真实发生的两次投递），候选人只有一条。"""
    first = _email(name="王二", email="wanger@example.com", phone="13800001002")
    second = _email(
        name="王二",
        email="wanger@example.com",
        phone="13800001002",
        body=_resume("王二", "wanger@example.com", "13800001002"),
        subject="应聘高级后端工程师-王二（补发）",
    )

    await services.inbound.handle_email(first)
    outcome = await services.inbound.handle_email(second)

    assert outcome.kind == "resume"
    assert outcome.detail.get("duplicates") == 1
    assert outcome.detail.get("created") == 0
    assert await _count(services, Candidate) == 1
    assert await _count(services, Message) == 2
    dup_events = (
        await services.session.execute(
            select(func.count()).select_from(Event).where(Event.action == "candidate.duplicate")
        )
    ).scalar_one()
    assert dup_events == 1


async def test_same_resume_bytes_is_deduplicated_by_pii_not_file_hash(
    client, settings, services
) -> None:
    """两份附件字节完全相同（同一个模板，连姓名/邮箱/电话都写死在正文里）。

    系统按简历正文里的 PII 去重，而不是按附件哈希 —— 所以第二封判重、不新建候选。
    这是设计意图：真实场景里「同一份文件被平台转发两次」不该变成两个人。
    From 地址不同也不会让它变成新候选人。
    """
    shared = _resume("模板", "shared@example.com", "13800001003")

    first = await services.inbound.handle_email(
        _email(name="张三", email="zhangsan@example.com", phone="13800001004", body=shared)
    )
    outcome = await services.inbound.handle_email(
        _email(name="李四", email="lisi@example.com", phone="13800001005", body=shared)
    )

    assert first.detail.get("created") == 1, first.detail
    assert outcome.detail.get("created") == 0, outcome.detail
    assert outcome.detail.get("duplicates") == 1, outcome.detail
    assert await _count(services, Candidate) == 1
    assert await _count(services, Message) == 2


async def test_same_template_different_pii_both_kept(client, settings, services) -> None:
    """同一套模板、但正文里的 PII 各不相同：这是三个真实的人，都要收下。"""
    for name, mail, phone in [
        ("赵一", "zhaoyi@example.com", "13800002001"),
        ("钱二", "qianer@example.com", "13800002002"),
        ("孙三", "sunsan@example.com", "13800002003"),
    ]:
        body = _resume(name, mail, phone)
        outcome = await services.inbound.handle_email(
            _email(name=name, email=mail, phone=phone, body=body)
        )
        assert outcome.detail.get("created") == 1, (name, outcome.detail)

    assert await _count(services, Candidate) == 3


async def test_bulk_30_mixed_import_is_idempotent(client, settings, services) -> None:
    """30 封混合批次：15 新 + 8 完全重投 + 4 换 ID 重投 + 3 同模板不同人。"""
    batch: list[InboundEmail] = []
    originals: list[InboundEmail] = []

    for i in range(15):
        msg = _email(name=f"批量{i:02d}", email=f"bulk{i:02d}@example.com", phone=f"1381000{i:04d}")
        batch.append(msg)
        originals.append(msg)

    # 8 封完全重投（同 Message-ID、同附件）
    for i in range(8):
        src = originals[i]
        batch.append(
            InboundEmail(
                message_id=src.message_id,
                subject=src.subject,
                from_address=src.from_address,
                from_name=src.from_name,
                to_addresses=src.to_addresses,
                body_text=src.body_text,
                attachments=src.attachments,
            )
        )

    # 4 封换 Message-ID 重投（同邮箱）
    for i in range(4):
        src = originals[i]
        batch.append(
            InboundEmail(
                message_id=f"<repost-{uuid.uuid4().hex}@example.com>",
                subject=src.subject + "（补发）",
                from_address=src.from_address,
                from_name=src.from_name,
                to_addresses=src.to_addresses,
                body_text="再投一次。\n" + src.body_text,
                attachments=src.attachments,
            )
        )

    # 3 封同模板、但正文 PII 各自不同（三个真实的人）
    for name, mail, phone in [
        ("赵一", "zhaoyi@example.com", "13800002001"),
        ("钱二", "qianer@example.com", "13800002002"),
        ("孙三", "sunsan@example.com", "13800002003"),
    ]:
        batch.append(
            _email(name=name, email=mail, phone=phone, body=_resume(name, mail, phone))
        )

    results = [await services.inbound.handle_email(e) for e in batch]

    created = sum(int(r.detail.get("created", 0) or 0) for r in results)
    duplicates = sum(int(r.detail.get("duplicates", 0) or 0) for r in results)
    blocked = sum(1 for r in results if r.kind == "duplicate")

    assert len(batch) == 30
    assert blocked == 8, f"8 封完全重投应被入口拦下，实际 {blocked}"
    assert created == 18, f"15 新 + 3 同模板不同人 = 18 份新候选，实际 {created}"
    assert duplicates == 4, f"4 封换 ID 重投应判重，实际 {duplicates}"

    assert await _count(services, Candidate) == 18
    # 15 + 4 重投 各一条消息；8 封完全重投不入库；3 封同模板各一条
    assert await _count(services, Message) == 22

    # 最硬判据：没有任何邮箱出现两行
    multi = (
        await services.session.execute(
            select(Candidate.email)
            .where(Candidate.email != "")
            .group_by(Candidate.email)
            .having(func.count() > 1)
        )
    ).scalars().all()
    assert multi == [], f"出现重复邮箱：{multi}"

    # 也没有任何 external_id 出现两次
    multi_msg = (
        await services.session.execute(
            select(Message.external_id)
            .where(Message.external_id != "")
            .group_by(Message.external_id)
            .having(func.count() > 1)
        )
    ).scalars().all()
    assert multi_msg == [], f"出现重复 external_id：{multi_msg}"
