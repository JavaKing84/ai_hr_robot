"""新增部门接入：在飞书里说一句「新增部门：市场部」，机器人生成部门草稿。

和岗位录入一样，**不直接改主配置**：
- 草稿先落在 ``config/departments.d/_pending``，等 HR 回复「确认部门」；
- 确认后写入 ``config/departments.d/<部门>.yaml``，由 ``Settings.load_company_config``
  合并，下一轮任务生效；
- 主管与部门群在确认时一起绑定，避免「部门建好了但简历包不知道发哪」。

为什么单独一个目录：``config/positions.yaml`` 是给开发看的，缩进错一格整轮任务
起不来；草稿目录让 HR 的日常新增不碰主配置，删部门就是删文件。
"""

from __future__ import annotations

import hashlib
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import yaml

from client.llm import LLMClient
from config.settings import BASE_DIR, Settings
from core.logging import get_logger, log_extra
from schema.config import DepartmentConfig, PositionConfig
from service.job_intake import JobIntakeError, JobIntakeService

logger = get_logger(__name__)

#: 正式部门草稿目录。测试会 monkeypatch 这个常量，所以路径每次调用时再算。
DEPT_DRAFT_DIR = BASE_DIR / "config" / "departments.d"
PENDING_DIRNAME = "_pending"

_NEW_DEPT_RE = re.compile(r"(新增|新建|创建|添加|开个|开一个)\s*(新)?部门|新部门", re.IGNORECASE)
_DEPT_NAME_RE = re.compile(
    r"(?:新增|新建|创建|添加|开个|开一个)\s*(?:新)?部门\s*[：:\s]*([^\s，,。；;：:]+)"
)
_SUPERVISOR_RE = re.compile(r"(?:主管|负责人|部门负责人)\s*[：:\s]*([^\s，,。；;：:]+)")
_TITLE_RE = re.compile(r"岗位\s*[：:]\s*([^，,。；;\n]+)")
_HEADCOUNT_RE = re.compile(r"招\s*(\d+)\s*人")
_ILLEGAL_FILENAME = re.compile(r'[\\/:*?"<>|\s]+')


def draft_dir() -> Path:
    """正式部门草稿目录（跟随 monkeypatch）。"""
    return DEPT_DRAFT_DIR


def pending_dir() -> Path:
    return draft_dir() / PENDING_DIRNAME


class DepartmentIntakeError(ValueError):
    """部门解析失败或前置条件不满足：直接回给发消息的人。"""


@dataclass
class DepartmentDraft:
    name: str
    supervisor_name: str
    position: PositionConfig
    supervisor_title: str = ""
    supervisor_email: str = ""
    #: 申请来源：谁在哪个群发起的。确认后用它在原群回执，并把申请人绑成主管。
    applicant_open_id: str = ""
    chat_id: str = ""
    applicant_is_hr: bool = False
    source: str = "rule"
    meta: dict[str, Any] = field(default_factory=dict)

    @property
    def code(self) -> str:
        return _safe_name(self.name)


def _safe_name(name: str) -> str:
    cleaned = _ILLEGAL_FILENAME.sub("_", (name or "").strip()).strip("._")
    if cleaned:
        return cleaned
    return f"dept_{hashlib.sha1((name or '').encode('utf-8')).hexdigest()[:8]}"


def _payload(draft: DepartmentDraft) -> dict[str, Any]:
    return {
        "name": draft.name,
        "supervisor": {
            "name": draft.supervisor_name,
            "title": draft.supervisor_title or draft.supervisor_name,
            "feishu_open_id": "",
            "email": draft.supervisor_email,
        },
        "positions": [draft.position.model_dump(mode="json")],
        # _meta 不是 DepartmentConfig 的字段，pydantic 默认忽略；它只用于确认时
        # 把回执发回原群、把申请人绑成主管。
        "_meta": {
            "applicant_open_id": draft.applicant_open_id,
            "chat_id": draft.chat_id,
            "applicant_is_hr": draft.applicant_is_hr,
            "source": draft.source,
        },
    }


def _dump(path: Path, payload: dict[str, Any], *, header: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    body = yaml.safe_dump(payload, allow_unicode=True, sort_keys=False)
    path.write_text(f"{header}\n{body}", encoding="utf-8")


class DepartmentIntakeService:
    def __init__(self, *, settings: Settings, llm: LLMClient | None) -> None:
        self.settings = settings
        self.llm = llm

    # ------------------------------------------------------------------ 解析
    async def parse(self, text: str) -> DepartmentDraft:
        text = (text or "").strip()
        if len(text) < 8 or not _NEW_DEPT_RE.search(text):
            raise DepartmentIntakeError("没看出是在新增部门。可以说：「新增部门：市场部，主管王芳，岗位市场运营专员……」")

        match = _DEPT_NAME_RE.search(text)
        department = (match.group(1) if match else "").strip()
        supervisor_match = _SUPERVISOR_RE.search(text)
        supervisor_name = (supervisor_match.group(1) if supervisor_match else "").strip()

        job_intake = JobIntakeService(settings=self.settings, llm=self.llm)
        try:
            position = await job_intake.parse(text)
        except JobIntakeError as exc:
            raise DepartmentIntakeError(str(exc)) from exc

        if not department:
            # 模型/规则可能把「市场部」抽进 position.department；再兜一次底。
            department = (position.department or "").strip()
        if not department:
            raise DepartmentIntakeError("请告诉我部门名，例如：「新增部门：市场部」。")
        if not supervisor_name:
            raise DepartmentIntakeError(
                f"收到「{department}」。请告诉我谁担任部门主管，例如：「主管：王芳」。"
            )

        # 部门名以人说的为准，岗位归位也按这个部门。
        position.department = department

        # 规则兜底时标题常被抽成整句（「新增部门：设计部」）。人已经写了
        # 「岗位：视觉设计师」，就以这一句为准，别让错误标题进配置。
        title_match = _TITLE_RE.search(text)
        if title_match:
            title = title_match.group(1).strip()
            if title:
                position.title = title
        headcount_match = _HEADCOUNT_RE.search(text)
        if headcount_match:
            position.headcount = max(1, int(headcount_match.group(1)))

        position.code = self._unique_code(self._code_from_title(position.title))

        return DepartmentDraft(
            name=department,
            supervisor_name=supervisor_name,
            position=position,
            supervisor_title=supervisor_name,
            source=job_intake.last_source,
        )

    @staticmethod
    def _code_from_title(title: str) -> str:
        """英文标题取 slug；中文标题用短哈希，避免生成一串无法阅读的部门名。"""
        slug = re.sub(r"[^a-z0-9]+", "_", (title or "").lower()).strip("_")
        if slug:
            return slug
        return f"position_{hashlib.sha1((title or '').encode('utf-8')).hexdigest()[:8]}"

    def _unique_code(self, code: str) -> str:
        existing = {p.code for p in self.settings.load_company_config().positions}
        base = (code or "position").strip() or "position"
        if base not in existing:
            return base
        index = 2
        while f"{base}_{index}" in existing:
            index += 1
        return f"{base}_{index}"

    # ------------------------------------------------------------------ 暂存
    def stage(self, draft: DepartmentDraft) -> Path:
        path = pending_dir() / f"{draft.code}.yaml"
        _dump(
            path,
            _payload(draft),
            header="# 待 HR 确认的新增部门草稿（尚未生效）。回复「确认部门」后移入 departments.d/。\n",
        )
        logger.info("department.staged", extra=log_extra(code=draft.code, path=str(path)))
        return path

    def staged_codes(self) -> list[str]:
        directory = pending_dir()
        if not directory.is_dir():
            return []
        return sorted(path.stem for path in directory.glob("*.yaml"))

    def latest_staged_code(self) -> str | None:
        directory = pending_dir()
        if not directory.is_dir():
            return None
        files = sorted(directory.glob("*.yaml"), key=lambda p: p.stat().st_mtime, reverse=True)
        return files[0].stem if files else None

    def load_staged(self, code: str) -> DepartmentDraft | None:
        path = pending_dir() / f"{code}.yaml"
        if not path.is_file():
            return None
        try:
            payload = yaml.safe_load(path.read_text(encoding="utf-8")) or {}
            department = DepartmentConfig.model_validate(payload)
            position = department.positions[0]
        except Exception as exc:  # noqa: BLE001 - 坏草稿按不存在处理，不阻塞其他消息
            logger.warning(
                "department.staged_invalid",
                extra=log_extra(path=str(path), error=f"{type(exc).__name__}: {exc}"),
            )
            return None
        meta = payload.get("_meta") or {}
        return DepartmentDraft(
            name=department.name,
            supervisor_name=department.supervisor.name,
            supervisor_title=department.supervisor.title,
            supervisor_email=department.supervisor.email,
            position=position,
            applicant_open_id=str(meta.get("applicant_open_id") or ""),
            chat_id=str(meta.get("chat_id") or ""),
            applicant_is_hr=bool(meta.get("applicant_is_hr")),
            source=str(meta.get("source") or "rule"),
        )

    def discard(self, code: str) -> bool:
        path = pending_dir() / f"{code}.yaml"
        try:
            path.unlink()
            return True
        except FileNotFoundError:
            return False

    def commit(self, draft: DepartmentDraft) -> Path:
        path = draft_dir() / f"{draft.code}.yaml"
        _dump(
            path,
            _payload(draft),
            header="# 由机器人生成（HR 在飞书确认的新增部门）。手改也可以，格式同 positions.yaml。\n",
        )
        self.discard(draft.code)
        logger.info("department.committed", extra=log_extra(code=draft.code, path=str(path)))
        return path

    # ------------------------------------------------------------------ 文案
    def describe_pending(self, draft: DepartmentDraft) -> str:
        position = draft.position
        lines = [
            "我理解成一条新部门申请：",
            "",
            f"部门：{draft.name}",
            f"主管：{draft.supervisor_name}（本群）",
            f"岗位：{position.title}｜{position.headcount} 人",
        ]
        if position.screening.hard_conditions:
            labels = "、".join(item.label or item.field for item in position.screening.hard_conditions)
            lines.append(f"硬性条件：{labels}")
        if position.screening.weighted:
            labels = "、".join(item.label or item.field for item in position.screening.weighted)
            lines.append(f"加权项：{labels}")
        lines += [
            "",
            "确认后我会创建部门，并把本群作为该部门群。",
            "已转给 HR 确认，请稍候。",
        ]
        return "\n".join(lines)

    def describe_for_hr(self, draft: DepartmentDraft) -> str:
        position = draft.position
        return "\n".join(
            [
                f"新增部门申请「{draft.name}」：",
                "",
                f"主管：{draft.supervisor_name}",
                f"岗位：{position.title}（{position.headcount} 人）",
                f"申请人：{'HR' if draft.applicant_is_hr else draft.supervisor_name}",
                f"群：{draft.chat_id or '未记录'}",
                "",
                "回复「确认部门」创建，回复「取消部门」作废。",
            ]
        )

    def describe_created(self, draft: DepartmentDraft, *, bound: bool = True) -> str:
        if not bound:
            return "\n".join(
                [
                    f"{draft.name}已创建。",
                    f"请把我和{draft.supervisor_name}拉进{draft.name}群，",
                    f"让 TA 在群里说「绑定{draft.name}」，之后简历包才会进这个群。",
                    f"岗位：{draft.position.title}（{draft.position.headcount} 人），下一轮收简历开始生效。",
                ]
            )
        return "\n".join(
            [
                f"{draft.name}已创建，本群已绑定为{draft.name}群。",
                f"岗位：{draft.position.title}（{draft.position.headcount} 人），下一轮收简历开始生效。",
                "",
                "以后在本群直接说：「通知张三、李四，下周五上午 10:00」即可安排面试。",
            ]
        )
