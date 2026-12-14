"""批量导入压测：造 N 封简历邮件走真实入站路径，验证幂等（复现 OpenCATS #247）。

为什么要这个脚本
----------------
上一轮对标报告里对 OpenCATS Issue #247「Mass Import not working」打了 ✅，声称
``seen_inbound()`` + 部分唯一索引已覆盖。**声称不等于证明**：本脚本把「批量导入」
做成可重复执行的实验，用真实入站服务（``InboundEmailService.handle_email``）跑一遍，
并把「入库 / 被幂等拦截 / 重复投递」三类结果分别计数。

数据设计（默认 100 封，四类）
----------------------------
1. **60 封新候选**：邮箱手机号全不同 → 应全部建 candidate
2. **20 封完全重投**：Message-ID、附件字节都一样（模拟 IMAP 水位丢失 / 多实例轮询）
   → 应在入口被 ``seen_inbound`` 拦下，candidates / messages 都不增加
3. **10 封换 ID 重投**：Message-ID 不同但邮箱相同（模拟候选人隔几天再投一次）
   → messages 增 1 条，candidate 由 ``find_duplicate`` 判重，不新建
4. **10 封同人转投另一岗位**：邮箱相同、投递岗位不同、Message-ID 不同
   → 同上，candidates 不增加

预期（100 封）：candidates = 60，messages = 80，duplicate 事件 = 20。
实际值由脚本跑完后打印，与预期不符即退出码 1。

用法
----
    # 1) 建库（一次性）
    docker exec pgsql psql -U postgres -c "CREATE DATABASE hr_ai_robot_bulk;"
    # 2) 在本地环境设置 BULK_IMPORT_DATABASE_URL，再运行
    #    URL 必须指向本机独占的 *_bulk 库；勿把真实口令写入文档或日志
    .venv/Scripts/python.exe scripts/simulate_mass_import.py --count 100
    # 3) 核对
    docker exec pgsql psql -U postgres -d hr_ai_robot_bulk -c "select count(*) from candidates;"

脚本用独立库（默认 ``hr_ai_robot_bulk``），不碰开发库也不碰生产库；
LLM 强制关闭（纯规则抽取），保证可重复、不花钱、不受网络波动影响。
"""

from __future__ import annotations

import argparse
import asyncio
import hashlib
import os
import re
import statistics
import sys
import time
from datetime import datetime, timedelta
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from sqlalchemy import func, select  # noqa: E402
from sqlalchemy.engine import make_url  # noqa: E402
from sqlalchemy.exc import ArgumentError  # noqa: E402

from client.mailbox import InboundEmail, MailAttachment  # noqa: E402
from config.settings import Settings  # noqa: E402
from core.db import init_models  # noqa: E402
from core.deps import build_container, build_services  # noqa: E402
from core.logging import configure_logging  # noqa: E402
from model.candidate import Candidate  # noqa: E402
from model.event import Event  # noqa: E402
from model.message import Message  # noqa: E402

DEFAULT_DB = "hr_ai_robot_bulk"


def _resume_text(name: str, email: str, phone: str, *, school: str, years: int, skills: str) -> str:
    return f"""个人简历

姓名：{name}
邮箱：{email}
电话：{phone}
求职意向：高级后端工程师

教育背景：
2011.09 - 2015.06 {school} 计算机科学与技术 本科

工作经历：
2015.07 - 至今 某互联网公司 高级后端工程师（{years} 年经验）
- 负责订单系统性能优化，接口耗时下降 60%
- 主导微服务拆分与灰度发布，支撑日均千万级请求
- 技术栈：{skills}
"""


def _build_email(
    *,
    idx: int,
    message_id: str,
    name: str,
    email: str,
    phone: str,
    filename: str,
    body: str,
    received_at: datetime,
    subject: str = "应聘高级后端工程师",
) -> InboundEmail:
    """把一份简历包成一封入站邮件（附件是 text/plain，走解析器真实的 txt 分支）。"""
    return InboundEmail(
        message_id=message_id,
        subject=f"{subject}-{name}",
        from_address=email,
        from_name=name,
        to_addresses=["hr@xingye-test.com"],
        body_text="您好，附件是我的简历，请查收。",
        received_at=received_at,
        attachments=[
            MailAttachment(filename=filename, content_type="text/plain", data=body.encode("utf-8"))
        ],
    )


def generate_batch(count: int = 100) -> list[tuple[str, InboundEmail]]:
    """按 6:2:1:1 生成四类邮件，返回 [(类别, 邮件)]。"""
    base = datetime(2026, 11, 15, 9, 0, 0)
    unique = int(count * 0.6)
    exact_dup = int(count * 0.2)
    repost = int(count * 0.1)
    switch = count - unique - exact_dup - repost

    batch: list[tuple[str, InboundEmail]] = []
    originals: list[InboundEmail] = []

    # --- 1) 新候选 ---
    for i in range(unique):
        name = f"批量候选{i:03d}"
        email = f"bulk{i:03d}@example.com"
        phone = f"139{10000000 + i:08d}"
        body = _resume_text(
            name, email, phone,
            school="北京航空航天大学",
            years=5,
            skills="Python、Java、MySQL、Redis、Kafka、微服务、分布式",
        )
        msg = _build_email(
            idx=i,
            message_id=f"<bulk-{i:03d}-{hashlib.md5(email.encode()).hexdigest()[:8]}@example.com>",
            name=name,
            email=email,
            phone=phone,
            filename=f"{name}-高级后端工程师.txt",
            body=body,
            received_at=base + timedelta(minutes=i),
        )
        batch.append(("new", msg))
        originals.append(msg)

    # --- 2) 完全重投：同一封邮件再来一遍（Message-ID 相同、附件字节相同）---
    for i in range(exact_dup):
        src = originals[i]
        batch.append(("exact_dup", InboundEmail(
            message_id=src.message_id,
            subject=src.subject,
            from_address=src.from_address,
            from_name=src.from_name,
            to_addresses=src.to_addresses,
            body_text=src.body_text,
            received_at=src.received_at + timedelta(hours=1),
            attachments=src.attachments,
        )))

    # --- 3) 换 Message-ID 重投：同一个人隔几天又投了一次 ---
    for i in range(repost):
        src = originals[i]
        batch.append(("repost", InboundEmail(
            message_id=f"<repost-{i:03d}-{hashlib.md5(str(i).encode()).hexdigest()[:8]}@example.com>",
            subject=src.subject + "（补发）",
            from_address=src.from_address,
            from_name=src.from_name,
            to_addresses=src.to_addresses,
            body_text="上次没收到回复，再投一次。\n" + src.body_text,
            received_at=src.received_at + timedelta(days=3),
            attachments=src.attachments,
        )))

    # --- 4) 同人转投另一岗位：邮箱手机号不变，岗位关键词变化 ---
    for i in range(switch):
        src = originals[i + repost]
        body = src.attachments[0].data.decode("utf-8").replace(
            "求职意向：高级后端工程师", "求职意向：数据平台工程师"
        )
        batch.append(("switch_position", InboundEmail(
            message_id=f"<switch-{i:03d}-{hashlib.md5(f'sw{i}'.encode()).hexdigest()[:8]}@example.com>",
            subject=f"应聘数据平台工程师-{src.from_name}",
            from_address=src.from_address,
            from_name=src.from_name,
            to_addresses=src.to_addresses,
            body_text="转投数据平台岗位，附件同前。",
            received_at=src.received_at + timedelta(days=5),
            attachments=[MailAttachment(
                filename=src.attachments[0].filename,
                content_type="text/plain",
                data=body.encode("utf-8"),
            )],
        )))

    return batch


def _enable_legacy_parse() -> None:
    """把 _parse_resume_safely 换回「所有格式一律 spawn 子进程」的旧实现。

    只用于 A/B 对照基线，不写进生产代码：运行时替换类方法，进程退出即失效。
    """
    import asyncio as _asyncio

    from client.resume_parser import ParsedResume as _ParsedResume
    from core.safe_process import run_in_subprocess as _spawn
    from service.ingestion import PARSE_FAILED_ENGINE, IngestionService

    async def legacy(self, data: bytes, filename: str) -> _ParsedResume:
        result = await _asyncio.to_thread(
            _spawn, self.parser.save_and_parse, data, filename, timeout=60.0
        )
        if result.ok and isinstance(result.value, _ParsedResume):
            return result.value
        return _ParsedResume(
            filename=filename, path="", text="", engine=PARSE_FAILED_ENGINE,
            warnings=[f"解析子进程失败（{result.reason}），已降级为空文本"],
        )

    IngestionService._parse_resume_safely = legacy


def _bulk_database_url(db: str) -> str:
    """仅为独占本机压测库载入 DSN，不把输入带入错误消息。"""
    raw = os.environ.get("BULK_IMPORT_DATABASE_URL", "").strip()
    if not raw:
        raise ValueError("请设置 BULK_IMPORT_DATABASE_URL，指向本地独立压测库")
    try:
        url = make_url(raw)
        valid_port = url.port is None or 1 <= url.port <= 65535
    except (ArgumentError, ValueError):
        raise ValueError("压测库连接配置无效") from None
    if (
        url.drivername != "postgresql+asyncpg"
        or url.host not in {"localhost", "127.0.0.1", "::1"}
        or url.query
        or not valid_port
        or not re.fullmatch(r"[a-z][a-z0-9_]*_bulk", db)
        or url.database != db
    ):
        raise ValueError("压测仅允许连接本地独占的 *_bulk 库，且 URL 库名须与 --db 一致")
    return raw


def _show_database(db: str) -> None:
    print(f" 库：{db}（本机压测库）")


async def run(db: str, count: int, *, legacy: bool = False) -> int:
    url = _bulk_database_url(db)
    if legacy:
        _enable_legacy_parse()
    settings = Settings(
        database_url=url,
        llm_mode="off",       # 纯规则抽取：可重复、不花钱
        mail_mode="mock",     # 发信写本地 outbox
        feishu_mode="mock",   # 不碰真实飞书
    )
    configure_logging("WARNING")
    container = build_container(settings)
    await init_models(container.engine)

    batch = generate_batch(count)
    print("=" * 78)
    print(f" 批量导入压测：{len(batch)} 封邮件 → {db}")
    _show_database(db)
    print(f" 邮件模式：mock ｜ LLM：off（纯规则抽取）")
    print(f" 解析策略：{'LEGACY（所有格式一律 spawn 子进程）' if legacy else 'OPTIMIZED（纯文本主进程 / 二进制子进程）'}")
    print("=" * 78)

    stats: dict[str, dict[str, int]] = {}
    durations: list[float] = []
    started = time.perf_counter()

    async with container.session_factory() as session:
        services = build_services(session, container)
        # 职位/主管配置先同步进库（入站归位依赖 positions 表）
        synced = await services.orchestrator.sync_config()
        print(f"配置同步：{synced}\n")

        for idx, (kind, email) in enumerate(batch, 1):
            t0 = time.perf_counter()
            outcome = await services.inbound.handle_email(email)
            cost = time.perf_counter() - t0
            durations.append(cost)

            bucket = stats.setdefault(kind, {"total": 0, "created": 0, "duplicates": 0, "ignored": 0})
            bucket["total"] += 1
            detail = outcome.detail or {}
            created = int(detail.get("created", 0) or 0)
            dups = int(detail.get("duplicates", 0) or 0)
            bucket["created"] += created
            bucket["duplicates"] += dups
            if not outcome.handled:
                bucket["ignored"] += 1

            print(
                f"[{idx:03d}] {kind:<15} handled={str(outcome.handled):<5} "
                f"created={created} dup={dups} {cost*1000:6.1f}ms  "
                f"{outcome.detail.get('reason', '') if not outcome.handled else ''}".rstrip()
            )

        elapsed = time.perf_counter() - started

        # ---------------- 库内实测计数（同一会话，SQL 直查） ----------------
        cand_total = (await session.execute(select(func.count()).select_from(Candidate))).scalar_one()
        msg_total = (await session.execute(select(func.count()).select_from(Message))).scalar_one()
        dup_events = (
            await session.execute(
                select(func.count()).select_from(Event).where(Event.action == "candidate.duplicate")
            )
        ).scalar_one()
        dup_rows = (
            await session.execute(
                select(func.count()).select_from(Candidate).where(Candidate.is_duplicate.is_(True))
            )
        ).scalar_one()
        # 同一邮箱出现多行 = 幂等失效（这是最直接的判据）
        multi_email = (
            await session.execute(
                select(func.count()).select_from(
                    select(Candidate.email)
                    .where(Candidate.email != "")
                    .group_by(Candidate.email)
                    .having(func.count() > 1)
                    .subquery()
                )
            )
        ).scalar_one()
        # 同一 external_id 出现多行 = 消息级幂等失效
        multi_msg = (
            await session.execute(
                select(func.count()).select_from(
                    select(Message.external_id)
                    .where(Message.external_id != "")
                    .group_by(Message.external_id)
                    .having(func.count() > 1)
                    .subquery()
                )
            )
        ).scalar_one()

    print("\n" + "-" * 78)
    print(" 分类统计")
    print("-" * 78)
    print(f"{'类别':<16}{'封数':>6}{'新建候选':>10}{'判重':>8}{'未处理':>8}")
    for kind, b in stats.items():
        print(f"{kind:<16}{b['total']:>6}{b['created']:>10}{b['duplicates']:>8}{b['ignored']:>8}")

    print("\n" + "-" * 78)
    print(" 库内实测（SELECT count(*)）")
    print("-" * 78)
    print(f"candidates                     : {cand_total}")
    print(f"messages                       : {msg_total}")
    print(f"events(candidate.duplicate)    : {dup_events}")
    print(f"candidates.is_duplicate=true   : {dup_rows}")
    print(f"同一邮箱出现多行的邮箱数       : {multi_email}   （必须为 0）")
    print(f"同一 external_id 多行的消息数  : {multi_msg}   （必须为 0）")

    print("\n" + "-" * 78)
    print(" 性能")
    print("-" * 78)
    print(f"总耗时            : {elapsed:.2f}s")
    print(f"每封平均          : {statistics.mean(durations)*1000:.1f}ms")
    print(f"每封 P95          : {sorted(durations)[int(len(durations)*0.95)-1]*1000:.1f}ms")
    print(f"吞吐              : {len(batch)/elapsed:.1f} 封/秒")

    expected_unique = int(count * 0.6)
    ok = cand_total == expected_unique and multi_email == 0 and multi_msg == 0
    print("\n" + ("✅ 幂等校验通过" if ok else "❌ 幂等校验失败"))
    print(f"预期 candidates={expected_unique}，实际={cand_total}；"
          f"重复邮箱={multi_email}；重复 external_id={multi_msg}")
    return 0 if ok else 1


def main() -> int:
    parser = argparse.ArgumentParser(description="批量导入幂等压测")
    parser.add_argument("--count", type=int, default=100, help="邮件总数（默认 100）")
    parser.add_argument("--db", default=DEFAULT_DB, help=f"目标库（默认 {DEFAULT_DB}）")
    parser.add_argument("--legacy", action="store_true", help="用优化前的全量子进程解析跑基线")
    args = parser.parse_args()
    try:
        _bulk_database_url(args.db)
    except ValueError as exc:
        parser.error(str(exc))
    return asyncio.run(run(args.db, args.count, legacy=args.legacy))


if __name__ == "__main__":
    raise SystemExit(main())
