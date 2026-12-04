"""结构化日志：单行 JSON，带 request_id / logger / 时间戳，便于服务器侧检索。

输出两路：
- stdout：容器部署由 ``docker logs`` 收集，始终开启；
- 文件：``var/logs/app.log``（10MB × 5 轮转），供无人值守时回溯。
  容器部署把 ``./var`` 挂到宿主机后，日志会直接落在宿主机 ``var/logs/``。
  用 ``LOG_TO_FILE=0`` 关闭，``LOG_FILE`` 指定其他路径。
"""

from __future__ import annotations

import json
import logging
import os
import sys
from contextvars import ContextVar
from datetime import datetime, timezone
from logging.handlers import RotatingFileHandler
from pathlib import Path
from typing import Any

#: 由 request_id 中间件写入，日志格式化器读取
request_id_ctx: ContextVar[str] = ContextVar("request_id", default="-")

#: 仓库根目录（core/logging.py 的上一级）
BASE_DIR = Path(__file__).resolve().parents[1]

#: 单文件上限与保留份数：按 10MB×5 约 60MB 封顶，避免磁盘被日志吃满
_MAX_BYTES = 10 * 1024 * 1024
_BACKUP_COUNT = 5

_CONFIGURED = False


class JsonFormatter(logging.Formatter):
    def format(self, record: logging.LogRecord) -> str:
        payload: dict[str, Any] = {
            "ts": datetime.now(timezone.utc).isoformat(timespec="milliseconds"),
            "level": record.levelname,
            "logger": record.name,
            "request_id": request_id_ctx.get(),
            "message": record.getMessage(),
        }
        extra = getattr(record, "extra_fields", None)
        if isinstance(extra, dict):
            payload.update(extra)
        if record.exc_info:
            payload["exc_info"] = self.formatException(record.exc_info)
        return json.dumps(payload, ensure_ascii=False)


def _log_file_path() -> Path | None:
    """日志文件路径；``LOG_TO_FILE=0`` 时返回 None（只写 stdout）。"""
    if os.getenv("LOG_TO_FILE", "1").strip().lower() in {"0", "false", "no", "off"}:
        return None
    raw = (os.getenv("LOG_FILE") or "").strip()
    return Path(raw) if raw else BASE_DIR / "var" / "logs" / "app.log"


def configure_logging(level: int = logging.INFO) -> None:
    global _CONFIGURED
    if _CONFIGURED:
        return

    formatter = JsonFormatter()
    handler = logging.StreamHandler(sys.stdout)
    handler.setFormatter(formatter)
    handlers: list[logging.Handler] = [handler]

    path = _log_file_path()
    if path is not None:
        try:
            path.parent.mkdir(parents=True, exist_ok=True)
            file_handler = RotatingFileHandler(
                path, maxBytes=_MAX_BYTES, backupCount=_BACKUP_COUNT, encoding="utf-8"
            )
            file_handler.setFormatter(formatter)
            handlers.append(file_handler)
        except OSError as exc:
            # 磁盘只读 / 目录无权限时必须还能启动：退回只写 stdout。
            # 这里不能用 get_logger（会递归回到本函数），直接写 stderr。
            sys.stderr.write(f"[logging] 文件日志不可用，已退回 stdout：{exc}\n")

    root = logging.getLogger()
    root.handlers = handlers
    root.setLevel(level)
    # 第三方库降噪
    for noisy in ("httpx", "httpcore", "apscheduler.executors.default"):
        logging.getLogger(noisy).setLevel(logging.WARNING)
    _CONFIGURED = True


def get_logger(name: str) -> logging.Logger:
    configure_logging()
    return logging.getLogger(name)


def log_extra(**fields: Any) -> dict[str, Any]:
    """构造 logging 的额外字段：``logger.info("x", extra=log_extra(candidate_id=1))``。"""
    return {"extra_fields": fields}
