"""配置保存的核心：预演 → 冲突检测 → 备份 → 原子写 → 审计。

设计上跟 ``service/config_admin`` 的分工：

- ``config_admin`` 负责**怎么安全地改一个文件**（逐行替换保注释、备份、原子写、
  草稿命名）；
- 本模块负责**一次改动是什么、要不要拦、改完能不能证明生效**（section 白名单、
  预演差异、冲突、审计、生效凭证）。

两者都不碰业务逻辑，页面与 JSON 接口都调本模块——只有一条写路径，
才不会出现「页面能存、脚本存不了」这种偏差。
"""

from __future__ import annotations

import secrets
import time
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping

from config.settings import Settings
from core.logging import get_logger
from model.config_audit import ConfigAudit
from service import config_admin, config_state, config_validate

logger = get_logger(__name__)

#: 页面标题（导航与面包屑共用）
SECTION_TITLES: dict[str, str] = {
    "models": "大模型配置",
    "system": "系统参数",
    "im": "办公软件配置",
    "email": "邮箱配置",
    "conn": "连接与凭证",
}

#: 每个 section 允许写哪些键。**白名单是硬边界**：不在表里的键，
#: 页面渲染不出来、接口提交上来也会被丢掉（表单里塞 ``DATABASE_URL`` 也写不进去）。
SECTION_KEYS: dict[str, tuple[str, ...]] = {
    "models": ("LLM_PROVIDERS", "LLM_MODE"),
    "system": tuple(item.key for item in config_validate.SYSTEM_FIELDS),
    "im": tuple(item.key for item in config_validate.IM_FIELDS),
    "email": tuple(item.key for item in config_validate.EMAIL_FIELDS),
    "conn": tuple(item.key for item in (*config_validate.IM_FIELDS, *config_validate.EMAIL_FIELDS)),
}

#: 预演令牌有效期。5 分钟够填表、点确认；超时就要重新预演一次（顺便拿到新的 base_rev）。
PENDING_TTL = 300


class SectionError(ValueError):
    """section 不认识（= 试图写白名单以外的文件）。"""


class ConflictError(RuntimeError):
    """保存期间配置被别人改过（或上一版页面还开着）。"""

    def __init__(self, *, expected: str, current: str) -> None:
        super().__init__("配置在打开页面之后被改过，请刷新后重新确认")
        self.expected = expected
        self.current = current


def known_section(name: str) -> str:
    if name not in SECTION_KEYS:
        raise SectionError(f"未知配置分区：{name}")
    return name


def allowed_keys(section: str) -> tuple[str, ...]:
    return SECTION_KEYS[known_section(section)]


def filter_updates(section: str, updates: Mapping[str, str]) -> dict[str, str]:
    """只保留白名单里的键。这是「不能改任意配置」的最后一道闸。"""
    allowed = set(allowed_keys(section))
    return {key: value for key, value in updates.items() if key in allowed}


def section_rev(settings: Settings) -> str:
    """``.env`` 的当前摘要（保存冲突检测与撤销都用这一口径）。

    刻意**不用**全量配置摘要：保存与撤销都只写 ``.env``。用全量摘要的话，
    有人顺手改了个部门草稿也会让「撤销」被拒，而他明明只是想撤掉刚才那次参数修改。
    全量摘要另有用处（证明本进程加载了哪一版配置），见 ``config_state.compute_rev``。
    """
    return config_state.env_rev()


def disk_settings(settings: Settings) -> Settings:
    """「当前配置」以磁盘为准：``.env`` 里的键重新读，其余沿用当前进程的。

    两个原因都不能省：

    1. ``Settings`` 是进程启动时读的，之后有人手工改了 ``.env``（或用别的工具写了），
       内存里还是旧值。拿旧值算差异会得出「没有变化」→ 拒绝保存 → 他刚改的那一行
       看着像被吞了。生效凭证 ``compute_rev`` 本来就以磁盘为准，这里跟它对齐。
    2. 但不能整份替换：数据库连接、路径这些不在配置台白名单里，测试/部署时它们
       可能来自命令行覆盖而不是 ``.env``。整份替换会让「保存一次模型配置」顺手把
       数据库连接换成文件里的默认值——那是灾难。

    读不出来（文件被占用、权限异常）就退回调用方给的那份：宁可差异算得旧一点，
    也不能让页面 500。
    """
    path = Path(config_admin.ENV_PATH)
    try:
        disk = Settings(_env_file=str(path))
        file_keys = {key.upper() for key in config_admin.read_env(path)}
    except Exception as exc:  # noqa: BLE001 - 读盘失败只降级，不抛
        logger.warning("config.disk_settings_failed", extra={"error": str(exc)})
        return settings

    keep = {
        name: value
        for name, value in settings.model_dump().items()
        if name.upper() not in file_keys
    }
    return disk.model_copy(update=keep)


# --------------------------------------------------------------------------- #
# 预演：保存前把「生效后会变成什么样」摆出来
# --------------------------------------------------------------------------- #
def _bool_label(text: str) -> str:
    return "开" if str(text).strip().lower() in {"1", "true", "yes", "on"} else "关"


def _chain_names(settings: Any, providers_json: str | None) -> list[str]:
    if providers_json is None:
        chain = settings.llm_provider_chain
    else:
        probe = settings.model_copy(update={"llm_providers": providers_json})
        chain = probe.llm_provider_chain
    return [str(item.get("name") or item.get("model") or "") for item in chain]


def _provider_signature(settings: Any, providers_json: str | None) -> list[tuple[str, ...]]:
    """用于比较的供应商快照：含密钥（只用来判断"有没有变"，绝不会打印）。"""
    probe = settings if providers_json is None else settings.model_copy(
        update={"llm_providers": providers_json}
    )
    items, _error = config_admin.raw_providers(probe)
    return [
        (
            item.name,
            item.model,
            item.api_base,
            "on" if item.enabled else "off",
            str(item.priority),
            item.api_key,
        )
        for item in items
    ]


def _describe_providers(
    before: list[tuple[str, ...]], after: list[tuple[str, ...]]
) -> list[str]:
    """逐行比较；只描述变了什么，不打印密钥。"""
    out: list[str] = []
    if len(before) != len(after):
        out.append(f"供应商数量：{len(before)} → {len(after)}")
    labels = ("名称", "模型", "接口地址", "启用", "优先级")
    for index in range(min(len(before), len(after))):
        old, new = before[index], after[index]
        fields = [
            f"{label} {old[i] or '（空）'} → {new[i] or '（空）'}"
            for i, label in enumerate(labels)
            if old[i] != new[i]
        ]
        if old[5] != new[5]:
            fields.append("API Key 已更换")
        if fields:
            out.append(f"第 {index + 1} 行：{'；'.join(fields)}")
    return out


def preview(
    section: str, updates: Mapping[str, str], settings: Settings
) -> list[str]:
    """返回人话差异；空列表 = 这次提交没有改变任何东西。

    这里的差异是**按运行时语义算的**，不是按文件字节：
    例如供应商开关关掉后，``llm_provider_chain`` 里会真的少一项——预演说少，
    生效后就是少。
    """
    section = known_section(section)
    changes: list[str] = []

    if section == "models":
        providers_json = updates.get("LLM_PROVIDERS", settings.llm_providers)
        changes.extend(
            _describe_providers(
                _provider_signature(settings, None),
                _provider_signature(settings, providers_json),
            )
        )
        before_chain = _chain_names(settings, None)
        after_chain = _chain_names(settings, providers_json)
        if before_chain != after_chain:
            changes.append(
                "实际调用顺序："
                + ("（空）" if not before_chain else " → ".join(before_chain))
                + "　变为　"
                + ("（空）" if not after_chain else " → ".join(after_chain))
            )
        old_mode = str(getattr(settings, "llm_mode", "") or "")
        new_mode = updates.get("LLM_MODE", old_mode)
        if new_mode != old_mode:
            changes.append(
                f"模型模式：{config_validate.MODE_LABELS.get(old_mode, old_mode)}　变为　"
                f"{config_validate.MODE_LABELS.get(new_mode, new_mode)}"
            )
        return changes

    for item in config_validate.section(section):
        if item.key not in updates:
            continue
        old = config_validate.current_text(item, settings)
        new = updates[item.key]
        if old == new:
            continue
        if item.kind == "bool":
            changes.append(f"{item.label}：{_bool_label(old)} → {_bool_label(new)}")
        elif item.secret:
            # 预演会回显到页面/接口响应，密钥只能说明"已更新"，不能带值。
            changes.append(f"{item.label}：已更新")
        else:
            changes.append(f"{item.label}：{old or '（空）'} → {new or '（空）'}")
    return changes


# --------------------------------------------------------------------------- #
# 预演令牌：两步提交不把密钥带回浏览器
# --------------------------------------------------------------------------- #
@dataclass
class PendingChange:
    section: str
    updates: dict[str, str]
    reason: str
    base_rev: str
    actor: str
    ip: str
    created: float = field(default_factory=time.monotonic)

    @property
    def expired(self) -> bool:
        return time.monotonic() - self.created > PENDING_TTL


class PendingStore:
    """内存里的待确认改动。

    为什么不用 hidden 表单回传：供应商的 ``api_key`` 是真实密钥（掩码在提交时已经
    被回填成真值），把它放进 HTML 等于把密钥交给浏览器——那正是规格里"不把密钥
    明文返回前端"要禁止的事。所以只回传一个随机令牌。
    """

    def __init__(self) -> None:
        self._items: dict[str, PendingChange] = {}

    def put(self, change: PendingChange) -> str:
        self._prune()
        token = secrets.token_urlsafe(18)
        self._items[token] = change
        return token

    def pop(self, token: str) -> PendingChange | None:
        change = self._items.pop(token, None)
        if change is None or change.expired:
            return None
        return change

    def clear(self) -> None:
        self._items.clear()

    def _prune(self) -> None:
        for token in [t for t, c in self._items.items() if c.expired]:
            self._items.pop(token, None)


PENDING = PendingStore()


# --------------------------------------------------------------------------- #
# 保存
# --------------------------------------------------------------------------- #
@dataclass
class SaveOutcome:
    report: config_admin.WriteReport
    reason: str
    keys: list[str]
    before_rev: str
    after_rev: str
    changes: list[str]


def save(
    section: str,
    updates: Mapping[str, str],
    *,
    reason: str,
    base_rev: str,
    settings: Settings,
    actor: str = "admin",
    ip: str = "",
) -> SaveOutcome:
    """写盘。校验/冲突都在 ``os.replace`` 之前发生，失败时文件字节级不变。"""
    section = known_section(section)
    payload = filter_updates(section, updates)
    if not payload:
        raise SectionError("没有收到任何可写字段")

    reason = config_validate.validate_reason(reason)

    before_rev = section_rev(settings)
    if base_rev and base_rev != before_rev:
        raise ConflictError(expected=base_rev, current=before_rev)

    changes = preview(section, payload, settings)
    if not changes:
        # 内容没变就不写：既避免无意义的备份，也避免审计里堆一堆「改了个寂寞」
        raise SectionError("配置没有变化，不需要保存")

    report = config_admin.write_env(payload)
    after_rev = section_rev(settings)
    return SaveOutcome(
        report=report,
        reason=reason,
        keys=[key for key in payload],
        before_rev=before_rev,
        after_rev=after_rev,
        changes=changes,
    )


async def recent_audits(
    session: Any, *, limit: int = 10, section: str = ""
) -> list[ConfigAudit]:
    """最近若干条变更记录（页面底部「最近 10 次变更」与「上次保存影响」共用）。

    查库失败返回空列表：审计看不见是遗憾，但它不该让配置页打不开。
    """
    from sqlalchemy import select

    stmt = select(ConfigAudit).order_by(ConfigAudit.id.desc()).limit(max(1, limit))
    if section:
        stmt = stmt.where(ConfigAudit.section == section)
    try:
        rows = await session.execute(stmt)
        return list(rows.scalars().all())
    except Exception as exc:  # noqa: BLE001 - 审计列表是只读装饰，失败就空着
        logger.warning("config.audit_list_failed", extra={"error": str(exc)})
        return []


@dataclass
class UndoOutcome:
    restored_from: Any
    saved_before: Any
    keys: list[str]
    before_rev: str
    after_rev: str
    original_reason: str


#: 能撤销的分区。``org`` 不在里面：它写的是 yaml 草稿，不在 ``.env`` 备份里，
#: 撤销靠删草稿（页面上写着呢），走这条路径会恢复错文件。
UNDOABLE_SECTIONS = ("models", "system")


async def restore_last(
    session: Any,
    *,
    settings: Settings,
    section: str,
    actor: str = "admin",
    ip: str = "",
) -> UndoOutcome:
    """把上一次保存撤销掉（加固 D）。

    三道闸，缺一不可：

    1. 必须真的有一条「成功的保存」审计——没保存过就没有"上一次"；
    2. 当前磁盘内容必须还是那次保存后的样子（``rev`` 对得上）。对不上说明之后
       又有人改过（手工改 ``.env``、或者别的页面又保存了一次），此时拿备份覆盖
       等于把后面的改动一起丢掉；
    3. 恢复前把当前文件也备份一份——撤销也可能撤错，得能再撤回来。
    """
    section = known_section(section)
    if section not in UNDOABLE_SECTIONS:
        raise SectionError(f"{SECTION_TITLES.get(section, section)}不支持一键撤销")

    rows = await recent_audits(session, limit=5, section=section)
    last = next((row for row in rows if row.result == "ok" and row.action == "save"), None)
    if last is None:
        raise SectionError("上一次保存的记录找不到，没法撤销（可以手工恢复 var/backup/env/ 里的备份）")

    current = section_rev(settings)
    if not current:
        raise SectionError(
            f"读不到 {config_admin.ENV_PATH}（文件不存在或被占用），为了不覆盖未知内容，撤销已中止"
        )
    if last.after_rev and current != last.after_rev:
        raise ConflictError(expected=last.after_rev, current=current)

    backup = config_admin.latest_backup()
    if backup is None:
        raise SectionError("没有找到可用的 .env 备份（备份目录 var/backup/env/ 是空的）")

    saved_before = config_admin.restore_backup(backup)
    after_rev = section_rev(settings)
    return UndoOutcome(
        restored_from=backup,
        saved_before=saved_before,
        keys=list(last.keys or []),
        before_rev=current,
        after_rev=after_rev,
        original_reason=last.reason,
    )


async def write_audit(    session: Any,
    *,
    section: str,
    keys: list[str],
    reason: str,
    actor: str = "admin",
    ip: str = "",
    result: str = "ok",
    detail: str = "",
    before_rev: str = "",
    after_rev: str = "",
    action: str = "save",
) -> bool:
    """尽力写审计。

    写不进去**不阻断保存**：配置已经落盘、业务已经按新配置跑起来了，这时候报
    "保存失败"会让人以为配置没生效，反而更容易误操作。失败只记 error 日志。
    """
    try:
        session.add(
            ConfigAudit(
                section=section,
                action=action,
                keys=keys,
                reason=reason,
                actor=actor,
                ip=ip,
                result=result,
                detail=detail,
                before_rev=before_rev,
                after_rev=after_rev,
                created_at=datetime.now(timezone.utc).replace(tzinfo=None),
            )
        )
        await session.commit()
        return True
    except Exception as exc:  # noqa: BLE001 - 审计失败不能影响配置生效
        logger.error("config.audit_failed", extra={"error": str(exc), "section": section})
        try:
            await session.rollback()
        except Exception:  # noqa: BLE001
            pass
        return False


__all__ = [
    "PENDING",
    "PENDING_TTL",
    "ConflictError",
    "PendingChange",
    "PendingStore",
    "SECTION_KEYS",
    "SECTION_TITLES",
    "SaveOutcome",
    "SectionError",
    "UNDOABLE_SECTIONS",
    "UndoOutcome",
    "allowed_keys",
    "disk_settings",
    "filter_updates",
    "known_section",
    "preview",
    "recent_audits",
    "restore_last",
    "save",
    "section_rev",
    "write_audit",
]
