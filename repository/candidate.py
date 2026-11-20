"""候选人数据访问：去重查找、按职位/状态查询、分页检索。"""

from __future__ import annotations

from typing import Sequence

from sqlalchemy import Select, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from model.candidate import Candidate, CandidateStatus
from repository.base import BaseRepository


class CandidateRepository(BaseRepository[Candidate]):
    model = Candidate

    @staticmethod
    def _not_deleted():
        """业务查询统一排除软删除的候选人。

        候选人说「删掉我的简历」后，他不该再出现在简历包、待派发、排期冲突
        任何一处；但行还在（事件流水与漏斗统计引用它），只能靠每个查询都带上
        这个条件。集中成一个方法，免得哪次新查询忘了带，删除就成了空话。
        """
        return Candidate.deleted_at.is_(None)

    async def find_duplicate(self, *, email: str = "", phone: str = "") -> Candidate | None:
        """按「邮箱 + 手机号」找首次记录：任一命中即视为重复投递。"""
        conditions = []
        if email:
            conditions.append(Candidate.email == email.strip().lower())
        if phone:
            conditions.append(Candidate.phone == phone.strip())
        if not conditions:
            return None
        result = await self.session.execute(
            select(Candidate)
            .where(or_(*conditions), Candidate.is_duplicate.is_(False), self._not_deleted())
            .order_by(Candidate.id)
            .limit(1)
        )
        return result.scalars().first()

    async def list_by_position(
        self, position_id: int, statuses: Sequence[str] | None = None
    ) -> list[Candidate]:
        stmt = select(Candidate).where(Candidate.position_id == position_id, self._not_deleted())
        if statuses:
            stmt = stmt.where(Candidate.status.in_(list(statuses)))
        stmt = stmt.order_by(Candidate.score.desc(), Candidate.id)
        result = await self.session.execute(stmt)
        return list(result.scalars().all())

    async def list_by_cycle(self, cycle_id: int) -> list[Candidate]:
        result = await self.session.execute(
            select(Candidate)
            .where(Candidate.cycle_id == cycle_id, self._not_deleted())
            .order_by(Candidate.id)
        )
        return list(result.scalars().all())

    async def list_pending_dispatch(self) -> list[Candidate]:
        """待派发：筛过通过、但还没成功送到主管手上的人（**不限轮次**）。

        2026-11-14 晚修。原来派发按 ``cycle_id`` 取人，于是两件事永远不成立：

        1. 某一轮三个通道全挂，代码注释写着「下一轮 dispatch 会再次尝试」——
           可下一轮的 ``cycle_id`` 是新的，这个人再也不会被取到，简历就此丢失；
        2. HR 把误杀的人捞回成 ``screened_passed``，他也进不了任何一轮的包。

        改成以状态为准：派发成功的会被推进到 ``dispatched``，所以这里天然幂等，
        不会重复打扰主管；没成功的留在 ``screened_passed`` 上，下一轮自动补上。
        """
        result = await self.session.execute(
            select(Candidate)
            .where(
                Candidate.status == CandidateStatus.SCREENED_PASSED,
                Candidate.position_id.is_not(None),
                self._not_deleted(),
            )
            .order_by(Candidate.position_id, Candidate.score.desc(), Candidate.id)
        )
        return list(result.scalars().all())

    async def list_dispatched_for_positions(self, position_ids: Sequence[int]) -> list[Candidate]:
        """某一轮已经发给主管、等待其反馈的候选人。"""
        if not position_ids:
            return []
        result = await self.session.execute(
            select(Candidate)
            .where(
                Candidate.position_id.in_(list(position_ids)),
                Candidate.status.in_([CandidateStatus.DISPATCHED, CandidateStatus.SUPERVISOR_FEEDBACK]),
                self._not_deleted(),
            )
            .order_by(Candidate.position_id, Candidate.score.desc())
        )
        return list(result.scalars().all())

    async def list_active_for_positions(
        self, position_ids: Sequence[int], statuses: Sequence[str]
    ) -> list[Candidate]:
        """按职位 + 状态取候选人（主管反馈/改期确认时用来找“在流程里”的人）。"""
        if not position_ids or not statuses:
            return []
        result = await self.session.execute(
            select(Candidate)
            .where(
                Candidate.position_id.in_(list(position_ids)),
                Candidate.status.in_(list(statuses)),
                self._not_deleted(),
            )
            .order_by(Candidate.position_id, Candidate.score.desc())
        )
        return list(result.scalars().all())

    async def list_by_names(self, names: Sequence[str], position_ids: Sequence[int]) -> list[Candidate]:
        if not names or not position_ids:
            return []
        result = await self.session.execute(
            select(Candidate).where(
                Candidate.name.in_(list(names)),
                Candidate.position_id.in_(list(position_ids)),
                self._not_deleted(),
            )
        )
        return list(result.scalars().all())

    async def list_by_names_any(self, names: Sequence[str]) -> list[Candidate]:
        """按姓名跨全部职位查人（用于识别「跨部门指令」）。"""
        if not names:
            return []
        result = await self.session.execute(
            select(Candidate).where(
                Candidate.name.in_(list(names)),
                self._not_deleted(),
            )
        )
        return list(result.scalars().all())

    async def find_by_email(self, email: str) -> Candidate | None:
        """按邮箱找候选人（退信归属用；投递邮箱通常唯一）。"""
        value = (email or "").strip().lower()
        if not value:
            return None
        result = await self.session.execute(
            select(Candidate)
            .where(Candidate.email.ilike(value), self._not_deleted())
            .order_by(Candidate.id.desc())
            .limit(1)
        )
        return result.scalars().first()

    async def list_interview_scheduled(self) -> list[Candidate]:
        result = await self.session.execute(
            select(Candidate)
            .where(Candidate.interview_time.is_not(None), self._not_deleted())
            .order_by(Candidate.interview_time)
        )
        return list(result.scalars().all())

    async def list_interview_conflicts(
        self,
        department: str,
        interview_time,
        *,
        exclude_ids: Sequence[int] = (),
    ) -> list[Candidate]:
        """同部门、同一时间点、已经排了面试的候选人（排期冲突检测用）。

        冲突争的是**主管的时间**，所以按部门而不是按岗位查。草稿
        （待确认）也算占坑：HR 一点「确认」它们就真发出去，不能当不存在。
        """
        if not department:
            return []
        stmt = select(Candidate).where(
            Candidate.department == department,
            Candidate.interview_time == interview_time,
            Candidate.status.in_(
                [
                    CandidateStatus.INTERVIEW_NOTIFIED,
                    CandidateStatus.INTERVIEW_PENDING_CONFIRM,
                    CandidateStatus.RESCHEDULE_PENDING,
                ]
            ),
            self._not_deleted(),
        )
        if exclude_ids:
            stmt = stmt.where(Candidate.id.notin_(list(exclude_ids)))
        result = await self.session.execute(stmt.order_by(Candidate.id))
        return list(result.scalars().all())

    async def list_soft_deleted_before(self, cutoff) -> list[Candidate]:
        """保留期已到、等待抹除 PII 的软删除记录。"""
        result = await self.session.execute(
            select(Candidate)
            .where(Candidate.deleted_at.is_not(None), Candidate.deleted_at < cutoff)
            .order_by(Candidate.id)
        )
        return list(result.scalars().all())

    def build_search(
        self,
        *,
        status: str | None = None,
        position_code: str | None = None,
        cycle_id: int | None = None,
        name: str | None = None,
    ) -> Select[tuple[Candidate]]:
        stmt = select(Candidate).where(self._not_deleted())
        if status:
            stmt = stmt.where(Candidate.status == status)
        if position_code:
            stmt = stmt.where(Candidate.position_code == position_code)
        if cycle_id is not None:
            stmt = stmt.where(Candidate.cycle_id == cycle_id)
        if name:
            stmt = stmt.where(Candidate.name.ilike(f"%{name}%"))
        return stmt.order_by(Candidate.id.desc())

    async def search(self, *, limit: int = 50, offset: int = 0, **filters) -> tuple[list[Candidate], int]:
        stmt = self.build_search(**filters)
        total = await self.count(stmt)
        result = await self.session.execute(stmt.limit(limit).offset(offset))
        return list(result.scalars().all()), total


def build_candidate_repository(session: AsyncSession) -> CandidateRepository:
    return CandidateRepository(session)
