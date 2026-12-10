"""测试收集质量：同名测试函数会被 Python 静默覆盖，必须为零。"""

from __future__ import annotations

import ast
import collections
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent


def test_no_duplicate_test_function_names() -> None:
    duplicates: dict[str, list[str]] = {}
    for path in TESTS_DIR.glob("test_*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        names = [
            node.name
            for node in tree.body
            if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef))
            and node.name.startswith("test_")
        ]
        repeated = [name for name, count in collections.Counter(names).items() if count > 1]
        if repeated:
            duplicates[path.name] = repeated
    assert duplicates == {}, f"存在会被静默覆盖的同名测试：{duplicates}"


def test_no_plaintext_database_password_in_tracked_configs() -> None:
    """仓库内配置/示例不允许出现带真实口令的 DATABASE_URL 形态。"""
    roots = [TESTS_DIR.parent / "config", TESTS_DIR.parent / ".env.example"]
    offenders: list[str] = []
    for root in roots:
        paths = [root] if root.is_file() else list(root.rglob("*"))
        for path in paths:
            if not path.is_file() or path.suffix not in {".yaml", ".yml", ".example", ""}:
                continue
            text = path.read_text(encoding="utf-8", errors="ignore")
            if "postgresql+asyncpg://" in text and "please-change-me" not in text:
                # 允许占位符/无口令的本机示例；命中“user:password@”就报
                for line in text.splitlines():
                    if "postgresql+asyncpg://" in line and "@" in line:
                        head = line.split("//", 1)[-1].split("@", 1)[0]
                        if ":" in head and "<" not in head and "***" not in head:
                            if head.rsplit(":", 1)[-1] not in {"hr", ""}:
                                offenders.append(f"{path}: {line.strip()[:80]}")
    assert offenders == [], f"疑似明文数据库口令：{offenders}"
