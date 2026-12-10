"""出站编排：给主管发简历包（飞书 + 邮件）、给候选人发面试通知、发回执与改期确认。

产品文档规定「邮件发出即本轮任务完成」——所以本模块是闭环的终点，
不做任何越界动作（不发感谢信、不做测评通知、不建人才库）。
"""

from __future__ import annotations

import html
import re
import uuid
import zipfile
from dataclasses import dataclass
from datetime import datetime
from pathlib import Path
from types import SimpleNamespace
from typing import Iterable, Sequence

from jinja2 import Environment, FileSystemLoader, StrictUndefined, select_autoescape
from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from client.feishu import FeishuClient
from client.mailbox import MailAttachment, MailboxClient
from config.settings import Settings
from core.logging import get_logger, log_extra
from core.paths import resolve_resume_path
from core.timeparse import format_interview_time, now_utc_naive
from model.candidate import Candidate, CandidateStatus
from model.email_thread import EmailThread, ThreadKind
from model.event import Actor
from model.message import Channel, Direction, Message
from model.position import Position
from model.supervisor import Supervisor
from model.supervisor_binding import SupervisorBinding
from repository.candidate import CandidateRepository
from repository.email_thread import EmailThreadRepository
from repository.event import EventRepository
from repository.message import MessageRepository
from schema.candidate import PackageDispatchResult
from schema.config import CompanyInfo, MailboxConfig
from service.calendar import build_interview_ics

logger = get_logger(__name__)


@dataclass
class NoticeResult:
    ok: bool
    message_id: str = ""
    detail: str = ""
    # True = 只生成了草稿并挂起，实际没有投递（等人工确认）
    pending: bool = False


class NotificationService:
    def __init__(
        self,
        session: AsyncSession,
        *,
        settings: Settings,
        feishu: FeishuClient,
        mailbox: MailboxClient,
        company: CompanyInfo | None = None,
        mailbox_config: MailboxConfig | None = None,
    ) -> None:
        self.session = session
        self.settings = settings
        self.feishu = feishu
        self.mailbox = mailbox
        self.company = company or CompanyInfo()
        self.mailbox_config = mailbox_config or MailboxConfig()
        self.candidates = CandidateRepository(session)
        self.positions = None  # 由调用方按需注入（避免循环依赖）
        self.threads = EmailThreadRepository(session)
        self.events = EventRepository(session)
        self.messages = MessageRepository(session)
        self._env = Environment(
            loader=FileSystemLoader(str(settings.templates_dir)),
            autoescape=select_autoescape(enabled_extensions=("html",), default=False),
            trim_blocks=True,
            lstrip_blocks=True,
            undefined=StrictUndefined,
        )

    # ------------------------------------------------------------------ 渲染
    def render(self, template_name: str, **context: object) -> str:
        template = self._env.get_template(template_name)
        return template.render(**context).strip() + "\n"

    # ------------------------------------------------- 分发：简历包 → 主管
    async def dispatch_cycle(self, cycle_id: int) -> list[PackageDispatchResult]:
        """把「筛选通过」的候选人按职位打包，发给对应主管（飞书 + 邮件副本）。

        2026-11-14 晚两处修正：

        - **通过名单按状态取、不再按轮次取**（``list_pending_dispatch``）。原来
          上一轮投递失败的人、以及 HR 事后捞回来的人，都因为 ``cycle_id`` 变了
          而永远进不了任何一轮的包。
        - **把被淘汰的人也说一句**。淘汰者原来完全不出现在主管面前，误杀不会有人
          投诉，只会表现为「简历怎么这么少」。现在压缩包里带一份未通过清单，
          群消息只说人数，不刷屏。
        """
        results: list[PackageDispatchResult] = []
        cycle_candidates = await self.candidates.list_by_cycle(cycle_id)
        passed = await self.candidates.list_pending_dispatch()
        # 待复核按**本轮**取：同一个待复核的人每天重新播报一遍，会把主管训练成不看消息。
        review = [c for c in cycle_candidates if c.status == CandidateStatus.NEEDS_REVIEW]
        rejected = [c for c in cycle_candidates if c.status == CandidateStatus.SCREENED_REJECTED]
        by_position: dict[int, list[Candidate]] = {}
        for candidate in passed:
            if candidate.position_id:
                by_position.setdefault(candidate.position_id, []).append(candidate)
        review_by_position: dict[int, list[Candidate]] = {}
        for candidate in review:
            if candidate.position_id:
                review_by_position.setdefault(candidate.position_id, []).append(candidate)
        rejected_by_position: dict[int, list[Candidate]] = {}
        for candidate in rejected:
            if candidate.position_id:
                rejected_by_position.setdefault(candidate.position_id, []).append(candidate)
        # 某岗位「一个通过的都没有、只有待复核」时也要发一条：
        # 否则那个人连出现在主管眼前的机会都没有，等于换个理由淘汰。
        # 「全部被淘汰」的岗位不发空包：主管拿不到能约的人，HR 日报里已经有份数，
        # 再往群里推一个 0 份简历的压缩包只会让人忽略这个群。
        position_ids = list(dict.fromkeys([*by_position.keys(), *review_by_position.keys()]))

        for position_id in position_ids:
            group = by_position.get(position_id, [])
            position = await self.session.get(Position, position_id)
            if position is None:
                continue
            received_count = len([c for c in cycle_candidates if c.position_id == position_id])
            reject_group = rejected_by_position.get(position_id, [])
            try:
                result = await self._dispatch_position(
                    cycle_id,
                    position,
                    group,
                    received_count,
                    review=review_by_position.get(position_id, []),
                    rejected=reject_group,
                )
            except Exception as exc:  # noqa: BLE001 - 单职位失败不影响其他部门
                logger.exception("dispatch.failed", extra=log_extra(cycle_id=cycle_id, position=position.code))
                result = PackageDispatchResult(
                    position_code=position.code,
                    position_title=position.title,
                    supervisor=position.supervisor_name,
                    received_count=received_count,
                    passed_count=len(group),
                    review_count=len(review_by_position.get(position_id, [])),
                    ok=False,
                    error=str(exc),
                )
            results.append(result)
        return results

    async def _dispatch_position(
        self,
        cycle_id: int,
        position: Position,
        candidates: Sequence[Candidate],
        received_count: int,
        *,
        review: Sequence[Candidate] = (),
        rejected: Sequence[Candidate] = (),
    ) -> PackageDispatchResult:
        # 真正发到哪个号：主管自己绑定过的优先，配置里预置的兜底。
        # 不能直接信 position.supervisor_open_id——那一列是同步时的快照，
        # 主管刚刚在群里绑定完，这里就该发到新号上。
        target_open_id = await self._target_open_id(position)
        # 部门群：主管绑定时所在的群。没有就退回私聊 / 全局，不再无条件发全局群。
        bound_chat = await self._bound_chat_id(position)
        package_path, package_name = self._build_package(
            cycle_id, position, candidates, received_count, review=review, rejected=rejected
        )

        roster = [
            {
                "name": c.name,
                "education_level": c.education_level or "—",
                "school": c.school or "—",
                "major": c.major or "—",
                "years_experience": _fmt_years(c.years_experience),
                "score": round(c.score, 1),
            }
            for c in candidates
        ]
        review_roster = [
            {
                "name": c.name or "未命名",
                "dimension": _review_dimension(c),
                "reason": _review_reason(c),
            }
            for c in review
        ]
        summary_text = self.render(
            "feishu_dispatch.md",
            supervisor_title=position.supervisor_title or position.supervisor_name,
            position_title=position.title,
            received_count=received_count,
            passed_count=len(candidates),
            package_name=package_name,
            candidates=roster,
            company_name=self.company.name,
            # 文案必须跟「实际投递情况」一致：`MAIL_MODE=mock` 时一封邮件都没发出去，
            # 却写「已发您邮箱」，主管去邮箱找不到，只会以为系统坏了。
            mail_live=self.settings.mail_live,
            feishu_live=self.settings.feishu_live or self.settings.dingtalk_live,
            review=review_roster,
            # 群消息只说人数，名字放在压缩包的筛选说明里：把淘汰名单刷在群里，
            # 主管和 HR 都在的群会变成公开讨论「为什么不要这个人」的地方。
            rejected_count=len(rejected),
        )

        if not self.settings.im_enabled:
            # 纯邮件模式：不生成 IM 消息、不记录“发送失败”，只走邮箱副本。
            feishu_text = SimpleNamespace(ok=False, message_id="", error="")
            file_result = SimpleNamespace(ok=False, message_id="", error="")
        elif not target_open_id and not bound_chat:
            # 既没有绑定账号、也没有部门群：不发。群模式下宁可停在「待派发」，
            # 也不能把简历包丢进全局群——那等于把 A 部门简历发给所有人。
            channel_label = "钉钉" if self.settings.im_is_dingtalk else "飞书"
            error = f"{position.department}主管还没绑定{channel_label}账号，简历包没能发给他"
            logger.warning(
                "dispatch.supervisor_unbound",
                extra=log_extra(position=position.code, department=position.department),
            )
            await self.events.record(
                "dispatch.supervisor_unbound",
                actor=Actor.SYSTEM,
                object_type="position",
                object_id=position.id,
                detail={"department": position.department, "position_code": position.code},
                note=error,
            )
            await self._alert_unbound_supervisor(position)
            feishu_text = SimpleNamespace(ok=False, message_id="", error=error)
            file_result = SimpleNamespace(ok=False, message_id="", error=error)
            await self._record_feishu_out(
                recipient=self._feishu_recipient(target_open_id),
                body=summary_text,
                message_id="",
                ok=False,
                error=error,
                position_id=position.id,
                parsed={"kind": "resume_package_notice", "passed_count": len(candidates)},
            )
        else:
            if bound_chat:
                # 摘要和压缩包走同一个部门群：技术部的包只进技术群。
                feishu_text = await self.feishu.push_text_to_chat(bound_chat, summary_text)
                recipient = f"feishu-chat:{bound_chat}"
            else:
                # 绑了人但没绑群（私聊绑定 / 历史配置）：私聊兜底，绝不发全局群。
                feishu_text = await self.feishu.send_text(target_open_id, summary_text)
                recipient = target_open_id
            await self._record_feishu_out(
                recipient=recipient,
                body=summary_text,
                message_id=feishu_text.message_id,
                ok=feishu_text.ok,
                error=feishu_text.error,
                position_id=position.id,
                parsed={"kind": "resume_package_notice", "passed_count": len(candidates)},
            )
            if bound_chat:
                file_result = await self.feishu.send_group_file(
                    package_path, file_name=package_name, chat_id=bound_chat
                )
            else:
                file_result = await self.feishu.send_file(
                    target_open_id, package_path, file_name=package_name
                )
            await self._record_feishu_out(
                recipient=recipient,
                body=f"[简历压缩包] {package_name}",
                message_id=file_result.message_id,
                ok=file_result.ok,
                error=file_result.error,
                position_id=position.id,
                parsed={"kind": "resume_package_file", "path": str(package_path)},
            )

        email_result = await self._send_supervisor_email(position, candidates, package_path, package_name, received_count)

        # 状态推进必须以「真的有某个渠道把简历包送到主管手上」为前提。
        # 三条通道全挂却标成「已发主管」，等于告诉 HR「发了」而人没收到——
        # 后面所有「主管为什么没反馈」的排查都会被这条脏数据带偏。
        delivered = feishu_text.ok or file_result.ok or email_result.ok
        for candidate in candidates:
            from_state = candidate.status
            if delivered:
                candidate.status = CandidateStatus.DISPATCHED
                candidate.cycle_id = cycle_id
                await self.events.record(
                    "candidate.dispatched",
                    actor=Actor.ROBOT,
                    object_type="candidate",
                    object_id=candidate.id,
                    from_state=from_state,
                    to_state=CandidateStatus.DISPATCHED,
                    detail={
                        "position_code": position.code,
                        "supervisor": position.supervisor_name,
                        "feishu_message_id": feishu_text.message_id,
                        "email_message_id": email_result.message_id,
                    },
                )
            else:
                # 状态保持不变（仍是 screened_passed），下一轮 dispatch 会再次尝试
                await self.events.record(
                    "candidate.dispatch_failed",
                    actor=Actor.ROBOT,
                    object_type="candidate",
                    object_id=candidate.id,
                    from_state=from_state,
                    to_state=from_state,
                    detail={
                        "position_code": position.code,
                        "supervisor": position.supervisor_name,
                        "feishu_error": feishu_text.error,
                        "file_error": file_result.error,
                        "email_error": email_result.detail,
                    },
                    note="三个渠道都没送达主管，状态不推进，下一轮重试",
                )
        await self.session.commit()

        return PackageDispatchResult(
            position_code=position.code,
            position_title=position.title,
            supervisor=position.supervisor_name,
            received_count=received_count,
            passed_count=len(candidates),
            candidate_names=[c.name for c in candidates],
            review_count=len(review),
            review_names=[c.name for c in review if c.name],
            package_path=str(package_path),
            feishu_message_id=feishu_text.message_id,
            email_message_id=email_result.message_id,
            ok=delivered,
            error="; ".join(
                dict.fromkeys(
                    part for part in (feishu_text.error, file_result.error, email_result.detail) if part
                )
            ),
        )

    async def _target_open_id(self, position: Position) -> str:
        """这个岗位该把消息发到哪个 open_id。

        顺序：主管自助绑定的号 → 配置里预置的号（同步时已写进 position 快照）。
        直接读 ``position.supervisor_open_id`` 是不够的：那一列是**同步时的快照**，
        主管刚在群里绑完，下一次同步之前它还是旧的（甚至是空的）。
        """
        code = (position.department or "").strip()
        if code:
            row = await self.session.execute(
                select(Supervisor).where(Supervisor.code == code)
            )
            supervisor = row.scalars().first()
            if supervisor is not None:
                target = supervisor.effective_user_id(self.settings.chat_channel)
                if target:
                    return target
        return (position.supervisor_open_id or "").strip()

    async def _bound_chat_id(self, position: Position) -> str:
        """主管绑定时所在的部门群；没绑定群返回空字符串。

        这里**不做全局兜底**：调用方需要知道「是真的没有部门群」，
        才能决定走私聊还是停下告警，而不是把 A 部门简历发进全局群。
        """
        code = (position.department or "").strip()
        if not code:
            return ""
        row = await self.session.execute(select(Supervisor).where(Supervisor.code == code))
        supervisor = row.scalars().first()
        if supervisor is None:
            return ""
        # 运行期绑定的群优先；没有绑定就用 IT 预置的当前渠道部门群。
        return (
            (supervisor.chat_id or "").strip()
            or supervisor.preset_chat_id(self.settings.chat_channel)
        )

    async def _target_chat_id(self, position: Position) -> str:
        """这个岗位的文件该发到哪个群。

        只有切到「私聊推送」时才会用上：文本能按 ``open_id`` 发到人，
        但文件必须按 ``chat_id`` 发到某个会话。主管绑定时所在的群存在
        ``supervisor.chat_id`` 里，全局 ``FEISHU_CHAT_ID`` 只作兜底——
        否则一旦改成私聊模式，压缩包会继续发到那个全局测试群，
        主管自己收不到，却谁都看不出哪里错了。
        """
        code = (position.department or "").strip()
        if code:
            row = await self.session.execute(select(Supervisor).where(Supervisor.code == code))
            supervisor = row.scalars().first()
            if supervisor is not None and (supervisor.chat_id or "").strip():
                return supervisor.chat_id.strip()
        return self.settings.default_chat_id

    async def _alert_unbound_supervisor(self, position: Position) -> None:
        """主管没绑号导致发不出去时，第一时间告诉 HR 该找谁。

        不说的话，症状是「HR 看到机器人说今天收到 6 份，主管却什么都没收到」——
        两边都以为对方的问题。
        """
        hr_open_id = self.settings.hr_im_user_id
        if not hr_open_id:
            return
        channel_label = "钉钉" if self.settings.im_is_dingtalk else "飞书"
        text = (
            f"「{position.department}」的主管（{position.supervisor_name or '负责人'}）"
            f"还没绑定{channel_label}账号，{position.title} 的简历包没法发到他的{channel_label}。\n"
            "邮箱副本仍会照常发一份；让他在群里回一句"
            f"「绑定{position.department}」，绑完下一轮就直接发{channel_label}了。"
        )
        await self.notify_supervisor(hr_open_id, text, kind="supervisor_unbound")

    def _build_package(
        self,
        cycle_id: int,
        position: Position,
        candidates: Sequence[Candidate],
        received_count: int,
        *,
        review: Sequence[Candidate] = (),
        rejected: Sequence[Candidate] = (),
    ) -> tuple[Path, str]:
        """把该职位的简历打成 zip（含一份 summary.md），文件名体现部门与职位。

        「待复核」的简历放在 zip 内的 ``待复核/`` 子目录：主管要判断系统是不是判错，
        必须能读到原件；放在同一层又会和「已通过」混在一起，容易被误当成推荐名单。
        未通过的只列在筛选说明里（姓名 + 分数 + 原因），不放简历原件：
        目的是让「淘汰」这件事可见、可追，不是把淘汰者重新推给主管。
        """
        package_dir = self.settings.packages_dir / str(cycle_id)
        package_dir.mkdir(parents=True, exist_ok=True)
        timestamp = datetime.now().strftime("%Y%m%d%H%M")
        package_name = f"{position.department}-{position.title}-简历{len(candidates)}份-{timestamp}.zip"
        package_path = package_dir / package_name

        summary = self.render(
            "resume_package_summary.md",
            company_name=self.company.name,
            department=position.department,
            position_title=position.title,
            supervisor_name=position.supervisor_name,
            generated_at=datetime.now().strftime("%Y-%m-%d %H:%M"),
            received_count=received_count,
            passed_count=len(candidates),
            rule_version=position.rule_version,
            threshold=int(position.threshold),
            candidates=[
                {
                    "name": c.name,
                    "score": round(c.score, 1),
                    "education_level": c.education_level,
                    "school": c.school,
                    "major": c.major,
                    "years_experience": _fmt_years(c.years_experience),
                    "email": c.email,
                    "phone": c.phone,
                    "skills": "、".join(c.skills or []) or "—",
                    "project_highlights": "；".join(c.project_highlights or []) or "—",
                    "hit_detail": (c.score_detail or {}).get("reason", ""),
                    "resume_filename": c.resume_filename,
                    **_deep_fields(c),
                }
                for c in candidates
            ],
            review=[
                {
                    "name": c.name,
                    "score": round(c.score or 0, 1),
                    "dimension": _review_dimension(c),
                    "reason": _review_reason(c),
                }
                for c in review
            ],
            rejected=[
                {
                    "name": c.name or "未命名",
                    "score": round(c.score or 0, 1),
                    "reason": _reject_reason(c),
                }
                for c in rejected
            ],
            rejected_count=len(rejected),
        )

        with zipfile.ZipFile(package_path, "w", compression=zipfile.ZIP_DEFLATED) as archive:
            archive.writestr("00-筛选说明.md", summary)
            for index, candidate in enumerate(candidates, start=1):
                resume_path = resolve_resume_path(candidate.resume_path)
                if resume_path and resume_path.exists():
                    arcname = f"{index:02d}-{candidate.name or '候选人'}-{resume_path.name}"
                    archive.write(resume_path, arcname=arcname)
            for index, candidate in enumerate(review, start=1):
                resume_path = resolve_resume_path(candidate.resume_path)
                if resume_path and resume_path.exists():
                    arcname = f"待复核/{index:02d}-{candidate.name or '候选人'}-{resume_path.name}"
                    archive.write(resume_path, arcname=arcname)
        logger.info(
            "package.built",
            extra=log_extra(cycle_id=cycle_id, position=position.code, path=str(package_path)),
        )
        return package_path, package_name

    async def _send_supervisor_email(
        self,
        position: Position,
        candidates: Sequence[Candidate],
        package_path: Path,
        package_name: str,
        received_count: int,
    ) -> NoticeResult:
        """把简历包另发一份到主管邮箱：这样主管「直接在原邮件上回复」这条路径才成立。"""
        if not position.supervisor_email:
            return NoticeResult(ok=False, detail="主管未配置邮箱，跳过邮件副本")

        subject = (
            f"【简历筛选】{position.department}·{position.title} 本轮通过 {len(candidates)} 份"
            f"（共收到 {received_count} 份）"
        )
        body = (
            f"{position.supervisor_title or position.supervisor_name}，您好：\n\n"
            f"本轮 {position.department}「{position.title}」共收到 {received_count} 份简历，"
            f"经过智能筛选符合条件的为 {len(candidates)} 份，见附件压缩包。\n\n"
            f"通过筛选的候选人：{'、'.join(c.name for c in candidates)}\n\n"
            "请直接回复本邮件告知面试名单与时间，例如：\n"
            "「请通知张三、李四，下周三下午 14:00 来公司面试」\n\n"
            "（直接点「回复」，在正文里写名单和时间即可，不需要另外添加附件；\n"
            "  附件里的简历包供您查阅，无需回传。）\n\n"
            "本邮件含候选人个人信息，请勿转发给无关人员。\n\n"
            f"{self.company.name} HR 机器人\n"
        )

        token = uuid.uuid4().hex[:16]
        reply_to = self.mailbox.reply_address(token)
        message_id = self.mailbox.new_message_id()
        attachment = MailAttachment(
            filename=package_name,
            content_type="application/zip",
            data=package_path.read_bytes(),
        )
        result = await self.mailbox.send(
            to=position.supervisor_email,
            subject=subject,
            body_text=body,
            body_html=markdown_to_html(body),
            message_id=message_id,
            reply_to=reply_to,
            attachments=[attachment],
        )

        thread = await self.threads.create(
            token=token,
            root_message_id=message_id,
            kind=ThreadKind.RESUME_PACKAGE,
            subject=subject,
            reply_address=reply_to,
            counterpart_email=position.supervisor_email,
            position_id=position.id,
            meta={"package_name": package_name, "passed_count": len(candidates)},
        )
        await self._record_email_out(
            recipient=position.supervisor_email,
            subject=subject,
            body=body,
            message_id=message_id,
            ok=result.ok,
            error=result.error,
            position_id=position.id,
            thread_key=thread.token,
        )
        if not result.ok:
            logger.warning("mail.supervisor_copy_failed", extra=log_extra(error=result.error))
        return NoticeResult(ok=result.ok, message_id=message_id, detail=result.error)

    # --------------------------------------------- 面试通知：候选人（邮件）
    async def send_interview_notice(
        self,
        candidate: Candidate,
        position: Position,
        *,
        interview_time: datetime,
        location: str | None = None,
        notes: str = "",
        message_id: str | None = None,
        confirmed: bool = False,
    ) -> NoticeResult:
        """发送单封面试通知。

        ``confirmed=False``（默认）时受 ``interview_notice_require_confirm`` 管控：
        只生成草稿并挂起为 ``pending_approval``，绝不投递；只有 HR 走
        ``confirm_pending_interview_notices()`` 显式确认后才会真正发出。
        """
        if not candidate.email:
            return NoticeResult(ok=False, detail="候选人缺邮箱，无法发送面试通知")

        # 同一人、同一个时间再排一次 = 主管在重复确认，不该再发一封一模一样的通知。
        # 2026-11-14 实测：主管连说三遍「林浩然 25 号下午三点」，候选人收到 3 封邮件。
        # 判据是「状态已到过通知阶段」+「时间完全一致」；时间真变了（改期）照常发。
        if (
            not message_id
            and candidate.status
            in (CandidateStatus.INTERVIEW_NOTIFIED, CandidateStatus.INTERVIEW_PENDING_CONFIRM)
            and candidate.interview_time == interview_time
        ):
            logger.info(
                "interview.notice.unchanged_skipped",
                extra=log_extra(candidate_id=candidate.id, interview_time=interview_time.isoformat()),
            )
            return NoticeResult(ok=True, detail="时间与上次一致，未重复发送")

        when = format_interview_time(interview_time, self.settings.timezone)
        place = location or self.mailbox_config.interview_location or "地点待定"
        body = self.render(
            "interview_notice.md",
            candidate_name=candidate.name or "候选人",
            company_name=self.company.name,
            position_title=position.title,
            interview_time=when,
            location=place,
            hr_contact=self.company.hr_contact or f"{self.company.hr_name}（{self.company.hr_title}）",
            notes=notes,
            hr_signature=self._signature(),
        )
        subject = f"面试通知 | {self.company.name} | {position.title} | {when}"

        thread = await self.threads.find_for_candidate(candidate.id, kind=ThreadKind.INTERVIEW_NOTICE)
        token = thread.token if thread else uuid.uuid4().hex[:16]
        # 幂等键（§4-A.1a）：默认仍由 mailbox.new_message_id() 生成；补发时复用原 Message-ID
        message_id = message_id or self.mailbox.new_message_id()
        reply_to = self.mailbox.reply_address(token)
        ics = self._interview_ics(candidate, position, interview_time, place)

        # 幂等防重：同一 Message-ID 已成功发出（sent/mocked）→ 跳过，绝不发第二封
        delivered = await self.messages.find_delivered(message_id)
        if delivered is not None:
            logger.info(
                "interview.notice.duplicate_skipped",
                extra=log_extra(candidate_id=candidate.id, message_id=message_id),
            )
            return NoticeResult(ok=True, message_id=message_id, detail="已发送过，幂等跳过")

        # 人工确认闸门（测试期默认开启）：只挂起草稿，不调用 SMTP
        if self.settings.interview_notice_require_confirm and not confirmed:
            return await self._park_interview_notice(
                candidate,
                position,
                subject=subject,
                body=body,
                interview_time=interview_time,
                location=place,
                message_id=message_id,
                token=token,
            )

        result = await self.mailbox.send(
            to=candidate.email,
            subject=subject,
            body_text=body,
            body_html=markdown_to_html(body),
            message_id=message_id,
            reply_to=reply_to,
            attachments=[ics] if ics else [],
        )
        if thread is None:
            thread = await self.threads.create(
                token=token,
                root_message_id=message_id,
                kind=ThreadKind.INTERVIEW_NOTICE,
                subject=subject,
                reply_address=reply_to,
                counterpart_email=candidate.email,
                candidate_id=candidate.id,
                position_id=position.id,
                meta={"interview_time": interview_time.isoformat()},
            )
        elif message_id not in (thread.message_ids or []):
            await self.threads.append_message_id(thread, message_id)

        from_state = candidate.status
        if result.ok:
            candidate.status = CandidateStatus.INTERVIEW_NOTIFIED
        # 发送失败时状态**不推进**：候选人仍停在「主管已反馈」，
        # 下一轮 retry_failed_interview_notices 会按原 Message-ID 补发。
        # 面试时间照样落库——补发要用它，而且 HR 需要看到「本应是什么时候」。
        candidate.interview_time = interview_time
        candidate.interview_location = place
        await self.session.flush()

        await self._record_email_out(
            recipient=candidate.email,
            subject=subject,
            body=body,
            message_id=message_id,
            ok=result.ok,
            error=result.error,
            candidate_id=candidate.id,
            position_id=position.id,
            thread_key=thread.token,
        )
        await self.events.record(
            "interview.notice_sent" if result.ok else "interview.notice_failed",
            actor=Actor.ROBOT,
            object_type="candidate",
            object_id=candidate.id,
            from_state=from_state,
            to_state=candidate.status,
            detail={
                "position_code": position.code,
                "interview_time": interview_time.isoformat(),
                "location": place,
                "message_id": message_id,
                "mode": result.mode if hasattr(result, "mode") else self.settings.mail_mode,
                "error": result.error,
            },
            note="" if result.ok else "发送失败：状态未推进，等下一轮按原 Message-ID 补发",
        )
        if not result.ok:
            logger.warning(
                "interview.notice.send_failed",
                extra=log_extra(candidate_id=candidate.id, message_id=message_id, error=result.error),
            )
            await self.alert_hr(
                f"面试通知发送失败：{candidate.name or '候选人'}（{candidate.email}），"
                f"原因：{result.error or '未知'}。\n"
                "状态没有推进，系统会在下一轮自动重试；如果连续失败，请检查邮箱地址。",
                kind="interview_notice_failed",
                candidate_id=candidate.id,
                position_id=position.id,
            )
        await self.session.commit()
        return NoticeResult(ok=result.ok, message_id=message_id, detail=result.error)

    # ------------------------------------------------- 人工确认闸门（测试期）
    async def _park_interview_notice(
        self,
        candidate: Candidate,
        position: Position,
        *,
        subject: str,
        body: str,
        interview_time: datetime,
        location: str,
        message_id: str,
        token: str,
    ) -> NoticeResult:
        """把面试通知存成 pending_approval 草稿，等 HR 确认后再发。

        不动 smtp、不写「已发送」，候选人状态停在 INTERVIEW_PENDING_CONFIRM。
        确认入口见 ``confirm_pending_interview_notices()``。
        """
        from_state = candidate.status
        candidate.status = CandidateStatus.INTERVIEW_PENDING_CONFIRM
        candidate.interview_time = interview_time
        candidate.interview_location = location
        await self.session.flush()

        await self._record_email_out(
            recipient=candidate.email,
            subject=subject,
            body=body,
            message_id=message_id,
            ok=True,
            candidate_id=candidate.id,
            position_id=position.id,
            thread_key=token,
            status="pending_approval",
        )
        await self.events.record(
            "interview.notice_pending_approval",
            actor=Actor.ROBOT,
            object_type="candidate",
            object_id=candidate.id,
            from_state=from_state,
            to_state=candidate.status,
            detail={
                "position_code": position.code,
                "interview_time": interview_time.isoformat(),
                "location": location,
                "message_id": message_id,
                "recipient": candidate.email,
                "subject": subject,
            },
            note="面试通知已生成草稿，等待 HR 人工确认后发送（未投递）",
        )
        await self.session.commit()
        logger.info(
            "interview.notice.parked",
            extra=log_extra(candidate_id=candidate.id, recipient=candidate.email),
        )
        return NoticeResult(
            ok=True,
            message_id=message_id,
            detail="已挂起：等待人工确认后发送（未投递）",
            pending=True,
        )

    async def pending_interview_notices(self) -> list[Message]:
        """列出所有待确认的面试通知草稿（按创建顺序）。"""
        result = await self.session.execute(
            select(Message)
            .where(
                Message.channel == Channel.EMAIL,
                Message.direction == Direction.OUTBOUND,
                Message.status == "pending_approval",
            )
            .order_by(Message.id)
        )
        return list(result.scalars().all())

    async def confirm_pending_interview_notices(
        self, message_ids: Sequence[int] | None = None
    ) -> list[NoticeResult]:
        """HR 确认后，把挂起的面试通知真正发出去。

        ``message_ids`` 为空表示发送全部待确认项；发送成功后原草稿标记 superseded，
        并沿用原 Message-ID，天然幂等（重复确认不会发第二封）。
        """
        pending = await self.pending_interview_notices()
        if message_ids:
            wanted = {int(mid) for mid in message_ids}
            pending = [row for row in pending if row.id in wanted]

        results: list[NoticeResult] = []
        for record in pending:
            candidate = (
                await self.session.get(Candidate, record.candidate_id)
                if record.candidate_id
                else None
            )
            position = (
                await self.session.get(Position, record.position_id) if record.position_id else None
            )
            if candidate is None or position is None or not candidate.interview_time:
                logger.warning(
                    "interview.notice.confirm_skipped",
                    extra=log_extra(message_id=record.external_id),
                )
                continue

            result = await self.send_interview_notice(
                candidate,
                position,
                interview_time=candidate.interview_time,
                location=candidate.interview_location,
                message_id=record.external_id,
                confirmed=True,
            )
            record.status = "superseded"
            await self.session.flush()
            results.append(result)

        await self.session.commit()
        return results

    async def _approval_text(
        self, pending: Sequence[Message], supervisor_title: str
    ) -> tuple[str, list[dict[str, object]]]:
        """拼「是否确认发送」的请示正文。

        飞书请示与邮件请示共用这一份文字：两处各写一份的话，改了一边忘了另一边，
        主管在邮箱和飞书看到的条目编号会对不上，回复「确认 2」就发错人。
        """
        items: list[dict[str, object]] = []
        first_time: datetime | None = None
        first_location = ""
        for index, record in enumerate(pending, start=1):
            candidate = (
                await self.session.get(Candidate, record.candidate_id) if record.candidate_id else None
            )
            position = (
                await self.session.get(Position, record.position_id) if record.position_id else None
            )
            if candidate is not None and first_time is None:
                first_time = candidate.interview_time
                first_location = candidate.interview_location or ""
            score = candidate.score if candidate is not None else None
            items.append(
                {
                    "index": index,
                    "name": (candidate.name if candidate else "") or "未命名",
                    "email": (candidate.email if candidate else "") or record.recipient or "（缺邮箱）",
                    "position_title": position.title if position else "（未归位）",
                    "score": f"{score:.1f}" if score is not None else "-",
                }
            )

        text = self.render(
            "feishu_approval_request.md",
            supervisor_title=supervisor_title or "HR",
            count=len(items),
            items=items,
            interview_time=(
                format_interview_time(first_time, self.settings.timezone) if first_time else "待定"
            ),
            location=first_location or self.mailbox_config.interview_location or "地点待定",
            company_name=self.company.name,
        )
        return text, items

    async def request_interview_approval(
        self,
        open_id: str,
        *,
        supervisor_title: str = "HR",
    ) -> NoticeResult:
        """在飞书向 HR 本人发一条「是否确认发送」的请示（不投递任何邮件）。

        只在存在 ``pending_approval`` 草稿时才有意义；HR 回复「确认 / 确认 1,3 / 取消」
        由 ``FeedbackService._handle_interview_approval()`` 接住并调用
        ``confirm_pending_interview_notices()`` / ``cancel_pending_interview_notices()``。
        """
        pending = await self.pending_interview_notices()
        if not pending:
            return NoticeResult(ok=False, detail="当前没有待确认的面试通知")

        text, items = await self._approval_text(pending, supervisor_title)
        result = await self.feishu.push_text(open_id, text)
        await self._record_feishu_out(
            recipient=self._feishu_recipient(open_id),
            body=text,
            message_id=result.message_id,
            ok=result.ok,
            error=result.error,
            parsed={
                "kind": "interview_approval_request",
                "pending_ids": [row.id for row in pending],
            },
        )
        await self.events.record(
            "interview.approval_requested",
            actor=Actor.ROBOT,
            object_type="message",
            object_id=None,
            detail={
                "open_id": open_id,
                "pending_count": len(items),
                "pending_ids": [row.id for row in pending],
                "feishu_ok": result.ok,
                "feishu_error": result.error,
            },
            note=f"已通过飞书向 HR 请示：{len(items)} 份面试通知待确认，暂未投递",
        )
        await self.session.commit()
        logger.info(
            "interview.approval.requested",
            extra=log_extra(open_id=open_id, pending=len(items), ok=result.ok),
        )
        return NoticeResult(ok=result.ok, message_id=result.message_id, detail=result.error)

    async def request_interview_approval_by_email(
        self,
        to_address: str,
        *,
        supervisor_title: str = "HR",
    ) -> NoticeResult:
        """用邮件发「是否确认发送」的请示（主管在邮箱里回一句「确认」即可）。

        为什么需要它：主管是从邮箱发来的指令，再跑去飞书问他就问错了地方——他人在邮箱，
        看不到那条请示，面试通知会一直挂在 ``pending_approval``，看着像机器人没反应。
        规则是「指令从哪个渠道来，请示就回哪个渠道」。

        线程登记成 ``INTERVIEW_APPROVAL``：主管回的「确认」是一封新邮件，
        只有挂在当前线程上，``EmailThreadService.match()`` 才认得出他是主管而非候选人。
        """
        if not to_address:
            return NoticeResult(ok=False, detail="主管未配置邮箱，无法发确认请示")

        pending = await self.pending_interview_notices()
        if not pending:
            return NoticeResult(ok=False, detail="当前没有待确认的面试通知")

        text, items = await self._approval_text(pending, supervisor_title)
        subject = f"【待确认】{len(items)} 份面试通知，回复「确认」发送"
        token = uuid.uuid4().hex[:16]
        reply_to = self.mailbox.reply_address(token)
        message_id = self.mailbox.new_message_id()
        position_id = pending[0].position_id

        result = await self.mailbox.send(
            to=to_address,
            subject=subject,
            body_text=text,
            body_html=markdown_to_html(text),
            message_id=message_id,
            reply_to=reply_to,
        )
        thread = await self.threads.create(
            token=token,
            root_message_id=message_id,
            kind=ThreadKind.INTERVIEW_APPROVAL,
            subject=subject,
            reply_address=reply_to,
            counterpart_email=to_address,
            position_id=position_id,
        )
        await self._record_email_out(
            recipient=to_address,
            subject=subject,
            body=text,
            message_id=message_id,
            ok=result.ok,
            error=result.error,
            position_id=position_id,
            thread_key=thread.token,
        )
        await self.events.record(
            "interview.approval_requested",
            actor=Actor.ROBOT,
            object_type="message",
            object_id=None,
            detail={
                "email": to_address,
                "channel": "email",
                "pending_count": len(items),
                "pending_ids": [row.id for row in pending],
                "mail_ok": result.ok,
                "mail_error": result.error,
            },
            note=f"已通过邮件向 HR 请示：{len(items)} 份面试通知待确认，暂未投递",
        )
        await self.session.commit()
        logger.info(
            "interview.approval.requested_email",
            extra=log_extra(to=to_address, pending=len(items), ok=result.ok),
        )
        return NoticeResult(ok=result.ok, message_id=message_id, detail=result.error)

    async def notify_supervisor_by_email(
        self,
        to_address: str,
        text: str,
        *,
        subject: str = "【面试安排】处理结果",
        kind: str = "generic",
        position_id: int | None = None,
    ) -> NoticeResult:
        """把处理结果回一封邮件给主管。

        主管用邮件说话时，飞书那条回执他一辈子看不到——处理结果必须回到他说话的地方，
        否则「我回了一封邮件，然后就没了」。飞书那条摘要仍然照发，两边都能查。
        """
        if not to_address:
            return NoticeResult(ok=False, detail="主管未配置邮箱")
        message_id = self.mailbox.new_message_id()
        result = await self.mailbox.send(
            to=to_address,
            subject=subject,
            body_text=text,
            body_html=markdown_to_html(text),
            message_id=message_id,
        )
        await self._record_email_out(
            recipient=to_address,
            subject=subject,
            body=text,
            message_id=message_id,
            ok=result.ok,
            error=result.error,
            position_id=position_id,
            status=None if result.ok else "failed",
        )
        await self.session.commit()
        logger.info(
            "mail.supervisor_result",
            extra=log_extra(to=to_address, kind=kind, ok=result.ok),
        )
        return NoticeResult(ok=result.ok, message_id=message_id, detail=result.error)

    async def cancel_pending_interview_notices(
        self, message_ids: Sequence[int] | None = None
    ) -> int:
        """HR 在飞书回复「取消」：把挂起的草稿作废，候选人退回已分发状态。"""
        pending = await self.pending_interview_notices()
        if message_ids:
            wanted = {int(mid) for mid in message_ids}
            pending = [row for row in pending if row.id in wanted]

        cancelled = 0
        for record in pending:
            candidate = (
                await self.session.get(Candidate, record.candidate_id)
                if record.candidate_id
                else None
            )
            from_state = candidate.status if candidate is not None else None
            if candidate is not None and candidate.status == CandidateStatus.INTERVIEW_PENDING_CONFIRM:
                candidate.status = CandidateStatus.DISPATCHED
                candidate.interview_time = None
                candidate.interview_location = ""
            record.status = "cancelled"
            await self.events.record(
                "interview.notice_cancelled",
                actor=Actor.HR,
                object_type="candidate",
                object_id=record.candidate_id,
                from_state=from_state,
                to_state=candidate.status if candidate is not None else None,
                detail={
                    "message_id": record.external_id,
                    "recipient": record.recipient,
                    "subject": record.subject,
                },
                note="HR 回复取消，面试通知作废且未投递",
            )
            cancelled += 1

        await self.session.commit()
        return cancelled

    async def send_interview_notices(
        self,
        candidates: Iterable[Candidate],
        position: Position,
        *,
        interview_time: datetime,
        location: str | None = None,
        notes: str = "",
    ) -> list[NoticeResult]:
        results = []
        for candidate in candidates:
            results.append(
                await self.send_interview_notice(
                    candidate, position, interview_time=interview_time, location=location, notes=notes
                )
            )
        return results

    # ------------------------------------------------- 幂等补发（§4-A.1(b)）
    async def retry_failed_interview_notices(self) -> list[NoticeResult]:
        """补发历史上发送失败的面试通知邮件。

        范式：失败时不立即重试（候选人绝不连收多封），由下一轮 / 人工触发本入口；
        每条失败记录按**原 Message-ID** 走 send_interview_notice 的幂等检查后补发，
        已成功发出的自动跳过，因此补发不产生重复邮件。
        """
        failed = await self.messages.list_failed_outbound(channel=Channel.EMAIL)
        results: list[NoticeResult] = []
        for record in failed:
            # 主管简历包邮件（candidate_id 为空）的失败由 dispatch_cycle 处理，不在本入口补发
            if not record.candidate_id:
                continue
            candidate = await self.candidates.get(record.candidate_id)
            if candidate is None or not candidate.email or not candidate.interview_time or not candidate.position_id:
                logger.warning(
                    "retry.notice.skipped",
                    extra=log_extra(message_id=record.external_id, reason="候选人/时间/职位信息缺失"),
                )
                continue
            # 改期确认邮件依赖主管已确认的新时间（I-06），自动补发有越权风险，留给人工处理
            if "调整" in record.subject:
                logger.warning(
                    "retry.reschedule_manual",
                    extra=log_extra(message_id=record.external_id, candidate_id=candidate.id),
                )
                continue
            position = await self.session.get(Position, candidate.position_id)
            if position is None:
                continue
            # G-08：补发有上限。同一封邮件反复失败时，继续自动重试只会掩盖
            # 「邮箱地址本身无效」，把问题留在日志里没人看。
            attempts = await self.messages.count_failed(record.external_id)
            if attempts > max(0, int(self.settings.outbound_max_retry)):
                logger.warning(
                    "retry.notice.exhausted",
                    extra=log_extra(
                        message_id=record.external_id,
                        candidate_id=candidate.id,
                        attempts=attempts,
                    ),
                )
                await self.alert_hr(
                    f"面试通知连续 {attempts} 次发送失败：{candidate.name or '候选人'}"
                    f"（{candidate.email}）。已停止自动重试，请核对邮箱地址后人工补发。",
                    kind="interview_notice_retry_exhausted",
                    candidate_id=candidate.id,
                    position_id=position.id,
                )
                continue
            result = await self.send_interview_notice(
                candidate, position, interview_time=candidate.interview_time, message_id=record.external_id
            )
            logger.info(
                "retry.notice.done",
                extra=log_extra(
                    candidate_id=candidate.id,
                    message_id=record.external_id,
                    ok=result.ok,
                    detail=result.detail,
                ),
            )
            results.append(result)
        return results

    async def retry_failed_feishu_messages(self) -> int:
        """补发失败的出站飞书消息，返回实际补发条数。

        飞书 message_id 由服务端在发送成功后才生成，无法预生成幂等键，
        因此按「收件人 + 正文精确匹配」查重（应用层查表，§4-A.1a 边界内）：
        同内容已成功发出的不再重发；简历包文件消息无法用文本通道补发，留给人工。
        """
        failed = await self.messages.list_failed_outbound(channel=self.settings.chat_channel)
        resent = 0
        for record in failed:
            if not record.recipient or not record.body:
                continue
            if (record.parsed or {}).get("kind") == "resume_package_file":
                logger.warning(
                    "retry.feishu_file_manual",
                    extra=log_extra(recipient=record.recipient, message_id=record.external_id),
                )
                continue
            delivered = await self.messages.find_delivered_by_content(
                channel=self.settings.chat_channel, recipient=record.recipient, body=record.body
            )
            if delivered is not None:
                continue
            result = await self.feishu.push_text(record.recipient, record.body)
            await self._record_feishu_out(
                recipient=record.recipient,
                body=record.body,
                message_id=result.message_id,
                ok=result.ok,
                error=result.error,
                position_id=record.position_id,
                candidate_id=record.candidate_id,
                thread_key=record.thread_key,
                parsed=record.parsed or {"kind": "retry"},
            )
            if result.ok:
                resent += 1
                logger.info(
                    "retry.feishu.done",
                    extra=log_extra(recipient=record.recipient, message_id=result.message_id),
                )
            else:
                logger.warning(
                    "retry.feishu.failed",
                    extra=log_extra(recipient=record.recipient, error=result.error),
                )
        await self.session.commit()
        return resent

    # ------------------------------------------------- 面试提醒（24h / 1h）
    def _interview_ics(
        self,
        candidate: Candidate,
        position: Position,
        interview_time: datetime,
        location: str,
    ) -> MailAttachment | None:
        if not candidate.email:
            return None
        uid = (
            f"candidate-{candidate.id or 0}-"
            f"{interview_time.strftime('%Y%m%dT%H%M')}@ai-hr"
        )
        content = build_interview_ics(
            uid=uid,
            candidate_name=candidate.name or "候选人",
            candidate_email=candidate.email,
            position_title=position.title,
            company_name=self.company.name,
            start_utc=interview_time,
            location=location,
            hr_email=self.settings.hr_mailbox,
            hr_name=self.company.hr_name or "HR",
        )
        return MailAttachment(
            filename=f"面试邀请-{candidate.name or '候选人'}.ics",
            content_type="text/calendar; charset=UTF-8",
            data=content.encode("utf-8"),
        )

    async def send_interview_reminder(
        self,
        candidate: Candidate,
        position: Position,
        *,
        window_hours: int,
    ) -> NoticeResult:
        """面试前 24h / 1h 的邮件提醒；失败立即重试一次（G-05）。"""
        if not candidate.email or candidate.interview_time is None:
            return NoticeResult(ok=False, detail="候选人缺邮箱或面试时间")
        when = format_interview_time(candidate.interview_time, self.settings.timezone)
        place = (
            candidate.interview_location
            or self.mailbox_config.interview_location
            or "地点待定"
        )
        body = self.render(
            "interview_reminder.md",
            candidate_name=candidate.name or "候选人",
            company_name=self.company.name,
            position_title=position.title,
            interview_time=when,
            location=place,
            window_hours=window_hours,
            hr_contact=self.company.hr_contact
            or f"{self.company.hr_name}（{self.company.hr_title}）",
            hr_signature=self._signature(),
        )
        subject = (
            f"面试提醒（还有 {window_hours} 小时） | {self.company.name} | "
            f"{position.title} | {when}"
        )

        thread = await self.threads.find_for_candidate(
            candidate.id, kind=ThreadKind.INTERVIEW_NOTICE
        )
        token = thread.token if thread else uuid.uuid4().hex[:16]
        reply_to = self.mailbox.reply_address(token)
        ics = self._interview_ics(
            candidate, position, candidate.interview_time, place
        )

        result = None
        sent_id = ""
        # 重试一次：提醒本身失败不能再等下一轮，否则「1 小时前提醒」会变成
        # 面试结束后才到。
        for attempt in (1, 2):
            sent_id = self.mailbox.new_message_id()
            result = await self.mailbox.send(
                to=candidate.email,
                subject=subject,
                body_text=body,
                body_html=markdown_to_html(body),
                message_id=sent_id,
                reply_to=reply_to,
                attachments=[ics] if ics else [],
            )
            if result.ok or attempt == 2:
                break
            logger.warning(
                "interview.reminder.retry",
                extra=log_extra(candidate_id=candidate.id, window=window_hours, error=result.error),
            )

        assert result is not None
        await self._record_email_out(
            recipient=candidate.email,
            subject=subject,
            body=body,
            message_id=sent_id,
            ok=result.ok,
            error=result.error,
            candidate_id=candidate.id,
            position_id=position.id,
            thread_key=thread.token if thread else "",
        )
        if result.ok:
            await self.events.record(
                "interview.reminder_sent",
                actor=Actor.ROBOT,
                object_type="candidate",
                object_id=candidate.id,
                from_state=candidate.status,
                to_state=candidate.status,
                detail={
                    "window_hours": window_hours,
                    "interview_time": candidate.interview_time.isoformat(),
                    "message_id": sent_id,
                },
                note=f"面试前 {window_hours} 小时提醒已发送",
            )
        else:
            await self.alert_hr(
                f"面试提醒发送失败：{candidate.name or '候选人'}（{candidate.email}），"
                f"原因：{result.error or '未知'}。请人工提醒候选人。",
                kind="interview_reminder_failed",
                candidate_id=candidate.id,
                position_id=position.id,
            )
        await self.session.commit()
        return NoticeResult(ok=result.ok, message_id=sent_id, detail=result.error)

    async def send_reschedule_confirmation(
        self,
        candidate: Candidate,
        position: Position,
        *,
        new_time: datetime,
        old_time: datetime | None,
        location: str | None = None,
    ) -> NoticeResult:
        if not candidate.email:
            return NoticeResult(ok=False, detail="候选人缺邮箱")

        when = format_interview_time(new_time, self.settings.timezone)
        place = location or candidate.interview_location or self.mailbox_config.interview_location or "地点待定"
        body = self.render(
            "interview_update.md",
            candidate_name=candidate.name or "候选人",
            old_interview_time=format_interview_time(old_time, self.settings.timezone) if old_time else "（未记录）",
            interview_time=when,
            location=place,
            position_title=position.title,
            hr_contact=self.company.hr_contact or f"{self.company.hr_name}（{self.company.hr_title}）",
            hr_signature=self._signature(),
        )
        subject = f"面试时间调整确认 | {self.company.name} | {position.title} | {when}"

        thread = await self.threads.find_for_candidate(candidate.id, kind=ThreadKind.INTERVIEW_NOTICE)
        token = thread.token if thread else uuid.uuid4().hex[:16]
        message_id = self.mailbox.new_message_id()
        reply_to = self.mailbox.reply_address(token)
        references = list(thread.message_ids or []) if thread else []
        ics = self._interview_ics(candidate, position, new_time, place)

        result = await self.mailbox.send(
            to=candidate.email,
            subject=subject,
            body_text=body,
            body_html=markdown_to_html(body),
            message_id=message_id,
            in_reply_to=references[-1] if references else "",
            references=references,
            reply_to=reply_to,
            attachments=[ics] if ics else [],
        )
        if thread is None:
            thread = await self.threads.create(
                token=token,
                root_message_id=message_id,
                kind=ThreadKind.INTERVIEW_NOTICE,
                subject=subject,
                reply_address=reply_to,
                counterpart_email=candidate.email,
                candidate_id=candidate.id,
                position_id=position.id,
            )
        else:
            await self.threads.append_message_id(thread, message_id)

        from_state = candidate.status
        if result.ok:
            candidate.status = CandidateStatus.INTERVIEW_NOTIFIED
        # 改期确认发不出去就保持原状态：候选人以为没改、主管以为改了，
        # 这种「两边认知不一致」比一封没发出去的邮件严重得多。
        candidate.interview_time = new_time
        candidate.interview_location = place
        await self.session.flush()

        await self._record_email_out(
            recipient=candidate.email,
            subject=subject,
            body=body,
            message_id=message_id,
            ok=result.ok,
            error=result.error,
            candidate_id=candidate.id,
            position_id=position.id,
            thread_key=thread.token,
        )
        await self.events.record(
            "interview.rescheduled",
            actor=Actor.ROBOT,
            object_type="candidate",
            object_id=candidate.id,
            from_state=from_state,
            to_state=candidate.status,
            detail={"new_time": new_time.isoformat(), "old_time": old_time.isoformat() if old_time else None},
        )
        if not result.ok:
            await self.alert_hr(
                f"改期确认邮件发送失败：{candidate.name or '候选人'}（{candidate.email}），"
                f"原因：{result.error or '未知'}。\n"
                "候选人和主管对时间的认知可能不一致，请人工联系候选人。",
                kind="reschedule_notice_failed",
                candidate_id=candidate.id,
                position_id=position.id,
            )
        await self.session.commit()
        return NoticeResult(ok=result.ok, message_id=message_id, detail=result.error)

    # ------------------------------------------------- 撤回：已发出的面试通知
    async def send_interview_withdrawal(
        self,
        candidate: Candidate,
        position: Position,
        *,
        reason: str = "",
    ) -> NoticeResult:
        """给**已经收到面试通知**的候选人补一封撤销邮件。

        面试通知发出去就收不回（SMTP 没有撤回），唯一能做的是**尽快再发一封
        明确的撤销通知**，挂在同一邮件线程上（In-Reply-To 原通知），候选人
        看到的不是一封来路不明的新邮件，而是原通知的更正。

        发送失败时状态**不回退**——候选人那边「面试有效」的认知还在，
        必须留在 INTERVIEW_NOTIFIED 上让 HR 看到并人工处理（电话/补发）。
        """
        if not candidate.email:
            return NoticeResult(ok=False, detail="候选人缺邮箱，无法发送撤销通知")

        old_time = candidate.interview_time
        when = format_interview_time(old_time, self.settings.timezone) if old_time else "（未记录）"
        place = candidate.interview_location or self.mailbox_config.interview_location or "地点待定"
        body = self.render(
            "interview_withdrawal.md",
            candidate_name=candidate.name or "候选人",
            position_title=position.title,
            interview_time=when,
            location=place,
            reason=reason,
            hr_signature=self._signature(),
        )
        subject = f"面试安排撤销 | {self.company.name} | {position.title} | {when}"

        thread = await self.threads.find_for_candidate(candidate.id, kind=ThreadKind.INTERVIEW_NOTICE)
        message_id = self.mailbox.new_message_id()
        references = list(thread.message_ids or []) if thread else []
        result = await self.mailbox.send(
            to=candidate.email,
            subject=subject,
            body_text=body,
            body_html=markdown_to_html(body),
            message_id=message_id,
            in_reply_to=references[-1] if references else "",
            references=references,
            reply_to=self.mailbox.reply_address(thread.token) if thread else "",
        )
        if thread is not None:
            await self.threads.append_message_id(thread, message_id)

        await self._record_email_out(
            recipient=candidate.email,
            subject=subject,
            body=body,
            message_id=message_id,
            ok=result.ok,
            error=result.error,
            candidate_id=candidate.id,
            position_id=position.id,
            thread_key=thread.token if thread else "",
        )
        await self.session.commit()
        if not result.ok:
            logger.warning(
                "interview.withdrawal.send_failed",
                extra=log_extra(candidate_id=candidate.id, message_id=message_id, error=result.error),
            )
        return NoticeResult(ok=result.ok, message_id=message_id, detail=result.error)

    # ------------------------------------------------------ 飞书：给主管的
    async def notify_supervisor(
        self,
        open_id: str,
        text: str,
        *,
        position_id: int | None = None,
        candidate_id: int | None = None,
        thread_key: str = "",
        kind: str = "generic",
        chat_id: str = "",
    ) -> NoticeResult:
        """给主管或 HR 发飞书文本，按「绑定群 → HR 群 → 配置兜底」选会话。

        路由顺序（G-07 多群拓扑）：
        1. 调用方显式指定的 ``chat_id``（派发时是主管绑定群）；
        2. HR 的 open_id → ``FEISHU_HR_CHAT_ID``（HR 协调群）；
        3. 该 open_id 对应主管的 ``bound_chat_id``（部门群）；
        4. 都没有 → 保留原有 ``push_text`` 行为（群模式全局群 / 私聊模式个人）。

        2026-12-10 追加：目标标识是邮箱地址时走邮件，不去调飞书私聊。
        """
        target = (open_id or "").strip()
        if not target:
            return NoticeResult(ok=False, detail="缺少接收人")
        if not self.settings.im_enabled and "@" not in target:
            # 纯邮件模式没有 IM 目标；调用方应通过 notify_supervisor_by_email 发回执。
            return NoticeResult(ok=False, detail="IM 未启用（email-only）")
        if "@" in target:
            # 邮件渠道没有 open_id：主管在邮箱里说「绑定技术部」，回执要回到他的邮箱。
            # 拿一个邮箱地址去调飞书私聊只会得到「用户不存在」，看上去像功能坏了。
            # 只认「含 @」：飞书 open_id 是 ou_ 开头、钉钉 userId 是纯数字，都不会含 @。
            subject = (
                "【部门绑定】处理结果"
                if kind.startswith(("bind", "unbind"))
                else "【面试安排】处理结果"
            )
            return await self.notify_supervisor_by_email(
                target, text, subject=subject, kind=kind, position_id=position_id
            )
        target_chat = (chat_id or "").strip()
        hr_open_id = self.settings.hr_im_user_id
        # 切到钉钉后，存量主管可能还只有飞书 open_id 投影。直接拿它调钉钉接口
        # 会得到「用户不存在」，看上去像系统坏了。这里提前拦住并告警 HR。
        # 判定必须看「是不是飞书号形态」（ou_ 前缀）：钉钉 userId / staffId 是纯数字
        # 或工号，永远不会以 ou_ 开头。2026-12-04 之前这里只判断「不在 dingtalk
        # 绑定表里」，结果正在申请绑定的钉钉主管（还没有绑定记录）连
        # 「申请已提交，等 HR 确认」都收不到——绑定流程直接卡死。
        if (
            self.settings.im_is_dingtalk
            and open_id
            and open_id != hr_open_id
            and not target_chat
            and open_id.startswith("ou_")
        ):
            bound = await self.session.execute(
                select(SupervisorBinding.id)
                .where(
                    SupervisorBinding.channel == "dingtalk",
                    SupervisorBinding.external_user_id == open_id,
                )
                .limit(1)
            )
            if bound.first() is None:
                logger.warning(
                    "dingtalk.supervisor_not_bound",
                    extra=log_extra(open_id=open_id, position_id=position_id),
                )
                await self.alert_hr(
                    f"主管 {open_id} 还没有在钉钉完成绑定，这条消息未发送：{text[:80]}"
                )
                return NoticeResult(ok=False, detail="dingtalk_supervisor_not_bound")
        if not target_chat and open_id and open_id == hr_open_id:
            # hr_chat_id 已按当前渠道取值（飞书 FEISHU_HR_CHAT_ID / 钉钉 DINGTALK_HR_CHAT_ID）。
            # 平台判断收敛在配置层，这里只回答「HR 该进哪个群」——原实现写死
            # feishu_hr_chat_id，切到钉钉后 HR 告警与面试确认会静默发不出去。
            target_chat = self.settings.hr_chat_id
        if not target_chat and open_id and open_id != hr_open_id:
            if open_id.startswith("oc_"):
                # 历史调用方把「群 chat_id」放在 open_id 参数里，直接按会话发。
                target_chat = open_id
            else:
                target_chat = await self._bound_chat_of(open_id)
        if not target_chat and position_id:
            # 回执/排期摘要可能拿的是配置快照里的 open_id，不是一个已绑定的号；
            # 用岗位反查部门主管的绑定群，避免又掉回全局群。
            position = await self.session.get(Position, position_id)
            if position is not None:
                target_chat = await self._bound_chat_id(position)

        if target_chat:
            result = await self.feishu.push_text_to_chat(target_chat, text)
            recipient = f"feishu-chat:{target_chat}"
        else:
            result = await self.feishu.push_text(open_id, text)
            recipient = self._feishu_recipient(open_id)

        await self._record_feishu_out(
            recipient=recipient,
            body=text,
            message_id=result.message_id,
            ok=result.ok,
            error=result.error,
            position_id=position_id,
            candidate_id=candidate_id,
            thread_key=thread_key,
            parsed={"kind": kind},
        )
        await self.session.commit()
        return NoticeResult(ok=result.ok, message_id=result.message_id, detail=result.error)

    async def _bound_chat_of(self, open_id: str) -> str:
        """按主管绑定的 open_id 找 TA 绑定时所在的群（部门群）。"""
        if not open_id:
            return ""
        row = await self.session.execute(
            select(Supervisor).where(Supervisor.bound_open_id == open_id).limit(1)
        )
        supervisor = row.scalars().first()
        return (supervisor.chat_id or "").strip() if supervisor is not None else ""

    def _feishu_recipient(self, open_id: str) -> str:
        """留痕里的收件人：群模式下记 ``<渠道>-group``，避免把「群」写成某个人的 ID。

        方法名沿用历史叫法（8 处调用），但取值按当前渠道走——否则切到钉钉后
        所有群消息在 ``messages.recipient`` 里都被记成个人 userId，排查时会误判
        「这条是私聊发的」。
        """
        if self.settings.im_is_dingtalk:
            return "dingtalk-group" if self.settings.dingtalk_group_push else open_id
        return "feishu-group" if self.settings.feishu_group_push else open_id

    async def send_receipt_to_supervisor(
        self,
        supervisor_open_id: str,
        *,
        supervisor_title: str,
        position: Position,
        candidates: Sequence[Candidate],
        interview_time: datetime,
        location: str,
    ) -> NoticeResult:
        text = self.render(
            "feishu_receipt.md",
            supervisor_title=supervisor_title,
            candidate_count=len(candidates),
            candidates=[{"name": c.name, "email": c.email} for c in candidates],
            interview_time=format_interview_time(interview_time, self.settings.timezone),
            location=location,
            position_title=position.title,
            company_name=self.company.name,
        )
        return await self.notify_supervisor(
            supervisor_open_id,
            text,
            position_id=position.id,
            kind="interview_receipt",
        )

    async def send_schedule_summary(
        self,
        supervisor_open_id: str,
        *,
        supervisor_title: str,
        items: Sequence[dict[str, object]],
        location: str,
        draft_mode: bool = False,
        pending_count: int = 0,
        failed: Sequence[dict[str, str]] = (),
    ) -> NoticeResult:
        """一条消息说清「安排了谁、各自什么时间、在哪里」。

        为什么不按岗位拆成多条回执、也不再追加「请确认」：
        主管一句话点了 3 个人，机器人的回执如果拆成「2 份待确认」「3 份待确认」
        两条，等于让他把同一件事说两遍；而 ``request_interview_approval`` 是拿
        第一条候选人的时间套给所有人，周涛的「今天 15:00」会被写成
        「11-18 14:00」——时间必须逐人对，不能取第一条当代表。
        """
        text = self.render(
            "feishu_schedule_summary.md",
            supervisor_title=supervisor_title,
            count=len(items),
            items=list(items),
            location=location,
            draft_mode=draft_mode,
            pending_count=pending_count,
            # 演练模式（MAIL_MODE=mock）不能写「已发到候选人邮箱」，
            # 也不能写「只存草稿」——那是审批闸门的事，两件事必须分开说。
            mail_live=self.settings.mail_live,
            failed=list(failed),
            failed_count=len(failed),
        )
        return await self.notify_supervisor(
            supervisor_open_id,
            text,
            kind="interview_schedule_summary",
        )

    async def notify_supervisor_about_candidate(
        self,
        *,
        supervisor_open_id: str,
        supervisor_title: str,
        candidate: Candidate,
        position: Position,
        intent: str,
        proposed_time: datetime | None,
        candidate_message: str,
        action_hint: str,
    ) -> NoticeResult:
        intent_labels = {
            "reschedule": "希望改期",
            "decline": "放弃面试",
            "confirm": "确认参加",
            "other": "其他反馈",
        }
        text = self.render(
            "feishu_candidate_reply.md",
            supervisor_title=supervisor_title,
            position_title=position.title,
            candidate_name=candidate.name or "候选人",
            intent_label=intent_labels.get(intent, intent),
            proposed_time=format_interview_time(proposed_time, self.settings.timezone) if proposed_time else "",
            current_interview_time=format_interview_time(candidate.interview_time, self.settings.timezone),
            candidate_message=candidate_message.strip()[:500],
            action_hint=action_hint,
            company_name=self.company.name,
        )
        return await self.notify_supervisor(
            supervisor_open_id,
            text,
            position_id=position.id,
            candidate_id=candidate.id,
            kind=f"candidate_{intent}",
        )

    # ------------------------------------------------------------------ 告警
    async def alert_hr(
        self,
        text: str,
        *,
        kind: str = "alert",
        candidate_id: int | None = None,
        position_id: int | None = None,
    ) -> NoticeResult:
        """把需要人处理的问题甩到 HR 飞书上（G-08：发送失败/退信/重试耗尽）。

        没配 HR 飞书号时只写日志：宁可少一条告警，也不能因为告警发不出去
        把主流程带崩。
        """
        hr_open_id = self.settings.hr_im_user_id
        if not hr_open_id or not self.settings.im_enabled:
            # 纯邮件 / 没配 HR IM 账号：告警必须走 HR 邮箱，不能只写日志。
            to = (self.settings.hr_mailbox or "").strip()
            if to and "@" in to:
                return await self.notify_supervisor_by_email(
                    to,
                    text,
                    subject="【AI-HR 告警】需要人工处理",
                    kind=kind,
                    position_id=position_id,
                )
            logger.warning(
                "alert.hr_unconfigured",
                extra=log_extra(kind=kind, text=text[:300]),
            )
            return NoticeResult(ok=False, detail="未配置 HR 邮箱/IM 账号，告警仅写日志")
        return await self.notify_supervisor(
            hr_open_id,
            text,
            chat_id=self.settings.hr_chat_id,
            kind=kind,
            candidate_id=candidate_id,
            position_id=position_id,
        )

    # ------------------------------------------------------------------ 留痕
    def _signature(self) -> str:
        """邮件署名。

        只保留公司名与「机器人自动发送」提示：联系人信息模板正文里已经有一行，
        署名再重复一次会让候选人看到两份同样的联系方式（实测截图中出现过）。
        """
        lines = [f"{self.company.name}｜HR 招聘组"]
        lines.append("本邮件由 ai-hr 招聘机器人自动发送，可直接回复本邮件。")
        return "\n".join(lines)

    async def _record_feishu_out(
        self,
        *,
        recipient: str,
        body: str,
        message_id: str,
        ok: bool,
        error: str = "",
        position_id: int | None = None,
        candidate_id: int | None = None,
        thread_key: str = "",
        parsed: dict | None = None,
    ) -> None:
        await self.messages.add(
            Message(
                channel=self.settings.chat_channel,
                direction=Direction.OUTBOUND,
                sender="ai-hr-robot",
                recipient=recipient,
                body=body,
                external_id=message_id,
                thread_key=thread_key,
                candidate_id=candidate_id,
                position_id=position_id,
                parsed=parsed or {},
                status=(
                    "sent"
                    if ok and (self.settings.feishu_live or self.settings.dingtalk_live)
                    else "mocked"
                )
                if ok
                else "failed",
                error=error,
                sent_at=now_utc_naive(),
            )
        )

    async def _record_email_out(
        self,
        *,
        recipient: str,
        subject: str,
        body: str,
        message_id: str,
        ok: bool,
        error: str = "",
        candidate_id: int | None = None,
        position_id: int | None = None,
        thread_key: str = "",
        status: str | None = None,
    ) -> None:
        await self.messages.add(
            Message(
                channel=Channel.EMAIL,
                direction=Direction.OUTBOUND,
                sender=self.settings.hr_mailbox,
                recipient=recipient,
                subject=subject,
                body=body,
                external_id=message_id,
                thread_key=thread_key,
                candidate_id=candidate_id,
                position_id=position_id,
                status=status
                or (("sent" if ok and self.settings.mail_live else "mocked") if ok else "failed"),
                error=error,
                sent_at=now_utc_naive(),
            )
        )


# --------------------------------------------------------------------- 工具


def _fmt_years(value: float | None) -> str:
    if value is None:
        return "0"
    return str(int(value)) if float(value).is_integer() else f"{value:g}"


def _deep_fields(candidate: Candidate) -> dict[str, str]:
    """把大模型深度解析压成摘要模板用的三行文本（没有就留空，模板自动跳过）。"""
    deep = (candidate.score_detail or {}).get("deep_analysis") or {}
    if not isinstance(deep, dict) or not deep:
        return {"deep_line": "", "risks": "", "interview_focus": ""}

    labels = deep.get("dimension_labels") or {}
    dims = deep.get("dimensions") or {}
    parts = []
    for key, score in dims.items():
        label = labels.get(key) or key
        parts.append(f"{label} {score:g}")
    line = "｜".join(parts)
    if deep.get("strengths"):
        line += f"；亮点：{'、'.join(deep['strengths'][:2])}"
    return {
        "deep_line": line,
        "risks": "、".join(deep.get("risks") or []),
        "interview_focus": "、".join(deep.get("interview_focus") or []),
    }


def _review_dimension(candidate: Candidate) -> str:
    """「待复核」那一行里，先说清是哪一条硬性条件把他拦下的。"""
    detail = candidate.score_detail or {}
    failed = detail.get("hard_failed") or candidate.hard_failed or []
    if isinstance(failed, str):
        failed = [failed]
    if failed:
        return str(failed[0])[:40]
    return "硬性条件存疑"


def _review_reason(candidate: Candidate) -> str:
    """为什么他值得人看一眼：规则判不合格，但语义分给了多少。"""
    detail = candidate.score_detail or {}
    semantic = detail.get("semantic_score")
    threshold = detail.get("threshold")
    parts: list[str] = []
    if semantic is not None:
        parts.append(f"AI 语义分 {float(semantic):.0f}")
        if threshold:
            parts.append(f"（阈值 {float(threshold):.0f}，判断相反）")
    note = detail.get("semantic_note") or ""
    if note:
        parts.append(f"；{note[:60]}")
    if not parts:
        return "规则判不合格，建议人工确认"
    return "".join(parts)


def _reject_reason(candidate: Candidate) -> str:
    """未通过的那一行给一句可核对的原因。

    只写「未通过」等于什么都没说：HR 无法判断是系统判错还是真的不合适，
    而这类误杀从来不会有人投诉。
    """
    detail = candidate.score_detail or {}
    reason = str(detail.get("reason") or "").strip()
    if reason:
        return reason[:80]
    threshold = detail.get("threshold")
    score = candidate.score or 0
    if threshold:
        return f"规则分 {score:.1f}，低于阈值 {float(threshold):.0f}"
    return f"规则分 {score:.1f}，低于岗位阈值"


def markdown_to_html(text: str) -> str:
    """极简 Markdown → HTML（仅支持标题/加粗/列表/引用/段落），用于邮件正文。"""
    lines = text.split("\n")
    html_lines: list[str] = []
    in_list = False

    for raw in lines:
        line = raw.rstrip()
        stripped = line.strip()
        if not stripped:
            if in_list:
                html_lines.append("</ul>")
                in_list = False
            html_lines.append("<br/>")
            continue
        if in_list and not stripped.startswith(("- ", "* ", "> ")) and not re.match(r"^\d+\.\s", stripped):
            html_lines.append("</ul>")
            in_list = False

        if stripped.startswith("#"):
            level = len(stripped) - len(stripped.lstrip("#"))
            content = html.escape(stripped[level:].strip())
            html_lines.append(f"<h{min(level, 6)}>{_inline(content)}</h{min(level, 6)}>")
        elif stripped.startswith(("- ", "* ")) or re.match(r"^\d+\.\s", stripped):
            if not in_list:
                html_lines.append("<ul>")
                in_list = True
            content = stripped[2:] if stripped[:2] in {"- ", "* "} else re.sub(r"^\d+\.\s", "", stripped)
            html_lines.append(f"<li>{_inline(html.escape(content))}</li>")
        elif stripped.startswith("> "):
            html_lines.append(f"<blockquote>{_inline(html.escape(stripped[2:]))}</blockquote>")
        else:
            html_lines.append(f"<p>{_inline(html.escape(stripped))}</p>")

    if in_list:
        html_lines.append("</ul>")
    return "<html><body>" + "\n".join(html_lines) + "</body></html>"


def _inline(text: str) -> str:
    text = re.sub(r"\*\*(.+?)\*\*", r"<strong>\1</strong>", text)
    return re.sub(r"(?<!\*)\*(?!\*)(.+?)(?<!\*)\*(?!\*)", r"<em>\1</em>", text)


__all__ = ["NotificationService", "NoticeResult", "markdown_to_html"]
