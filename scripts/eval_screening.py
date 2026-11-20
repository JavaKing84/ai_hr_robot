"""筛选质量评估报告（G-09）：用已有业务结论算 precision / recall / 误杀样本。

只读：不解析、不发信、不改任何候选人状态。样本来自「已经发生的结果」，
定义见 ``service/evaluation.py`` 顶部说明。

用法::

    .venv/Scripts/python.exe scripts/eval_screening.py
    .venv/Scripts/python.exe scripts/eval_screening.py --limit 500 --out var/eval.json
"""

from __future__ import annotations

import argparse
import asyncio
import json
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))

from core.deps import build_container, set_container  # noqa: E402
from service.evaluation import build_report, collect_samples  # noqa: E402


def _print_markdown(report: dict) -> None:
    metrics = report["metrics"]
    print("# 筛选质量评估\n")
    print(f"- 样本数：{metrics['total']}")
    print(f"- Precision（放进来的人里真的该面的比例）：{metrics['precision']:.1%}")
    print(f"- Recall（该面的人里被放行的比例）：{metrics['recall']:.1%}")
    print(f"- 误杀率（该面却被淘汰）：{metrics['false_negative_rate']:.1%}")
    print(f"- 误放率（不该面却被放行）：{metrics['false_positive_rate']:.1%}")
    print(f"- 说明：{metrics['note']}\n")

    print("## 误杀样本（该面却被淘汰）\n")
    if not report["false_negatives"]:
        print("（无）")
    for item in report["false_negatives"]:
        flag = "（HR 已人工捞回）" if item.get("reconsidered") else ""
        print(
            f"- #{item['candidate_id']} {item['name']} / {item['position_title']}"
            f" / 分数 {item['score']} / 阈值 {item['threshold']}{flag}"
        )

    print("\n## 误放样本（不该面却被放行）\n")
    if not report["false_positives"]:
        print("（无）")
    for item in report["false_positives"]:
        print(
            f"- #{item['candidate_id']} {item['name']} / {item['position_title']}"
            f" / 分数 {item['score']} / 阈值 {item['threshold']}"
        )

    print(f"\n> {report['bias_note']}")


async def run(limit: int, out: str) -> int:
    container = set_container(build_container())
    try:
        async with container.session_factory() as session:
            samples = await collect_samples(session, limit=limit)
            report = build_report(samples)
    finally:
        await container.aclose()

    _print_markdown(report)
    if out:
        path = Path(out)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(json.dumps(report, ensure_ascii=False, indent=2), encoding="utf-8")
        print(f"\n报告已写入：{path}")
    return 0


def main() -> int:
    parser = argparse.ArgumentParser(description="筛选质量评估（只读）")
    parser.add_argument("--limit", type=int, default=2000, help="最多回放多少位候选人")
    parser.add_argument("--out", default="", help="把 JSON 报告写到这个路径")
    args = parser.parse_args()
    return asyncio.run(run(args.limit, args.out))


if __name__ == "__main__":
    sys.exit(main())
