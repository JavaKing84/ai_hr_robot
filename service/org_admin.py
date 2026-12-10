"""部门页上那几样「不是配置」的东西：生效群、岗位数、授权状态、在投人数。

为什么单独一个模块：这几项都不能写进 ``departments.d/``——``DepartmentConfig``
里压根没有这些字段（``schema/config.py``），草稿里塞 ``_meta.chat_id`` 会被
pydantic 直接忽略。写不进去的东西就不能在页面上做成输入框，否则又是一次
「保存成功但不生效」。所以它们只能是**只读展示**，来源是数据库：

| 列 | 来源 | 备注 |
|---|---|---|
| 当前生效群 | ``supervisors.chat_id`` | 主管绑定时写入；空则退回配置里的兜底群 |
| 岗位数 | ``company_config`` | ``positions.yaml`` ∪ ``positions.d/`` |
| 主管授权 | ``supervisor_bindings`` + 事件 | 有绑定记录 = 已同意；否则查未消解的 ``supervisor.bind_requested`` = 待审批 |
| 在投 | ``candidates`` | 换主管时要提示「这 N 份现在归新主管」 |

换群的正确路径是「解绑 → 主管在新群里重新说一句『绑定<部门>』」——页面上不给
编辑框，是因为这个值由 IM 事件写，不由人填。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Iterable, Sequence

from sqlalchemy import func, select

from core.logging import get_logger
from model.candidate import Candidate, CandidateStatus
from model.event import Actor, Event
from model.supervisor import Supervisor
from model.supervisor_binding import SupervisorBinding

logger = get_logger(__name__)

#: 「还在流程里」的状态：换主管会真的改到这些人的对接人。
#: 淘汰/放弃/做完的不算——那些换了主管也不会有人去跟进。
IN_FLIGHT = (
    CandidateStatus.SCREENED_PASSED,
    CandidateStatus.NEEDS_REVIEW,
    CandidateStatus.DISPATCHED,
    CandidateStatus.SUPERVISOR_FEEDBACK,
    CandidateStatus.INTERVIEW_NOTIFIED,
    CandidateStatus.INTERVIEW_PENDING_CONFIRM,
    CandidateStatus.RESCHEDULE_PENDING,
)

#: 授权三态
STATE_APPROVED = "approved"
STATE_PENDING = "pending"
STATE_UNBOUND = "unbound"

STATE_LABELS = {
    STATE_APPROVED: "已同意",
    STATE_PENDING: "待 HR 审批",
    STATE_UNBOUND: "未绑定",
}


@dataclass
class DeptStatus:
    """一个部门的「只读三列 + 在投人数」。"""

    department: str
    chat_id: str = ""
    chat_source: str = ""
    state: str = STATE_UNBOUND
    state_label: str = STATE_LABELS[STATE_UNBOUND]
    channel: str = ""
    bound_at: str = ""
    external_id: str = ""
    positions: int = 0
    in_flight: int = 0
    supervisor_id: int | None = None
    extra: dict[str, Any] = field(default_factory=dict)


def _fmt_time(value: Any) -> str:
    """数据库里存 naive UTC，页面上给人看本地时间。"""
    if value is None:
        return ""
    try:
        from datetime import timezone

        return value.replace(tzinfo=timezone.utc).astimezone().strftime("%Y-%m-%d %H:%M")
    except Exception:  # noqa: BLE001 - 时间显示不出来不该影响整页
        return str(value)


def _pending_codes(events: Sequence[Event]) -> set[str]:
    """从事件里算出「申请了但还没被消解」的部门 code。

    ``supervisor.bind_requested`` 之后会有 ``supervisor.bound`` 或
    ``supervisor.bind_rejected``，后两者用 ``detail.request_event_id`` 指回申请。
    这里跟 ``service/feedback._pending_bind_requests`` 同一口径，只是不关心谁提的。
    """
    requested: dict[int, str] = {}
    decided: set[int] = set()
    for event in events:
        detail = event.detail or {}
        if event.action == "supervisor.bind_requested":
            code = str(detail.get("code") or detail.get("department") or "")
            if code:
                requested[int(event.id)] = code
        elif event.action in ("supervisor.bound", "supervisor.bind_rejected"):
            try:
                decided.add(int(detail.get("request_event_id") or 0))
            except (TypeError, ValueError):
                continue
    return {code for event_id, code in requested.items() if event_id not in decided}


async def _fetch_events(session: Any) -> list[Event]:
    rows = await session.execute(
        select(Event)
        .where(Event.action.in_(("supervisor.bind_requested", "supervisor.bound", "supervisor.bind_rejected")))
        .order_by(Event.id.asc())
    )
    return list(rows.scalars().all())


async def _fetch_candidates_by_department(session: Any) -> dict[str, int]:
    rows = await session.execute(
        select(Candidate.department, func.count(Candidate.id))
        .where(Candidate.status.in_(IN_FLIGHT))
        .group_by(Candidate.department)
    )
    return {str(name or ""): int(count) for name, count in rows.all()}


async def department_status(
    session: Any,
    departments: Iterable[Any],
    *,
    fallback_chat_id: str = "",
    channel: str = "",
) -> dict[str, DeptStatus]:
    """一次查库，拼出每个部门的只读状态。查库失败时返回空字典（页面照样能开）。"""
    out: dict[str, DeptStatus] = {}
    for department in departments:
        out[department.name] = DeptStatus(
            department=department.name,
            positions=len(getattr(department, "positions", []) or []),
        )

    try:
        supervisors = list(
            (
                await session.execute(
                    select(
                        Supervisor.id,
                        Supervisor.department,
                        Supervisor.code,
                        Supervisor.chat_id,
                        Supervisor.bound_open_id,
                        Supervisor.feishu_open_id,
                    )
                )
            ).all()
        )
        bindings = list(
            (
                await session.execute(
                    select(
                        SupervisorBinding.supervisor_id,
                        SupervisorBinding.channel,
                        SupervisorBinding.external_user_id,
                        SupervisorBinding.chat_id,
                        SupervisorBinding.created_at,
                    )
                )
            ).all()
        )
        counts = await _fetch_candidates_by_department(session)
        pending_codes = _pending_codes(await _fetch_events(session))
    except Exception as exc:  # noqa: BLE001 - 只读展示，查不到就不显示状态
        logger.warning("admin.dept_status_failed", extra={"error": str(exc)})
        return out

    by_id: dict[int, Any] = {int(row[0]): row for row in supervisors}
    codes: dict[str, str] = {}
    for row in supervisors:
        code = str(row[2] or "") or str(row[1] or "")
        codes[str(row[1] or "")] = code

    binding_of: dict[int, Any] = {}
    for row in bindings:
        supervisor_id = int(row[0])
        # 一个主管在每个渠道只有一条；优先显示当前渠道那条，否则任意一条
        if supervisor_id not in binding_of or (channel and str(row[1]) == channel):
            binding_of[supervisor_id] = row

    for name, status in out.items():
        code = codes.get(name, name)
        status.in_flight = counts.get(name, 0)

        supervisor_id = next(
            (int(row[0]) for row in supervisors if str(row[1] or "") == name), None
        )
        status.supervisor_id = supervisor_id
        row = by_id.get(supervisor_id) if supervisor_id is not None else None
        chat_id = str(row[3] or "").strip() if row is not None else ""
        external_id = ""
        if row is not None:
            external_id = str(row[4] or row[5] or "").strip()

        binding = binding_of.get(supervisor_id) if supervisor_id is not None else None
        if binding is not None:
            status.state = STATE_APPROVED
            status.channel = str(binding[1] or "")
            external_id = str(binding[2] or external_id)
            chat_id = str(binding[3] or chat_id)
            status.bound_at = _fmt_time(binding[4])
        elif code in pending_codes:
            status.state = STATE_PENDING
        else:
            status.state = STATE_UNBOUND
        status.state_label = STATE_LABELS[status.state]
        status.external_id = external_id

        if chat_id:
            status.chat_id = chat_id
            status.chat_source = "主管绑定"
        elif fallback_chat_id:
            status.chat_id = fallback_chat_id
            status.chat_source = "兜底群（还没人绑定部门群）"
        else:
            status.chat_source = "无"
    return out


async def unbind(session: Any, department: str, *, channel: str = "") -> tuple[bool, str]:
    """解绑一个部门的主管。返回 ``(是否真的解绑了, 人话说明)``。

    只删该渠道的绑定行 + 清掉投影字段，然后记一条 ``supervisor.unbound`` 事件——
    解绑本身要留痕：以后出现「简历怎么又发到他那儿了」，能查到是谁什么时候解的。
    """
    from repository.position import SupervisorRepository

    row = (
        await session.execute(
            select(Supervisor).where(Supervisor.department == department).limit(1)
        )
    ).scalars().first()
    if row is None:
        return False, f"数据库里没有「{department}」的主管记录，可能还没同步过配置"

    repo = SupervisorRepository(session)
    targets = [channel] if channel else ["feishu", "dingtalk"]
    removed = False
    for item in targets:
        binding = await repo.get_binding(row.id, item)
        if binding is not None:
            await repo.delete_binding(row, channel=item)
            removed = True
    if not removed:
        # 没有绑定行，但投影字段可能还留着（老数据的写法），一并清掉
        row.bound_open_id = None
        row.chat_id = ""
        await session.flush()

    session.add(
        Event(
            action="supervisor.unbound",
            actor=Actor.HR,
            object_type="supervisor",
            object_id=row.id,
            detail={"department": department, "code": row.code, "channel": channel or "all"},
            note="在配置台解绑主管",
        )
    )
    await session.commit()
    logger.info("admin.dept_unbound", extra={"department": department, "channel": channel or "all"})
    return True, row.name or ""


__all__ = [
    "IN_FLIGHT",
    "STATE_APPROVED",
    "STATE_LABELS",
    "STATE_PENDING",
    "STATE_UNBOUND",
    "DeptStatus",
    "department_status",
    "unbind",
]
