"""简历收取与入库：IMAP 轮询 / 手动上传两个入口，写入同一张 candidates 表。

职责边界：
- 拿字节 → 存文件 → 抽文本 → 结构化 → 归位职位 → 去重 → 落库 → 调筛选
- 不发送任何消息（那是 ``service/notification.py`` 的事）
"""

from __future__ import annotations

import asyncio
import hashlib
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Sequence

from sqlalchemy.ext.asyncio import AsyncSession

from client.feishu import FeishuClient
from client.mailbox import InboundEmail, MailboxClient
from client.resume_parser import ParsedResume, ResumeParser, normalize_text
from config.settings import BASE_DIR, Settings
from core.logging import get_logger, log_extra
from core.safe_process import run_in_subprocess
from core.timeparse import now_utc_naive
from model.candidate import Candidate, CandidateStatus
from model.event import Actor
from model.message import Channel, Direction, Message
from model.position import Position
from repository.candidate import CandidateRepository
from repository.event import EventRepository
from repository.message import MessageRepository
from repository.position import PositionRepository
from schema.extraction import ExtractedCandidate
from service.extraction import ExtractionService
from service.email_threading import RESUME_ATTACHMENT_SUFFIXES, is_platform_sender
from service.screening import ScreeningService
from schema.screening import ScreeningResult

logger = get_logger(__name__)

# 与线程判定、收件分流共用同一份后缀白名单（单一数据源）。
_RESUME_SUFFIXES = RESUME_ATTACHMENT_SUFFIXES

#: 单份简历解析的硬超时（秒）。损坏 PDF 可能让解析器卡死，必须有个上限。
_PARSE_TIMEOUT_SECONDS = 60.0
#: 解析子进程失败时挂在 ParsedResume.engine 上的标记（用于日志与告警区分）。
PARSE_FAILED_ENGINE = "subprocess-failed"
#: 纯文本后缀：与 client.resume_parser.ResumeParser._extract_text 的 text 分支一致。
#: 这些文件只读文本、不加载 pypdf / python-docx / unstructured 的 C 扩展，
#: 因此没有段错误风险，不必为每份附件 spawn 一个新解释器。
_TEXT_ONLY_SUFFIXES = frozenset({".txt", ".md"})

#: 平台显示名的特征。``From: BOSS直聘 <cv@notice.zhipin.com>`` 里的名字不是人名。
_PLATFORM_NAME_MARKERS = (
    "boss", "直聘", "前程无忧", "51job", "智联", "猎聘", "拉勾", "牛客",
    "noreply", "招聘平台", "简历投递", "通知", "系统",
)
#: 中文人名：2~4 个汉字，用于从平台主题/附件名里兜底取姓名。
_CN_NAME_RE = re.compile(r"^[\u4e00-\u9fff]{2,4}$")
#: 平台主题/附件名里常见的方括号块，如「【python开发工程师_北京_11-12K】」。
_BRACKET_RE = re.compile(r"【[^】]*】|\[[^\[\]]*\]|\([^()]*\)|（[^）]*）")
#: 这些词即使凑巧是 2~4 个汉字也不是人名。
_NOT_NAME_MARKERS = (
    "简历", "应聘", "求职", "工程师", "开发", "招聘", "通知", "岗位",
    "职位", "先生", "女士", "实习", "测试", "年限", "北京", "上海", "深圳",
)


@dataclass
class IngestOutcome:
    candidate: Candidate | None
    created: bool = False
    is_duplicate: bool = False
    position_code: str = ""
    screening: ScreeningResult | None = None
    note: str = ""


class IngestionService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        parser: ResumeParser,
        extraction: ExtractionService,
        llm: Any = None,
        company_name: str = "",
        feishu: FeishuClient | None = None,
        hr_alert_open_id: str = "",
    ) -> None:
        self.session = session
        self.settings = settings
        self.parser = parser
        self.extraction = extraction
        self.llm = llm
        self.company_name = company_name
        self.feishu = feishu
        self.hr_alert_open_id = hr_alert_open_id
        self.candidates = CandidateRepository(session)
        self.positions = PositionRepository(session)
        self.events = EventRepository(session)
        self.messages = MessageRepository(session)

    # ------------------------------------------------------------------ 入口
    async def ingest_from_mailbox(self, mailbox: MailboxClient, *, cycle_id: int | None = None) -> dict[str, Any]:
        """拉一轮 HR 邮箱，把带简历的邮件全部入库。"""
        emails = await mailbox.poll_inbox()
        outcomes: list[IngestOutcome] = []
        errors: list[str] = []
        for email in emails:
            try:
                outcomes.extend(await self.ingest_email(email, cycle_id=cycle_id))
            except Exception as exc:  # noqa: BLE001 - 单封邮件失败不影响整轮
                logger.warning("ingest.email_failed", extra=log_extra(subject=email.subject, error=str(exc)))
                errors.append(f"{email.subject}: {exc}")
        await self.session.commit()
        return {
            "emails": len(emails),
            "candidates": len([o for o in outcomes if o.candidate]),
            "created": len([o for o in outcomes if o.created]),
            "duplicates": len([o for o in outcomes if o.is_duplicate]),
            "errors": errors,
        }

    async def ingest_email(self, email: InboundEmail, *, cycle_id: int | None = None) -> list[IngestOutcome]:
        """一封邮件可能带多份简历附件；没有附件但正文像简历时也收下。"""
        await self.messages.add(
            Message(
                channel=Channel.EMAIL,
                direction=Direction.INBOUND,
                sender=email.from_address,
                recipient=", ".join(email.to_addresses),
                subject=email.subject,
                body=email.body_text,
                external_id=email.message_id,
                thread_key=email.in_reply_to or email.message_id,
                status="received",
                received_at=email.received_at,
                raw={"references": email.references, "attachments": [a.filename for a in email.attachments]},
            )
        )

        resume_attachments = [a for a in email.attachments if a.filename.lower().endswith(_RESUME_SUFFIXES)]
        outcomes: list[IngestOutcome] = []
        for attachment in resume_attachments:
            outcome = await self.ingest_resume_bytes(
                attachment.data,
                attachment.filename,
                source="imap",
                cycle_id=cycle_id,
                contact_hint={
                    "email": email.from_address,
                    "name": email.from_name,
                    "subject": email.subject,
                },
            )
            outcomes.append(outcome)

        if not resume_attachments and _looks_like_resume(email.body_text):
            data = email.body_text.encode("utf-8")
            outcome = await self.ingest_resume_bytes(
                data,
                f"{email.message_id.strip('<>')[:40] or 'email'}.txt",
                source="imap-body",
                cycle_id=cycle_id,
                contact_hint={
                    "email": email.from_address,
                    "name": email.from_name,
                    "subject": email.subject,
                },
            )
            outcomes.append(outcome)

        return outcomes

    async def ingest_resume_bytes(
        self,
        data: bytes,
        filename: str,
        *,
        position_code: str | None = None,
        source: str = "manual",
        cycle_id: int | None = None,
        contact_hint: dict[str, str] | None = None,
        prefetched: ParsedResume | None = None,
    ) -> IngestOutcome:
        """核心入库流程（两个入口共用）。"""
        parsed = prefetched or await self._parse_resume_safely(data, filename)
        sha256, size = _file_meta(parsed, data)

        active_positions = await self.positions.list_active()
        # 抽取放在归位判断之前：无论能否归位都要抽姓名/联系方式，未归位时仍要留档。
        extracted = await self.extraction.extract_candidate(
            parsed.text,
            filename=parsed.filename,
            positions=[(p.code, p.title) for p in active_positions],
        )
        # 文件名也一并交给兜底逻辑：平台导出的附件名里通常就写着候选人姓名。
        hint = dict(contact_hint or {})
        hint.setdefault("filename", filename)
        self._apply_contact_hint(extracted, hint)

        if not active_positions:
            return await self._store_unmatched(
                parsed, extracted, source=source, cycle_id=cycle_id,
                reason="没有在招职位（配置为空）",
            )

        position, match_note = self._resolve_position(
            parsed.text,
            extracted,
            active_positions,
            explicit_code=position_code,
            subject=(contact_hint or {}).get("subject", ""),
            filename=filename,
        )
        if position is None:
            return await self._store_unmatched(
                parsed, extracted, source=source, cycle_id=cycle_id,
                reason=f"无法归位到任何在招职位（{match_note}）",
            )

        now = now_utc_naive()
        duplicate = await self.candidates.find_duplicate(email=extracted.email, phone=extracted.phone)
        if duplicate is not None:
            duplicate.last_seen_at = now
            await self.session.flush()
            await self.events.record(
                "candidate.duplicate",
                actor=Actor.ROBOT,
                object_type="candidate",
                object_id=duplicate.id,
                from_state=duplicate.status,
                to_state=duplicate.status,
                detail={
                    "email": extracted.email,
                    "phone": extracted.phone,
                    "resume_filename": parsed.filename,
                    "position_code": position.code,
                },
                note="重复投递：保留首次记录，本次不覆盖",
            )
            await self.session.commit()
            return IngestOutcome(
                candidate=duplicate,
                is_duplicate=True,
                position_code=duplicate.position_code,
                note="重复投递，已追加事件",
            )

        candidate = Candidate(
            name=extracted.name or _fallback_name(parsed.filename, extracted.email),
            email=extracted.email,
            phone=extracted.phone,
            position_id=position.id,
            position_code=position.code,
            department=position.department,
            education_level=extracted.education_level,
            school=extracted.school,
            major=extracted.major,
            years_experience=extracted.years_experience,
            skills=list(extracted.skills or []),
            project_highlights=list(extracted.project_highlights or []),
            summary=extracted.summary,
            structured=extracted.model_dump(mode="json"),
            resume_path=_resume_rel_path(parsed),
            resume_filename=parsed.filename,
            resume_text=parsed.text[:50_000],
            resume_sha256=sha256,
            resume_size_bytes=size,
            parse_engine=parsed.engine,
            source=source,
            status=CandidateStatus.RECEIVED,
            first_seen_at=now,
            last_seen_at=now,
            cycle_id=cycle_id,
        )
        await self.candidates.add(candidate)

        await self.events.record(
            "candidate.received",
            actor=Actor.ROBOT,
            object_type="candidate",
            object_id=candidate.id,
            to_state=CandidateStatus.RECEIVED,
            detail={
                "source": source,
                "resume_filename": parsed.filename,
                "extract_engine": parsed.engine,
                "parser_warnings": parsed.warnings,
                "position_match": match_note,
            },
        )

        from_state = candidate.status
        candidate.status = CandidateStatus.PARSED
        await self.session.flush()
        await self.events.record(
            "candidate.parsed",
            actor=Actor.ROBOT,
            object_type="candidate",
            object_id=candidate.id,
            from_state=from_state,
            to_state=CandidateStatus.PARSED,
            detail={
                "education_level": candidate.education_level,
                "school": candidate.school,
                "major": candidate.major,
                "years_experience": candidate.years_experience,
                "skills": candidate.skills,
                "confidence": extracted.confidence,
            },
        )

        screening_service = ScreeningService(
            self.session, llm=self.llm, company_name=self.company_name, settings=self.settings
        )
        result = await screening_service.screen_candidate(candidate, position)
        await self.session.commit()

        logger.info(
            "ingest.candidate",
            extra=log_extra(
                candidate_id=candidate.id,
                position=position.code,
                score=result.score,
                passed=result.passed,
            ),
        )
        return IngestOutcome(
            candidate=candidate,
            created=True,
            position_code=position.code,
            screening=result,
            note=match_note,
        )

    # ------------------------------------------------------------------ 内部
    async def _parse_resume_safely(self, data: bytes, filename: str) -> ParsedResume:
        """在子进程里执行解析，崩溃/超时都降级成「空文本 + warnings」，绝不中断本轮。

        解析器（pypdf / unstructured 的 C 扩展）遇到损坏 PDF 时可能直接段错误或卡死，
        这类失败在主进程里 try/except 兜不住，会让整轮 ``dispatch_cycle`` 一起消失——
        与本项目 I-10「单份失败不影响其他」同一条思路：隔离到子进程，失败只影响这一份。

        例外（2026-11-15 批量导入实测）：``.txt`` / ``.md`` 只走 ``Path.read_text()``，
        完全没有 C 扩展，隔离收益为零；而 Windows 的 ``spawn`` 每份都要重新 import
        整个解析栈，实测直调 8.9ms、spawn ~700ms。100 封批量导入里 99% 的时间耗在
        重复启动解释器上。因此纯文本走主进程解析，二进制格式仍保持子进程隔离。
        """
        if Path(filename).suffix.lower() in _TEXT_ONLY_SUFFIXES:
            try:
                return await self.parser.save_and_parse(data, filename)
            except Exception as exc:  # noqa: BLE001 - 单份失败不允许中断整轮
                reason = f"{type(exc).__name__}: {exc}"
                logger.warning(
                    "ingest.parse_text_failed",
                    extra=log_extra(file=filename, reason=reason),
                )
                return ParsedResume(
                    filename=filename,
                    path="",
                    text="",
                    engine=PARSE_FAILED_ENGINE,
                    warnings=[f"文本简历解析失败（{reason}），已降级为空文本，请人工确认该简历"],
                )

        result = await asyncio.to_thread(
            run_in_subprocess,
            self.parser.save_and_parse,
            data,
            filename,
            timeout=_PARSE_TIMEOUT_SECONDS,
        )
        if result.ok and isinstance(result.value, ParsedResume):
            return result.value

        reason = result.reason or "未知原因"
        logger.warning(
            "ingest.parse_subprocess_failed",
            extra=log_extra(file=filename, reason=reason, timed_out=result.timed_out),
        )
        # 降级而不是抛出：后续流程照常走（抽取得到空内容 → 未归位留档 + 告警），
        # 保证「一封简历解析失败」不会让这一轮的其他简历不被处理。
        return ParsedResume(
            filename=filename,
            path="",
            text="",
            engine=PARSE_FAILED_ENGINE,
            warnings=[f"解析子进程失败（{reason}），已降级为空文本，请人工确认该简历"],
        )

    async def _store_unmatched(
        self,
        parsed: ParsedResume,
        extracted: ExtractedCandidate,
        *,
        source: str,
        cycle_id: int | None,
        reason: str,
    ) -> IngestOutcome:
        """降级入库：无法归位时仍保留候选人记录（status=received、position_id=None），
        追加 unmatched 事件并触发飞书告警——**不抛异常**，保证批处理继续处理下一封。

        严格遵循 §4-A.1 子任务 2：不修改 CandidateStatus 的 10 个枚举值，
        仅将未归位者停留在 received 状态并留痕。
        """
        now = now_utc_naive()
        sha256, size = _file_meta(parsed)
        candidate = Candidate(
            name=extracted.name or _fallback_name(parsed.filename, extracted.email),
            email=extracted.email,
            phone=extracted.phone,
            position_id=None,
            position_code="",
            department="",
            education_level=extracted.education_level,
            school=extracted.school,
            major=extracted.major,
            years_experience=extracted.years_experience,
            skills=list(extracted.skills or []),
            project_highlights=list(extracted.project_highlights or []),
            summary=extracted.summary,
            structured=extracted.model_dump(mode="json"),
            resume_path=_resume_rel_path(parsed),
            resume_filename=parsed.filename,
            resume_text=parsed.text[:50_000],
            resume_sha256=sha256,
            resume_size_bytes=size,
            parse_engine=parsed.engine,
            source=source,
            status=CandidateStatus.RECEIVED,
            first_seen_at=now,
            last_seen_at=now,
            cycle_id=cycle_id,
        )
        await self.candidates.add(candidate)
        await self.events.record(
            "candidate.received",
            actor=Actor.ROBOT,
            object_type="candidate",
            object_id=candidate.id,
            to_state=CandidateStatus.RECEIVED,
            detail={"unmatched": True, "reason": reason},
        )
        await self.events.record(
            "candidate.unmatched_position",
            actor=Actor.ROBOT,
            object_type="candidate",
            object_id=candidate.id,
            to_state=CandidateStatus.RECEIVED,
            detail={"name": candidate.name, "email": candidate.email, "reason": reason},
            note=f"无法自动归位：{reason}",
        )
        await self.session.commit()
        await self._alert_unmatched(candidate, reason)
        return IngestOutcome(
            candidate=candidate,
            created=True,
            position_code="",
            note=f"未归位（{reason}），已留档待人工分配职位",
        )

    async def _alert_unmatched(self, candidate: Candidate, reason: str) -> None:
        """飞书告警（service 层编排，client 只负责发送）。

        无客户端或无接收人（如配置里没有主管 open_id）时降级为日志告警，
        不抛异常、不阻断流程。
        """
        if self.feishu is None or not self.hr_alert_open_id:
            logger.warning(
                "ingest.unmatched_no_alert",
                extra=log_extra(candidate_id=candidate.id, reason=reason),
            )
            return
        text = (
            f"⚠️ 收到一份无法自动归位的简历（候选人：{candidate.name or '未知'}），"
            f"请人工介入分配职位。原因：{reason}"
        )
        result = await self.feishu.push_text(self.hr_alert_open_id, text)
        if not result.ok:
            logger.warning(
                "ingest.unmatched_alert_failed",
                extra=log_extra(candidate_id=candidate.id, error=result.error),
            )

    @staticmethod
    def _apply_contact_hint(extracted: ExtractedCandidate, hint: dict[str, str] | None) -> None:
        """用邮件头补全联系方式，但绝不把「平台通知」当成「候选人本人」。

        平台邮件的 From 形如 ``BOSS直聘 <cv@notice.zhipin.com>``。旧逻辑照单全收，
        于是候选人变成 ``name=BOSS直聘 / email=cv@notice.zhipin.com``：既污染了去重
        口径，又让 ``email_threading`` 按发件人把后续每一封新简历认成同一人的回信。
        现在只在规则抽取为空时补值，且平台地址、平台显示名一律丢弃；姓名改从
        主题 / 附件名里兜底取（BOSS直聘这两处都写着真实姓名）。
        """
        if not hint:
            return

        sender = (hint.get("email") or "").strip().lower()
        if not extracted.email and sender and not is_platform_sender(sender):
            extracted.email = sender

        if not extracted.name:
            display_name = (hint.get("name") or "").strip()
            if display_name and not _is_platform_name(display_name):
                extracted.name = display_name
            else:
                extracted.name = _guess_name(
                    hint.get("subject") or "",
                    hint.get("filename") or "",
                )

    @staticmethod
    def _squash(text: str) -> str:
        """去掉空白与常见分隔符，用于判断「岗位名是否出现在主题/附件名里」。"""
        return re.sub(r"[\s\-_—·|｜/\\（）()【】\[\]：:，,、]", "", (text or "").lower())

    def _resolve_position(
        self,
        resume_text: str,
        extracted: ExtractedCandidate,
        positions: Sequence[Position],
        *,
        explicit_code: str | None = None,
        subject: str = "",
        filename: str = "",
    ) -> tuple[Position | None, str]:
        """归位优先级：指定职位 > 主题/附件名岗位名 > 简历求职意向 > 关键词投票。

        2026-11-12 修：BOSS 的主题「应聘 python开发工程师」、附件名
        「【python开发工程师_北京_11-12K】谷金玉_4年.pdf」都明写着岗位，
        旧版只拿正文关键词投票，导致 7 份 Python 简历被「算法工程师」抢走，
        撞上「硕士 + 九所重点院校」直接淘汰。岗位名比关键词强得多。
        """
        by_code = {p.code: p for p in positions}

        if explicit_code:
            if explicit_code in by_code:
                return by_code[explicit_code], f"指定职位 {explicit_code}"
            # 允许传职位名称
            for position in positions:
                if position.title == explicit_code:
                    return position, f"指定职位名称 {explicit_code}"

        # 长标题优先，避免「后端工程师」误命中「高级后端工程师」
        ordered = sorted(positions, key=lambda p: len(p.title or ""), reverse=True)

        name_haystack = self._squash(f"{subject} {filename}")
        if name_haystack:
            for position in ordered:
                title = self._squash(position.title)
                if title and title in name_haystack:
                    return position, f"主题/附件名岗位名精确命中「{position.title}」"

        hint = (extracted.position_hint or "").strip()
        hint_squashed = self._squash(hint)
        if hint_squashed:
            for position in ordered:
                title = self._squash(position.title)
                if title and (title in hint_squashed or hint_squashed in title):
                    return position, f"简历注明岗位「{hint}」"

        # 关键词投票：把主题、附件名、求职意向一起放进 haystack
        haystack = f"{normalize_text(resume_text)[:4000]} {hint} {subject} {filename}".lower()
        best: tuple[int, Position] | None = None
        for position in positions:
            keywords = [kw for kw in (position.keywords or []) if kw]
            hits = sum(1 for kw in keywords if kw.lower() in haystack)
            if hits and (best is None or hits > best[0]):
                best = (hits, position)

        if best is not None:
            hits, position = best
            return position, f"关键词命中 {hits} 个 → {position.code}"

        if len(positions) == 1:
            return positions[0], "仅有一个在招职位，默认归位"
        return None, "简历未写明岗位且关键词不足"


def _looks_like_resume(text: str) -> bool:
    if not text or len(text.strip()) < 120:
        return False
    markers = ("简历", "应聘", "求职", "教育背景", "工作经历", "项目经验", "期望职位")
    return sum(1 for marker in markers if marker in text) >= 2


def _is_platform_name(name: str) -> bool:
    """判断 From 显示名是不是平台名（而非候选人姓名）。"""
    value = (name or "").strip().lower()
    return bool(value) and any(marker in value for marker in _PLATFORM_NAME_MARKERS)


def _guess_name(subject: str, filename: str) -> str:
    """从平台邮件的主题 / 附件名里兜底取中文姓名。

    平台导出的简历文本里常常没有「姓名：」这种字段标签（实测 Boss 那份 PDF 开头是
    ``'\ue615 性　别： 女 \ue616 工作年限：…'``），正则必然抽空。但主题
    「谷金玉 | 4年，应聘 python开发工程师 | 北京11-12K【BOSS直聘】」和附件名
    「【python开发工程师_北京_11-12K】谷金玉_4年.pdf」都带着姓名，
    比正则和 LLM 更便宜也更准。取不到就返回空串，交给下一层兜底。
    """
    for source in (subject, filename):
        if not source:
            continue
        cleaned = _BRACKET_RE.sub(" ", source)
        for part in re.split(r"[|_，,、\s]+", cleaned):
            part = part.strip().strip(".")
            if _CN_NAME_RE.fullmatch(part) and not any(marker in part for marker in _NOT_NAME_MARKERS):
                return part
    return ""


def _fallback_name(filename: str, email: str) -> str:
    """姓名最后一层兜底：平台主题/附件名 → 短文件名 → 邮箱前缀 → 占位符。"""
    guessed = _guess_name("", Path(filename).name)
    if guessed:
        return guessed
    stem = Path(filename).stem
    if stem and len(stem) <= 20:
        return stem
    return email.split("@")[0] if email else "未命名候选人"


def _resume_rel_path(parsed: ParsedResume) -> str:
    """落盘绝对路径 → 仓库相对路径（var/resumes/xxx）。项目目录搬家后记录仍然有效。"""
    try:
        return Path(parsed.path).resolve().relative_to(BASE_DIR).as_posix()
    except (ValueError, OSError):
        return Path(parsed.path).name


def _file_meta(parsed: ParsedResume, data: bytes | None = None) -> tuple[str, int]:
    """返回 (sha256, 字节数)。优先用内存里的原始字节，避免二次读盘。"""
    if data is None:
        try:
            data = Path(parsed.path).read_bytes()
        except OSError:
            return "", 0
    return hashlib.sha256(data).hexdigest(), len(data)


def build_search_summary(candidates: Sequence[Candidate]) -> dict[str, int]:
    """按状态汇总（给 /recruitment/run 的响应和日志用）。"""
    summary: dict[str, int] = {}
    for candidate in candidates:
        summary[candidate.status] = summary.get(candidate.status, 0) + 1
    return summary


__all__ = ["IngestOutcome", "IngestionService", "build_search_summary"]
