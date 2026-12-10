"""职位 + 主管的数据访问：从 YAML 配置同步运行期快照。"""

from __future__ import annotations

from typing import TYPE_CHECKING

from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from core.logging import get_logger, log_extra
from model.position import Position
from model.supervisor import Supervisor
from repository.base import BaseRepository
from schema.config import CompanyConfig

if TYPE_CHECKING:  # pragma: no cover
    from model.supervisor_binding import SupervisorBinding

logger = get_logger(__name__)


class PositionRepository(BaseRepository[Position]):
    model = Position

    async def get_by_code(self, code: str) -> Position | None:
        result = await self.session.execute(select(Position).where(Position.code == code))
        return result.scalar_one_or_none()

    async def list_active(self) -> list[Position]:
        result = await self.session.execute(
            select(Position).where(Position.active.is_(True)).order_by(Position.id)
        )
        return list(result.scalars().all())

    async def list_by_open_ids(self, open_ids: list[str]) -> list[Position]:
        if not open_ids:
            return []
        result = await self.session.execute(
            select(Position).where(Position.supervisor_open_id.in_(open_ids), Position.active.is_(True))
        )
        return list(result.scalars().all())

    async def sync_from_config(
        self, config: CompanyConfig, *, channel: str = "feishu"
    ) -> dict[str, int]:
        """把 YAML 的职位与主管写进数据库（upsert），返回变更统计。

        每轮任务开始时调用一次 —— 这就是「HR 改了配置，下一轮生效」的实现点。

        2026-11-14 起主管按 ``code``（部门稳定标识）去重，不再用 ``feishu_open_id``：
        后者现在允许为空（主管可以晚点自己绑定），而空值之间互不相等，
        拿它当 upsert 键会把所有未绑定主管合并成同一条，还不报错。

        ``channel`` 决定职位快照里的 ``supervisor_open_id`` 存哪个平台 ID：
        飞书取 open_id，钉钉取预置 userId；运行期仍优先使用自助绑定值。
        """
        created = updated = supervisors_created = supervisors_updated = 0
        deactivated = 0
        seen_codes: set[str] = set()

        # 多个部门填了同一个 open_id（复制粘贴、或测试期图省事全填群主）时，
        # 后面的人会撞唯一索引直接报错、整轮同步失败。这里先算清楚：
        # 第一个部门保留，后面重复的按「未配置」处理并吵出来，配置写错不该让服务起不来。
        owners: dict[str, list[str]] = {}
        for department in config.departments:
            open_id = (department.supervisor.feishu_open_id or "").strip()
            if open_id:
                owners.setdefault(open_id, []).append(f"{department.name}/{department.supervisor.name}")
        conflicts = {k: v for k, v in owners.items() if len(set(v)) > 1}
        for open_id, names in conflicts.items():
            logger.warning(
                "config.supervisor_open_id_shared",
                extra=log_extra(open_id=f"…{open_id[-6:]}", owners=names),
            )

        claimed: set[str] = set()
        for department in config.departments:
            supervisor_cfg = department.supervisor
            code = (supervisor_cfg.code or department.name).strip()
            open_id = (supervisor_cfg.feishu_open_id or "").strip() or None
            if open_id and open_id in claimed:
                # 同一个 open_id 已经给前一个部门了：这里存 NULL（=等他自己绑定），
                # 否则唯一索引会拒绝插入，整轮同步失败——一个配置笔误不该让机器人停摆。
                logger.warning(
                    "config.supervisor_open_id_dropped",
                    extra=log_extra(
                        department=department.name, open_id=f"…{open_id[-6:]}"
                    ),
                )
                open_id = None
            if open_id:
                claimed.add(open_id)
                # 该号目前挂在**别的**部门主管名下时（早期「所有部门填同一个号」的遗留，
                # 或 HR 把号从一个人挪给了另一个人）：先清掉旧持有者再落新行。
                # 不清的话插入/更新撞 ix_supervisors_feishu_open_id 唯一索引，
                # 整轮同步失败——配置改个归属不该让机器人停摆。
                # 只动 feishu_open_id（配置的归属）；bound_open_id 是主管自己绑的，不碰。
                stale_holders = await self.session.execute(
                    select(Supervisor).where(
                        Supervisor.feishu_open_id == open_id,
                        Supervisor.code != code,
                    )
                )
                for stale in stale_holders.scalars().all():
                    stale.feishu_open_id = None
                    logger.warning(
                        "config.supervisor_open_id_reassigned",
                        extra=log_extra(
                            open_id=f"…{open_id[-6:]}",
                            moved_from=stale.code,
                            moved_to=code,
                        ),
                    )

            existing_supervisor = await self.session.execute(
                select(Supervisor).where(Supervisor.code == code)
            )
            supervisor = existing_supervisor.scalar_one_or_none()
            if supervisor is None:
                supervisor = Supervisor(
                    name=supervisor_cfg.name,
                    title=supervisor_cfg.title,
                    department=department.name,
                    code=code,
                    feishu_open_id=open_id,
                    dingtalk_user_id=(supervisor_cfg.dingtalk_user_id or "").strip() or None,
                    feishu_chat_id=(supervisor_cfg.feishu_chat_id or "").strip(),
                    dingtalk_chat_id=(supervisor_cfg.dingtalk_chat_id or "").strip(),
                    email=supervisor_cfg.email,
                )
                await self.add(supervisor)
                supervisors_created += 1
            else:
                supervisor.name = supervisor_cfg.name
                supervisor.title = supervisor_cfg.title
                supervisor.department = department.name
                supervisor.email = supervisor_cfg.email
                # 预置 ID / 群可以清空（IT 在页面上删掉），与运行期绑定字段分开处理。
                supervisor.dingtalk_user_id = (supervisor_cfg.dingtalk_user_id or "").strip() or None
                supervisor.feishu_chat_id = (supervisor_cfg.feishu_chat_id or "").strip()
                supervisor.dingtalk_chat_id = (supervisor_cfg.dingtalk_chat_id or "").strip()
                # 只在配置里真的写了 open_id 时才覆盖：HR 把 YAML 里的值清空，
                # 不该顺手把主管已经自己绑定的号也抹掉（bound_open_id 从不被覆盖）。
                if open_id:
                    supervisor.feishu_open_id = open_id
                supervisors_updated += 1
            await self.session.flush()

            effective_open_id = supervisor.effective_user_id(channel)

            for position_cfg in department.positions:
                seen_codes.add(position_cfg.code)
                position = await self.get_by_code(position_cfg.code)
                payload = {
                    "title": position_cfg.title,
                    "department": department.name,
                    "headcount": position_cfg.headcount,
                    "description": position_cfg.description,
                    "keywords": position_cfg.keywords,
                    "threshold": position_cfg.screening.threshold,
                    "rule_version": position_cfg.screening.rule_version,
                    "screening": position_cfg.screening.model_dump(mode="json"),
                    "supervisor_name": supervisor_cfg.name,
                    "supervisor_title": supervisor_cfg.title,
                    # 存「当前真正能发到的号」：绑定过就是绑定值，没绑定就是配置值（可能为空）
                    "supervisor_open_id": effective_open_id,
                    "supervisor_dingtalk_id": (supervisor_cfg.dingtalk_user_id or "").strip(),
                    "supervisor_email": supervisor_cfg.email,
                    "active": True,
                }
                if position is None:
                    position = Position(code=position_cfg.code, **payload)
                    await self.add(position)
                    created += 1
                else:
                    for key, value in payload.items():
                        setattr(position, key, value)
                    updated += 1

        # 配置中已删除的职位：置为 inactive，不物理删除（保留历史简历关联）
        result = await self.session.execute(select(Position).where(Position.active.is_(True)))
        for position in result.scalars().all():
            if position.code not in seen_codes:
                position.active = False
                deactivated += 1

        await self.session.flush()
        return {
            "positions_created": created,
            "positions_updated": updated,
            "positions_deactivated": deactivated,
            # 0 = 每个主管的 open_id 唯一；>0 说明配置里有人共用账号，称呼/归属会错
            "supervisor_conflicts": len(conflicts),
            "supervisors_created": supervisors_created,
            "supervisors_updated": supervisors_updated,
        }


class SupervisorRepository(BaseRepository[Supervisor]):
    model = Supervisor

    async def get_by_open_id(self, open_id: str) -> Supervisor | None:
        """按发消息的人找主管：自助绑定的号优先，配置里预置的号兜底。"""
        value = (open_id or "").strip()
        if not value:
            return None
        result = await self.session.execute(
            select(Supervisor).where(Supervisor.bound_open_id == value)
        )
        found = result.scalars().first()
        if found is not None:
            return found
        result = await self.session.execute(
            select(Supervisor).where(Supervisor.feishu_open_id == value)
        )
        return result.scalars().first()

    async def get_binding(
        self, supervisor_id: int, channel: str
    ) -> "SupervisorBinding | None":
        from model.supervisor_binding import SupervisorBinding

        result = await self.session.execute(
            select(SupervisorBinding).where(
                SupervisorBinding.supervisor_id == supervisor_id,
                SupervisorBinding.channel == channel,
            )
        )
        return result.scalars().first()

    async def get_by_external_id(self, channel: str, external_user_id: str) -> Supervisor | None:
        """按「渠道 + 外部账号」反查主管（不依赖 legacy 投影字段）。"""
        from model.supervisor_binding import SupervisorBinding

        value = (external_user_id or "").strip()
        if not value:
            return None
        result = await self.session.execute(
            select(Supervisor)
            .join(SupervisorBinding, SupervisorBinding.supervisor_id == Supervisor.id)
            .where(
                SupervisorBinding.channel == channel,
                SupervisorBinding.external_user_id == value,
            )
            .limit(1)
        )
        return result.scalars().first()

    async def upsert_binding(
        self,
        supervisor: Supervisor,
        *,
        channel: str,
        external_user_id: str,
        chat_id: str = "",
    ) -> None:
        """写入渠道级绑定，并同步 legacy 投影字段。

        只有当前在线渠道会收到事件，所以这里可以直接把投影改成本次绑定的值；
        切回另一个渠道时由 :meth:`activate_channel` 重新投影。
        """
        from model.supervisor_binding import SupervisorBinding

        value = (external_user_id or "").strip()
        if not value:
            return
        binding = await self.get_binding(supervisor.id, channel)
        if binding is None:
            binding = SupervisorBinding(
                supervisor_id=supervisor.id,
                channel=channel,
                external_user_id=value,
                chat_id=(chat_id or "").strip(),
            )
            self.session.add(binding)
        else:
            binding.external_user_id = value
            if chat_id:
                binding.chat_id = chat_id.strip()

        supervisor.bound_open_id = value
        if chat_id:
            supervisor.chat_id = chat_id.strip()
        await self.session.flush()

    async def delete_binding(self, supervisor: Supervisor, *, channel: str) -> None:
        from model.supervisor_binding import SupervisorBinding

        binding = await self.get_binding(supervisor.id, channel)
        if binding is not None:
            await self.session.delete(binding)
        supervisor.bound_open_id = None
        supervisor.chat_id = ""
        await self.session.flush()

    async def activate_channel(self, channel: str) -> int:
        """把指定渠道的绑定投影到 legacy 字段，供既有查询继续工作。

        返回恢复的绑定条数。切渠道重启时调用一次即可。

        表里一条绑定都没有时直接返回，不清理 legacy 字段：这通常意味着当前库
        还是旧数据或测试夹具直接写了 ``bound_open_id``，贸然清空会把已有绑定弄丢。
        """
        from model.supervisor_binding import SupervisorBinding

        total = int(
            (await self.session.execute(select(func.count(SupervisorBinding.id))))
            .scalar_one()
            or 0
        )
        if total == 0:
            return 0
        supervisors = (await self.session.execute(select(Supervisor))).scalars().all()
        for supervisor in supervisors:
            supervisor.bound_open_id = None
            supervisor.chat_id = ""
        rows = (
            await self.session.execute(
                select(SupervisorBinding).where(SupervisorBinding.channel == channel)
            )
        ).scalars().all()
        restored = 0
        for binding in rows:
            supervisor = await self.session.get(Supervisor, binding.supervisor_id)
            if supervisor is None:
                continue
            supervisor.bound_open_id = binding.external_user_id
            supervisor.chat_id = binding.chat_id or ""
            restored += 1
        await self.session.flush()
        return restored

    async def get_active_channel(self) -> str:
        """读当前生效渠道；表为空返回空串。"""
        from model.runtime_state import RuntimeState

        state = await self.session.get(RuntimeState, 1)
        return (state.active_im_channel or "").strip() if state is not None else ""

    async def set_active_channel(self, channel: str) -> None:
        """写入当前生效渠道（单行表）。"""
        from model.runtime_state import RuntimeState

        state = await self.session.get(RuntimeState, 1)
        if state is None:
            state = RuntimeState(id=1, active_im_channel=channel)
            self.session.add(state)
        else:
            state.active_im_channel = channel
        await self.session.flush()

    async def get_by_code(self, code: str) -> Supervisor | None:
        value = (code or "").strip()
        if not value:
            return None
        result = await self.session.execute(select(Supervisor).where(Supervisor.code == value))
        return result.scalars().first()

    async def get_by_email(self, email: str) -> Supervisor | None:
        if not email:
            return None
        result = await self.session.execute(
            select(Supervisor).where(Supervisor.email.ilike(email.strip().lower()))
        )
        return result.scalar_one_or_none()

    async def list_all(self) -> list[Supervisor]:
        result = await self.session.execute(select(Supervisor).order_by(Supervisor.id))
        return list(result.scalars().all())


def build_repositories(session: AsyncSession) -> tuple[PositionRepository, SupervisorRepository]:
    return PositionRepository(session), SupervisorRepository(session)
