"""配置读写核心：配置台页面、JSON 接口、命令行体检三处共用。

为什么要单独一个模块：这三处都要读同一份 ``.env``、做同一套校验、走同一条写入
路径。分散写三份的话，早晚出现「页面能存、命令行存不了」这种偏差。

三条硬规则（都是踩过的坑）：

1. **绝不重写整个文件**：只做「逐行匹配键名 → 替换该行」，缺失的键追加到末尾。
   ``.env`` 里那些注释（为什么这么配、哪个值是错的）比配置值本身更值钱；一次
   「读进 dict 再整体 dump」就会把注释全抹掉，下一个人再也看不懂。
2. **写前必备份**：``var/backup/env/.env.<时间戳>``，只保留最近 20 份。
3. **原子写**：先写同目录临时文件再 ``os.replace``。进程写到一半被杀，也不会
   留下半个 ``.env`` 让服务起不来。
"""

from __future__ import annotations

import json
import os
import re
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Mapping

from core.logging import get_logger

logger = get_logger(__name__)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
ENV_PATH = PROJECT_ROOT / ".env"
BACKUP_DIR = PROJECT_ROOT / "var" / "backup" / "env"

#: 备份保留份数。20 份够回溯「昨天改坏了什么」，也不至于把磁盘塞满。
MAX_BACKUPS = 20

#: 掩码标记。前端提交回来时，值里带这个标记 = 用户没改这一格，保留原值。
MASK_MARK = "***"

_LINE_RE = re.compile(r"^\s*(?P<key>[A-Za-z_][A-Za-z0-9_]*)\s*=(?P<value>.*)$")

#: 历史遗留的错键（`.env.example` 里曾经写坏过）。正确的键名在右边。
LEGACY_KEYS: dict[str, str] = {
    "API_PJNQH": "API_TOKEN",
    "IMAP_FCAS": "IMAP_INBOX",
    "IMAP_VPNAG": "IMAP_PASSWORD",
    "IMAP_GLIBB": "IMAP_USER",
}


class ConfigError(Exception):
    """配置校验失败。消息是给用人看的，会原样显示在页面上。"""


# --------------------------------------------------------------------------- #
# 掩码
# --------------------------------------------------------------------------- #
def mask_secret(value: str) -> str:
    """把密钥变成 ``sk-1***cdef`` 这种样子。

    太短的值（≤8 位）整段打码：``sk-xxx`` 露前 4 后 4 等于没遮。
    """
    v = (value or "").strip()
    if not v:
        return ""
    if len(v) <= 8:
        return MASK_MARK
    return f"{v[:4]}{MASK_MARK}{v[-4:]}"


def is_masked(value: str) -> bool:
    """判断提交上来的值是不是「未修改的掩码」。"""
    return MASK_MARK in (value or "")


# --------------------------------------------------------------------------- #
# 读
# --------------------------------------------------------------------------- #
def read_env_lines(path: Path | None = None) -> list[str]:
    p = Path(path or ENV_PATH)
    if not p.exists():
        return []
    return p.read_text(encoding="utf-8").splitlines()


def read_env(path: Path | None = None) -> dict[str, str]:
    """把 ``.env`` 读成字典（不做 ${} 展开、不认多行值）。

    只在体检和调试时用；业务取值一律走 ``Settings``，因为那边有类型和默认值。
    """
    out: dict[str, str] = {}
    for line in read_env_lines(path):
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        m = _LINE_RE.match(line)
        if not m:
            continue
        out[m.group("key")] = _unquote(m.group("value"))
    return out


def _unquote(raw: str) -> str:
    v = raw.strip()
    if len(v) >= 2 and v[0] == v[-1] and v[0] in ("'", '"'):
        return v[1:-1]
    # 行尾注释（裸值才可能被截断，带引号的不动）
    if " #" in v:
        v = v.split(" #", 1)[0].rstrip()
    return v


def detect_legacy_keys(path: Path | None = None) -> list[str]:
    """找出文件里还留着的错键，形如 ``API_PJNQH（应为 API_TOKEN）``。"""
    found: list[str] = []
    for key in read_env(path):
        if key in LEGACY_KEYS:
            found.append(f"{key}（应为 {LEGACY_KEYS[key]}）")
    return found


# --------------------------------------------------------------------------- #
# 写
# --------------------------------------------------------------------------- #
@dataclass
class EnvChange:
    key: str
    before: str
    after: str
    kind: str  # update / append / delete / same

    @property
    def visible(self) -> bool:
        return self.kind != "same"


@dataclass
class WriteReport:
    path: Path
    changes: list[EnvChange] = field(default_factory=list)
    backup: Path | None = None

    @property
    def changed(self) -> bool:
        return any(c.visible for c in self.changes)


def _needs_quote(value: str) -> bool:
    if not value:
        return False
    if value != value.strip():
        return True
    if "#" in value or "\n" in value:
        return True
    return False


def _format_value(value: str) -> str:
    if _needs_quote(value):
        # 单引号包裹；值里的单引号转义成 \'
        return "'" + value.replace("'", "\\'") + "'"
    return value


def _backup(path: Path) -> Path | None:
    if not path.exists():
        return None
    BACKUP_DIR.mkdir(parents=True, exist_ok=True)
    stamp = datetime.now().strftime("%Y%m%d_%H%M%S")
    target = BACKUP_DIR / f"{path.name}.{stamp}"
    # 同一秒内多次保存：加序号，别覆盖上一份
    idx = 1
    while target.exists():
        target = BACKUP_DIR / f"{path.name}.{stamp}-{idx}"
        idx += 1
    target.write_bytes(path.read_bytes())
    # 备份里可能有 .env 的密钥：默认 umask 会留下 0644，必须收紧到仅属主可读。
    try:
        target.chmod(0o600)
    except OSError:
        pass
    _prune_backups(path.name)
    return target


def _prune_backups(name: str) -> None:
    try:
        items = sorted(BACKUP_DIR.glob(f"{name}.*"), key=lambda p: p.stat().st_mtime)
    except OSError:
        return
    for old in items[:-MAX_BACKUPS]:
        try:
            old.unlink()
        except OSError:
            pass


def list_backups(path: Path | None = None) -> list[Path]:
    """某份文件的备份，按时间从新到旧。

    名字形如 ``.env.20261210_194000`` / ``.env.20261210_194000-1``（同一秒内
    两次保存会带序号）。排序按 mtime——同一个备份目录里可能混着别的文件，
    按文件名排会在跨天时错位。
    """
    target = Path(path or ENV_PATH)
    try:
        items = list(BACKUP_DIR.glob(f"{target.name}.*"))
    except OSError:
        return []
    return sorted(items, key=lambda p: p.stat().st_mtime, reverse=True)


def latest_backup(path: Path | None = None) -> Path | None:
    items = list_backups(path)
    return items[0] if items else None


def restore_backup(
    backup: Path, *, path: Path | None = None, backup_current: bool = True
) -> Path | None:
    """把一份备份还原成当前文件，返回「还原前那份」的备份路径。

    先把当前文件也备份一份：撤销本身也可能撤错，得能再撤回来。
    """
    target = Path(path or ENV_PATH)
    if not backup.exists():
        raise ConfigError(f"备份文件不存在：{backup}")
    saved = _backup(target) if backup_current else None
    content = backup.read_text(encoding="utf-8")
    _atomic_write(target, content)
    logger.info("config.restored", extra={"from": str(backup), "to": str(target)})
    return saved


def _file_mode(path: Path) -> int:
    """改写文件时该用的权限位：沿用原文件的，新建的按文件类型给默认值。

    为什么不能直接用 ``open(..., "w")`` 的默认权限：临时文件按 umask 通常是 0644，
    ``os.replace`` 会把这个权限带到 ``.env`` 上——一次配置台保存就把 600 变成
    0644，同机其他用户就能读走模型 Key 与邮箱口令。这是实打实的泄露路径。
    """
    try:
        return path.stat().st_mode & 0o777
    except OSError:
        return 0o600 if path.name == ".env" or path.name.startswith(".env.") else 0o644


def _atomic_write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(f".{path.name}.tmp-{os.getpid()}")
    try:
        with open(tmp, "w", encoding="utf-8", newline="\n") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        try:
            os.chmod(tmp, _file_mode(path))
        except OSError:
            pass
        os.replace(tmp, path)
    finally:
        if tmp.exists():
            try:
                tmp.unlink()
            except OSError:
                pass


def write_env(
    updates: Mapping[str, str | None],
    *,
    path: Path | None = None,
    backup: bool = True,
) -> WriteReport:
    """按键改写 ``.env``。

    ``updates`` 的值语义：

    - ``"值"``：设置为该值（空字符串 = 清空，写成 ``KEY=``）；
    - ``None``：删除该行；
    - 含 ``***`` 的字符串：**视为「用户没改」**，保留原值不动。
    """
    target = Path(path or ENV_PATH)
    lines = read_env_lines(target)
    before_map = read_env(target)

    remaining: dict[str, str | None] = {}
    for key, value in updates.items():
        if isinstance(value, str) and is_masked(value):
            continue  # 掩码 = 没改
        remaining[key] = value

    changes: list[EnvChange] = []
    out: list[str] = []
    for line in lines:
        stripped = line.strip()
        if stripped and not stripped.startswith("#"):
            m = _LINE_RE.match(line)
            if m:
                key = m.group("key")
                if key in remaining:
                    new_value = remaining.pop(key)
                    old_raw = before_map.get(key, "")
                    if new_value is None:
                        changes.append(EnvChange(key, mask_secret(old_raw), "", "delete"))
                        continue
                    out.append(f"{key}={_format_value(new_value)}")
                    changes.append(
                        EnvChange(
                            key,
                            mask_secret(old_raw),
                            mask_secret(new_value),
                            "update" if old_raw != new_value else "same",
                        )
                    )
                    continue
        out.append(line)

    if remaining:
        if out and out[-1].strip():
            out.append("")
        for key, new_value in remaining.items():
            if new_value is None:
                continue
            out.append(f"{key}={_format_value(new_value)}")
            changes.append(EnvChange(key, "", mask_secret(new_value), "append"))

    report = WriteReport(path=target, changes=changes)
    if not report.changed:
        return report

    if backup:
        report.backup = _backup(target)
    _atomic_write(target, "\n".join(out) + "\n")
    logger.info(
        "config.env_written",
        extra={
            "path": str(target),
            "keys": [c.key for c in changes if c.visible],
            "backup": str(report.backup) if report.backup else "",
        },
    )
    return report


# --------------------------------------------------------------------------- #
# 大模型供应商
# --------------------------------------------------------------------------- #
@dataclass
class ProviderItem:
    """页面上的一行供应商。``api_key`` 为空 = 保留库里原值。

    2026-12-10 加 ``enabled`` / ``priority``：旧实现里「停用」等于把这行删掉，
    配置也跟着丢了；现在停用只是不参与调用，参数还留着，重新启用不用重填。
    ``priority`` 为 0 表示「按页面行序」，保存时会被换成具体序号。
    """

    name: str
    model: str
    api_base: str = ""
    api_key: str = ""
    disable_thinking: bool = False
    enabled: bool = True
    priority: int = 0

    def as_env_dict(self) -> dict[str, Any]:
        item: dict[str, Any] = {
            "name": self.name or self.model,
            "model": self.model,
            "enabled": bool(self.enabled),
            "priority": int(self.priority or 0),
        }
        if self.api_base:
            item["api_base"] = self.api_base
        if self.api_key:
            item["api_key"] = self.api_key
        if self.disable_thinking:
            item["disable_thinking"] = True
        return item


def _normalize_base(api_base: str) -> str:
    """把接口地址归一成「不带 /chat/completions、不带尾斜杠」的根地址。

    人粘贴进来的地址什么形状都有：``.../v1``、``.../v1/``、
    ``.../v1/chat/completions``、``.../v1/chat/completions/``。
    先削尾斜杠再削后缀，否则带斜杠的那种削不掉，存下去就成了
    ``.../v1/chat/completions``——之后客户端再拼一次端点，路径会重复。
    """
    base = (api_base or "").strip().rstrip("/")
    for suffix in ("/chat/completions", "/completions"):
        if base.endswith(suffix):
            base = base[: -len(suffix)]
    return base.rstrip("/")


def list_providers(chain: list[dict[str, str]]) -> list[dict[str, object]]:
    """把 ``settings.llm_provider_chain`` 变成页面能显示的行（key 已掩码）。

    注意：``chain`` 已经**过滤掉停用的、排序过的**，只用于「调用顺序」展示。
    配置台要显示全部（含停用）请用 :func:`raw_providers`。
    """
    return [
        {
            "name": p.get("name", ""),
            "model": p.get("model", ""),
            "api_base": p.get("api_base", ""),
            "api_key_mask": mask_secret(p.get("api_key", "")),
            "has_key": bool((p.get("api_key") or "").strip()),
            "disable_thinking": p.get("disable_thinking") == "true",
            "enabled": True,
            "priority": index,
        }
        for index, p in enumerate(chain, start=1)
    ]


def raw_providers(settings: Any) -> tuple[list[ProviderItem], str]:
    """读 ``LLM_PROVIDERS`` 原始数组（**含停用项**），返回 ``(列表, 解析错误)``。

    为什么不能用 ``llm_provider_chain``：那个属性已经把停用项滤掉了，页面上
    「启用的开关」会在保存后消失——用户会当成"配置丢了"。
    """
    import json

    raw = str(getattr(settings, "llm_providers", "") or "").strip()
    if not raw:
        return [], ""
    try:
        items = json.loads(raw)
    except json.JSONDecodeError as exc:
        return [], f"LLM_PROVIDERS 不是合法 JSON：{exc}"
    if not isinstance(items, list):
        return [], "LLM_PROVIDERS 应该是一个 JSON 数组"

    rows: list[tuple[int, int, ProviderItem]] = []
    for index, item in enumerate(items, start=1):
        if not isinstance(item, dict):
            continue
        try:
            priority = int(str(item.get("priority") or index).strip())
        except ValueError:
            priority = index
        rows.append(
            (
                priority,
                index,
                ProviderItem(
                    name=str(item.get("name") or ""),
                    model=str(item.get("model") or ""),
                    api_base=str(item.get("api_base") or ""),
                    api_key=str(item.get("api_key") or ""),
                    disable_thinking=str(item.get("disable_thinking") or "").strip().lower()
                    in {"1", "true", "yes", "on"},
                    # 老配置没有这个字段 = 启用
                    enabled=str(item.get("enabled", "")).strip().lower()
                    not in {"0", "false", "no", "off"},
                    priority=priority,
                ),
            )
        )
    rows.sort(key=lambda row: (row[0], row[1]))
    return [row[2] for row in rows], ""


def validate_providers(items: list[ProviderItem]) -> list[ProviderItem]:
    """校验并归一化，返回可直接落盘的一批；有问题抛 ``ConfigError``。

    三道跨行规则（都会直接让模型调用不可用，所以必须在保存前挡）：

    - 至少一个启用（全停用 = 调用必失败，而且不会报错，只会每轮静默退回规则）；
    - 优先级不重复（重复时排序结果取决于数组顺序，人看不出为什么"顺序又变了"）；
    - ``model + api_base`` 不重复（解析层按这两项去重，页面不拦就会"填两行只生效一行"）。
    """
    cleaned: list[ProviderItem] = []
    seen: set[tuple[str, str]] = set()
    seen_priority: dict[int, str] = {}

    for index, item in enumerate(items, start=1):
        model = (item.model or "").strip()
        if not model:
            raise ConfigError(f"第 {index} 行没有填模型名")
        base = _normalize_base(item.api_base)
        if base and not base.startswith(("http://", "https://")):
            raise ConfigError(f"第 {index} 行的接口地址要以 http:// 或 https:// 开头")
        key = (model, base)
        if item.enabled and key in seen:
            raise ConfigError(f"第 {index} 行与前面重复：模型 {model} + 地址 {base or '（空）'}")
        if item.enabled:
            seen.add(key)

        priority = int(item.priority or index)
        if not 1 <= priority <= 99:
            raise ConfigError(f"第 {index} 行的优先级要在 1–99 之间（现在是 {priority}）")
        if item.enabled:
            if priority in seen_priority:
                raise ConfigError(
                    f"优先级 {priority} 被「{seen_priority[priority]}」和第 {index} 行同时占用了，改一个"
                )
            seen_priority[priority] = item.name or model

        cleaned.append(
            ProviderItem(
                name=(item.name or "").strip() or model,
                model=model,
                api_base=base,
                api_key=(item.api_key or "").strip(),
                disable_thinking=bool(item.disable_thinking),
                enabled=bool(item.enabled),
                priority=priority,
            )
        )

    if cleaned and not any(item.enabled for item in cleaned):
        raise ConfigError("至少要启用一个供应商，否则所有调用都会失败（只是不会报错）")
    return cleaned


def providers_to_env(items: list[ProviderItem]) -> str:
    """序列化成 ``LLM_PROVIDERS`` 的单行 JSON。"""
    payload = [item.as_env_dict() for item in items]
    return json.dumps(payload, ensure_ascii=False, separators=(",", ":"))


def backfill_keys(items: list[ProviderItem], existing: list[dict[str, str]]) -> list[ProviderItem]:
    """把「用户没改的掩码」换回真实 key。

    页面上 key 显示成 ``sk-1***cdef``，用户不动它直接保存时，提交上来就是那串
    掩码。这里按 ``model + api_base`` 找回原 key；找不到就留空（该项本来就没 key）。
    """
    by_key = {(p.get("model", ""), _normalize_base(p.get("api_base", ""))): p.get("api_key", "") for p in existing}
    for item in items:
        if item.api_key and is_masked(item.api_key):
            item.api_key = by_key.get((item.model, _normalize_base(item.api_base)), "")
    return items


# --------------------------------------------------------------------------- #
# 业务配置草稿：只写 config/departments.d，主文件 positions.yaml 一个字不动
# --------------------------------------------------------------------------- #
#: 草稿文件头。既是「这是程序生成的」标记，也是「可以安全删除」的依据——
#: 清理过期草稿时只删带这个标记的文件，人手写的文件一概不碰。
MANAGED_MARK = "# managed-by: ai-hr-config-console"

#: 草稿注释：解释这个文件为什么存在，避免下一个人以为是配置漏写了一半。
DRAFT_HEADER = (
    f"{MANAGED_MARK}\n"
    "# 本文件由配置台自动生成：只覆盖该部门的「主管信息」这一块，\n"
    "# 部门下的岗位、历史候选人的归属都不受影响（那些在 positions.yaml 里）。\n"
    "# 删掉本文件 = 恢复成 positions.yaml 里写的主管。\n"
)


@dataclass
class SupervisorDraft:
    """一个部门的主管信息（页面提交上来的格子）。"""

    name: str = ""
    title: str = ""
    email: str = ""
    feishu_open_id: str = ""
    dingtalk_user_id: str = ""
    feishu_chat_id: str = ""
    dingtalk_chat_id: str = ""


def default_draft_dir(config_path: Path | None = None) -> Path:
    """草稿目录：与业务配置同级的 ``departments.d``。

    跟着 ``config_path`` 走而不是硬编码项目根：测试里配置指向
    ``tests/fixtures/positions.test.yaml``，草稿就该落在 ``tests/fixtures/departments.d``，
    否则测试会往真实配置目录里写文件。
    """
    base = Path(config_path).parent if config_path else (PROJECT_ROOT / "config")
    return base / "departments.d"


def _draft_filename(name: str) -> str:
    """部门名 → 文件名。中文保留（可读性优先），非常规字符换成 ``-``。"""
    import hashlib

    stem = re.sub(r"[^\w.\-]+", "-", name, flags=re.UNICODE).strip("-.") or "dept"
    digest = hashlib.sha1(name.encode("utf-8")).hexdigest()[:6]
    return f"{stem}-{digest}.yaml"


def default_company_dir(config_path: Path | None = None) -> Path:
    base = Path(config_path).parent if config_path else (PROJECT_ROOT / "config")
    return base / "company.d"


def write_company_overlay(
    payload: dict,
    *,
    config_path: Path | None = None,
    backup: bool = True,
) -> Path:
    """写 ``company.d/company.yaml`` 覆盖层（公司/HR/邮箱/调度）。

    不修改 ``positions.yaml``。写入前用 pydantic 校验；写临时文件再原子替换。
    """
    import yaml

    from schema.config import CompanyConfig

    departments = payload.pop("departments", []) if isinstance(payload, dict) else []
    try:
        CompanyConfig.model_validate({**payload, "departments": departments})
    except Exception as exc:  # noqa: BLE001 - pydantic 的报错直接给人看
        raise ConfigError(f"公司配置校验失败：{exc}") from exc

    target_dir = default_company_dir(config_path)
    target_dir.mkdir(parents=True, exist_ok=True)
    path = target_dir / "company.yaml"
    body = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, default_flow_style=False)
    if backup and path.exists():
        _backup(path)
    _atomic_write(path, "# 由配置台生成：公司/HR/邮箱/调度覆盖层（不改 positions.yaml）\n" + body)
    return path


def default_positions_dir(config_path: Path | None = None) -> Path:
    base = Path(config_path).parent if config_path else (PROJECT_ROOT / "config")
    return base / "positions.d"


def write_position_draft(
    payload: dict,
    *,
    config_path: Path | None = None,
    backup: bool = True,
) -> Path:
    """写一个岗位覆盖草稿 ``positions.d/<code>-<hash>.yaml``。

    复用 ``_merge_draft_positions``：同 code 的草稿覆盖主配置，并会从原部门迁走。
    """
    import hashlib
    import re

    import yaml

    from schema.config import PositionConfig

    try:
        position = PositionConfig.model_validate(payload)
    except Exception as exc:  # noqa: BLE001
        raise ConfigError(f"岗位配置校验失败：{exc}") from exc
    target_dir = default_positions_dir(config_path)
    target_dir.mkdir(parents=True, exist_ok=True)
    stem = re.sub(r"[^\w.\-]+", "-", position.code, flags=re.UNICODE).strip("-.") or "position"
    digest = hashlib.sha1(position.code.encode("utf-8")).hexdigest()[:6]
    path = target_dir / f"{stem}-{digest}.yaml"
    body = yaml.safe_dump(
        position.model_dump(mode="json"), allow_unicode=True, sort_keys=False, default_flow_style=False
    )
    if backup and path.exists():
        _backup(path)
    _atomic_write(path, "# 由配置台生成：岗位与筛选覆盖草稿\n" + body)
    return path


def validate_supervisor(
    item: SupervisorDraft, *, department: str, channel: str = "feishu"
) -> SupervisorDraft:
    """校验一格主管信息。只挡「明显填错」，不挡「还没填」。

    ``channel`` 决定平台 ID 的校验规则：飞书 open_id 必须是 ``ou_`` 开头；
    钉钉 userId 是纯数字/工号，**不能**套用 ``ou_`` 规则。两种 ID 分开存储，
    切换平台不会把另一边的值洗掉。
    """
    name = (item.name or "").strip()
    title = (item.title or "").strip()
    email = (item.email or "").strip()
    open_id = (item.feishu_open_id or "").strip()
    dingtalk_id = (item.dingtalk_user_id or "").strip()
    feishu_chat = (item.feishu_chat_id or "").strip()
    dingtalk_chat = (item.dingtalk_chat_id or "").strip()

    if not name:
        raise ConfigError(f"「{department}」的主管姓名不能为空")
    if len(name) > 64:
        raise ConfigError(f"「{department}」的主管姓名过长（最多 64 字）")
    if email and ("@" not in email or " " in email or email.endswith("@")):
        raise ConfigError(f"「{department}」的邮箱格式不对：{email}")
    if open_id:
        if not open_id.startswith("ou_"):
            raise ConfigError(
                f"「{department}」的飞书 open_id 应以 ou_ 开头（现在是 {open_id}）。"
                "不确定就留空，让主管自己在群里说一句「绑定" + department + "」。"
            )
        if len(open_id) > 128:
            raise ConfigError(f"「{department}」的飞书 open_id 过长（最多 128 字符）")
    if dingtalk_id:
        # 钉钉 userId 可以是数字，也可以是工号；只挡空白/超长/明显是 URL 的值。
        if any(ch.isspace() for ch in dingtalk_id) or len(dingtalk_id) > 128:
            raise ConfigError(f"「{department}」的钉钉 userId 不合法：{dingtalk_id}")
        if dingtalk_id.lower().startswith(("http://", "https://")):
            raise ConfigError(f"「{department}」的钉钉 userId 不能填 URL")
    for label, value in (("飞书群 ID", feishu_chat), ("钉钉群 ID", dingtalk_chat)):
        if len(value) > 128:
            raise ConfigError(f"「{department}」的{label}过长（最多 128 字符）")
    return SupervisorDraft(
        name=name,
        title=title,
        email=email,
        feishu_open_id=open_id,
        dingtalk_user_id=dingtalk_id,
        feishu_chat_id=feishu_chat,
        dingtalk_chat_id=dingtalk_chat,
    )


def write_department_drafts(
    entries: Mapping[str, SupervisorDraft],
    *,
    draft_dir: Path | None = None,
    known_departments: list[str] | None = None,
    backup: bool = True,
    channel: str = "feishu",
) -> list[Path]:
    """把每个部门的主管信息写成 ``departments.d/<部门>.yaml``。

    只写「主管」这一块，不写岗位。合并逻辑见 ``config/settings.py``
    ``_merge_draft_departments``：同名部门只替换 supervisor，岗位原样保留。

    ``known_departments`` 给了就顺手清理过期草稿（部门已改名的那些），
    否则一个旧文件会凭空多出一个部门。
    """
    import yaml

    target_dir = Path(draft_dir or default_draft_dir())
    target_dir.mkdir(parents=True, exist_ok=True)

    written: list[Path] = []
    seen_names: set[str] = set()
    for department, raw in entries.items():
        item = validate_supervisor(raw, department=department, channel=channel)
        seen_names.add(department)
        payload = {
            "name": department,
            "supervisor": {
                "name": item.name,
                "title": item.title,
                "email": item.email,
                "feishu_open_id": item.feishu_open_id,
                "dingtalk_user_id": item.dingtalk_user_id,
                "feishu_chat_id": item.feishu_chat_id,
                "dingtalk_chat_id": item.dingtalk_chat_id,
            },
        }
        body = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False, default_flow_style=False)
        path = target_dir / _draft_filename(department)
        if backup and path.exists():
            backup_path = _backup(path)
            if backup_path:
                logger.info("config.draft_backup", extra={"path": str(path), "backup": str(backup_path)})
        _atomic_write(path, DRAFT_HEADER + body)
        written.append(path)

    if known_departments is not None:
        _prune_managed_drafts(target_dir, set(known_departments))
    return written


def read_department_drafts(draft_dir: Path | None = None) -> dict[str, Path]:
    """``{部门名: 草稿文件}``——页面上「这条是草稿还是原生配置」全靠它。

    只认带 :data:`MANAGED_MARK` 的文件。人手写的 ``departments.d/xxx.yaml``
    一样会被加载（合并逻辑不看标记），但它不是配置台生成的，就不该在页面上
    显示成「草稿」、更不该被「删除草稿」按钮删掉。
    """
    import yaml

    out: dict[str, Path] = {}
    target_dir = Path(draft_dir or default_draft_dir())
    if not target_dir.is_dir():
        return out
    for path in sorted(target_dir.glob("*.yaml")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not text.startswith(MANAGED_MARK):
            continue
        try:
            payload = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            continue
        name = str(payload.get("name") or "").strip() if isinstance(payload, dict) else ""
        if name:
            out[name] = path
    return out


def delete_department_draft(
    department: str, *, draft_dir: Path | None = None, backup: bool = True
) -> Path | None:
    """删掉一个部门的草稿（只删程序生成的）。返回被删文件，没有草稿返回 ``None``。

    删之前先把草稿备份进 ``var/backup/env/``：删草稿是「恢复成 positions.yaml
    的原生配置」，但它也可能删错——尤其当原生配置里根本没有这个主管时。
    备份是最后一道退路，比让人重填一遍便宜。
    """
    path = read_department_drafts(draft_dir).get(department)
    if path is None:
        return None
    if backup:
        saved = _backup(path)
        if saved:
            logger.info("config.draft_backup", extra={"path": str(path), "backup": str(saved)})
    try:
        path.unlink()
    except OSError as exc:
        raise ConfigError(f"删除草稿文件失败：{exc}") from exc
    logger.info("config.draft_deleted", extra={"path": str(path), "department": department})
    return path


def _prune_managed_drafts(draft_dir: Path, keep: set[str]) -> None:
    """删掉「程序生成、且部门已不存在」的草稿。人手写的文件一律不动。"""
    import yaml

    for path in sorted(Path(draft_dir).glob("*.yaml")):
        try:
            text = path.read_text(encoding="utf-8")
        except OSError:
            continue
        if not text.startswith(MANAGED_MARK):
            continue
        try:
            payload = yaml.safe_load(text) or {}
        except yaml.YAMLError:
            continue
        name = str(payload.get("name") or "").strip()
        if name and name not in keep:
            try:
                path.unlink()
                logger.info("config.draft_pruned", extra={"path": str(path), "department": name})
            except OSError:
                pass


__all__ = [
    "BACKUP_DIR",
    "ConfigError",
    "DRAFT_HEADER",
    "ENV_PATH",
    "EnvChange",
    "LEGACY_KEYS",
    "MANAGED_MARK",
    "MASK_MARK",
    "PROJECT_ROOT",
    "ProviderItem",
    "SupervisorDraft",
    "WriteReport",
    "backfill_keys",
    "default_draft_dir",
    "delete_department_draft",
    "detect_legacy_keys",
    "is_masked",
    "latest_backup",
    "list_backups",
    "list_providers",
    "mask_secret",
    "providers_to_env",
    "raw_providers",
    "read_department_drafts",
    "read_env",
    "read_env_lines",
    "restore_backup",
    "validate_providers",
    "validate_supervisor",
    "write_department_drafts",
    "write_env",
]
