"""配置体检：装这套系统时先跑它，逐项告诉你「还缺什么、去哪填」。

用法（在项目根目录）::

    .venv\\Scripts\\python.exe scripts\\doctor.py          # 全套（含探库）
    .venv\\Scripts\\python.exe scripts\\doctor.py --no-db  # 库还没起也可以跑

它和网页版配置台用的是同一份检查逻辑（``service/config_doctor.py``），所以两边
不会给出不同结论。退出码：有 ❌ 返回 1，只有 ⚠️ 返回 0。
"""

from __future__ import annotations

import argparse
import asyncio
import sys
from pathlib import Path

PROJECT_ROOT = Path(__file__).resolve().parents[1]
if str(PROJECT_ROOT) not in sys.path:
    sys.path.insert(0, str(PROJECT_ROOT))

from config.settings import get_settings  # noqa: E402
from service.config_doctor import run_checks, summary  # noqa: E402


def _print(checks: list) -> None:
    width = max((len(c.title) for c in checks), default=10)
    for c in checks:
        line = f"{c.icon}  {c.title.ljust(width)}  {c.detail}"
        print(line)
        if c.hint and c.level in ("warn", "fail"):
            print(f"   {' ' * width}  → {c.hint}")


async def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="配置体检")
    parser.add_argument("--no-db", action="store_true", help="跳过数据库检查（库没起时用）")
    args = parser.parse_args(argv)

    settings = get_settings()
    print("ai-hr 配置体检")
    print(f"项目：{PROJECT_ROOT}")
    print(f"环境：{settings.environment} · 渠道 {settings.im_channel} · 邮件 {settings.mail_mode}")
    print("-" * 72)

    checks = await run_checks(settings, with_db=not args.no_db)
    _print(checks)
    counts = summary(checks)

    print("-" * 72)
    print(f"正常 {counts['ok']} 项 · 注意 {counts['warn']} 项 · 不通 {counts['fail']} 项")

    blocking = [c for c in checks if c.level == "fail"]
    if blocking:
        print("\n先修这几项，否则功能会直接不可用：")
        for c in blocking:
            print(f"  ❌ {c.title}：{c.hint or c.detail}")
        return 1

    if counts["warn"]:
        print("\n能跑，但下面这些会让体验打折扣：")
        for c in checks:
            if c.level == "warn":
                print(f"  ⚠️ {c.title}：{c.hint or c.detail}")
    else:
        print("\n全部通过，可以启动服务了。")
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(_main()))
