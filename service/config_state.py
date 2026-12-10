"""配置生效凭证：本进程到底加载了哪一版配置。

解决的问题：配置台保存成功只证明「磁盘写对了」。进程内存里的 ``Settings`` /
``CompanyConfig`` 要重建才换，而重建是否成功、有没有悄悄跳过某个坏文件，过去
全靠人猜。三类失败里最难查的一种是「重启了，但加载结果和磁盘不一致」——
``_merge_draft_departments`` 遇到解析失败的 yaml 只写一条 warning 就 continue，
页面上看起来"保存成功"，实际一个新部门都没进来。

做法：
- 启动时（``lifespan``）把「实际加载的配置摘要」写进 ``runtime_state``；
- 页面实时算「磁盘上的摘要」与之比对，得出四个状态之一：
  ``ok`` 已生效 / ``pending`` 待重启 / ``mismatch`` 加载结果与磁盘不一致 / ``unknown`` 无凭证。

摘要覆盖所有会改变行为的文件：``.env``、``positions.yaml``、``departments.d/*.yaml``、
``positions.d/*.yaml``。只算路径 + 内容，不看 mtime——Windows 文件时间精度 1–2 秒，
同一秒内两次保存判不出变化。
"""

from __future__ import annotations

import hashlib
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from sqlalchemy import select

from core.logging import get_logger
from model.runtime_state import RuntimeState
from service import config_admin

logger = get_logger(__name__)


def config_paths(settings: Any) -> list[Path]:
    """参与摘要的文件（按路径排序，保证同一份配置算出同一个值）。"""
    config_path = Path(getattr(settings, "config_path", ""))
    paths: list[Path] = [
        Path(config_admin.ENV_PATH),
        config_path,
    ]
    for name in ("departments.d", "positions.d"):
        folder = config_path.parent / name
        if folder.is_dir():
            paths.extend(sorted(folder.glob("*.yaml")))
    return [p for p in paths if p.exists()]


def compute_rev(settings: Any) -> str:
    """磁盘上配置的摘要（16 位十六进制，够用且好念）。"""
    digest = hashlib.sha256()
    for path in config_paths(settings):
        try:
            digest.update(path.name.encode("utf-8"))
            digest.update(b"\0")
            digest.update(path.read_bytes())
            digest.update(b"\0")
        except OSError:  # 读不到就跳过：缺一个文件本身也会让 rev 变
            continue
    return digest.hexdigest()[:16]


def newest_mtime(settings: Any) -> datetime | None:
    """参与摘要的文件里最新的修改时间（naive UTC，与库里的列一致）。"""
    stamps: list[float] = []
    for path in config_paths(settings):
        try:
            stamps.append(path.stat().st_mtime)
        except OSError:
            continue
    if not stamps:
        return None
    return datetime.fromtimestamp(max(stamps), timezone.utc).replace(tzinfo=None)


def env_rev() -> str:
    """只算 ``.env`` 的摘要。

    为什么要跟 ``compute_rev`` 分开：撤销、冲突检测、预演令牌都只关心
    ``.env`` 有没有被人动过。用全量摘要会把「改了一个部门草稿」「换了个岗位 yaml」
    也判成「配置被你改过、不能撤销」——而撤销根本不会碰那些文件，属于误拒。
    全量摘要只服务一件事：证明本进程到底加载了哪一版配置。

    文件读不出来（不存在、被占用）返回空串，由调用方决定是拒绝还是跳过。
    """
    try:
        return hashlib.sha256(Path(config_admin.ENV_PATH).read_bytes()).hexdigest()[:16]
    except OSError:
        return ""


async def record_loaded(container: Any) -> str:
    """把「本进程实际加载的配置摘要」写进 runtime_state（启动时调用一次）。"""
    settings = container.settings
    rev = compute_rev(settings)
    now = datetime.now(timezone.utc).replace(tzinfo=None)
    try:
        async with container.session_factory() as session:
            row = await session.get(RuntimeState, 1)
            if row is None:
                row = RuntimeState(id=1, active_im_channel="")
                session.add(row)
            row.config_loaded_rev = rev
            row.config_loaded_at = now
            await session.commit()
    except Exception as exc:  # noqa: BLE001 - 记不下来不该拖垮启动
        logger.warning("config.loaded_rev_failed", extra={"error": str(exc)})
        return ""
    logger.info("config.loaded_rev", extra={"rev": rev})
    return rev


async def read_state(container: Any) -> tuple[str, datetime | None]:
    try:
        async with container.session_factory() as session:
            row = await session.execute(select(RuntimeState).where(RuntimeState.id == 1))
            state = row.scalar_one_or_none()
            if state is None:
                return "", None
            return state.config_loaded_rev or "", state.config_loaded_at
    except Exception as exc:  # noqa: BLE001 - 页面不能因为查库失败而打不开
        logger.warning("config.read_state_failed", extra={"error": str(exc)})
        return "", None


async def effect_status(container: Any) -> dict[str, Any]:
    """四态判定，供状态带显示。"""
    settings = container.settings
    disk_rev = compute_rev(settings)
    loaded_rev, loaded_at = await read_state(container)
    mtime = newest_mtime(settings)

    status: dict[str, Any] = {
        "state": "unknown",
        "label": "生效状态未知",
        "detail": "本进程还没有记录过配置摘要（重启一次即可看到）",
        "disk_rev": disk_rev,
        "loaded_rev": loaded_rev,
        "loaded_at": loaded_at.isoformat(timespec="seconds") if loaded_at else "",
        "config_files": len(config_paths(settings)),
    }

    if not loaded_rev:
        return status

    if disk_rev == loaded_rev:
        status.update(
            state="ok",
            label="已生效",
            detail=f"本进程加载的就是磁盘上这版（{status['loaded_at']}）",
        )
        return status

    # 磁盘改过，但进程还没重启 → 待重启
    if mtime is not None and (loaded_at is None or mtime > loaded_at):
        status.update(
            state="pending",
            label="已保存，重启后生效",
            detail="磁盘上的配置比本进程加载的新。重启服务后生效。",
        )
        return status

    # 重启过了（进程加载时间晚于文件修改时间）却仍不一致 → 加载过程出了问题
    status.update(
        state="mismatch",
        label="加载结果与磁盘不一致",
        detail=(
            "本进程是在文件最后一次修改之后启动的，但加载结果不同。"
            "通常是某个 yaml 解析失败被跳过，或同名草稿覆盖了你的修改。"
            "查日志关键字：config.draft_department_invalid / config.draft_position_invalid"
        ),
    )
    return status


__all__ = [
    "compute_rev",
    "config_paths",
    "effect_status",
    "env_rev",
    "newest_mtime",
    "read_state",
    "record_loaded",
]
