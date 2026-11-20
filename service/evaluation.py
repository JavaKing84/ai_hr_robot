"""筛选质量评估（对应产品文档 G-09）。

产品文档要求「建 200–500 份有 HR 结论的样本，算 precision / recall，做偏见审计」。
历史数据里没有一份人工标注文件，所以这里不假装有：直接从**已经发生的业务结果**
反推 ground truth：

- **应该进入面试**（actual=True）：主管已给名单、已通知、已改期/放弃、已完成，
  或被 HR 从淘汰里人工捞回（``candidate.reconsidered``）——最后一个尤其重要，
  它正是「系统误杀、人救回来」的样本。
- **不应该进入面试**（actual=False）：最终停在筛选淘汰，且从未被捞回。
- **还没有结论**（不参与计算）：刚收到、刚解析、已分发但主管没回、待复核。

预测值取筛选当时写进 ``score_detail["passed"]`` 的结论，而不是当前状态——
否则「当时淘汰、后来捞回」会被算成预测正确，recall 永远好看。

偏见审计受数据限制：库里没有性别、年龄字段，所以只按学历、部门分组；
这不是「审计过了」，而是「能审的就这些」，报告里会明确写出来。
"""

from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Callable, Iterable, Sequence

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from model.candidate import Candidate, CandidateStatus
from model.event import Event
from model.position import Position

#: 说明「候选人确实被人认可、值得进面试」的状态。
_INTERVIEWED_STATUSES = frozenset(
    {
        CandidateStatus.SUPERVISOR_FEEDBACK,
        CandidateStatus.INTERVIEW_NOTIFIED,
        CandidateStatus.INTERVIEW_PENDING_CONFIRM,
        CandidateStatus.RESCHEDULE_PENDING,
        CandidateStatus.DECLINED,
        CandidateStatus.COMPLETED,
    }
)
#: 还没有人工结论，不能当正/负样本。
_UNLABELED_STATUSES = frozenset(
    {
        CandidateStatus.RECEIVED,
        CandidateStatus.PARSED,
        CandidateStatus.SCREENED_PASSED,
        CandidateStatus.DISPATCHED,
        CandidateStatus.NEEDS_REVIEW,
    }
)


@dataclass
class ScreeningSample:
    candidate_id: int
    name: str
    position_title: str
    department: str
    passed: bool
    actual: bool
    score: float
    threshold: float
    education_level: str = ""
    school: str = ""
    reconsidered: bool = False


@dataclass
class Metrics:
    total: int = 0
    true_positive: int = 0
    false_positive: int = 0
    true_negative: int = 0
    false_negative: int = 0
    precision: float = 0.0
    recall: float = 0.0
    false_positive_rate: float = 0.0
    false_negative_rate: float = 0.0
    note: str = ""
    groups: dict[str, dict[str, Any]] = field(default_factory=dict)

    def as_dict(self) -> dict[str, Any]:
        return {
            "total": self.total,
            "true_positive": self.true_positive,
            "false_positive": self.false_positive,
            "true_negative": self.true_negative,
            "false_negative": self.false_negative,
            "precision": round(self.precision, 4),
            "recall": round(self.recall, 4),
            "false_positive_rate": round(self.false_positive_rate, 4),
            "false_negative_rate": round(self.false_negative_rate, 4),
            "note": self.note,
            "groups": self.groups,
        }


def _ratio(numerator: int, denominator: int) -> float:
    return numerator / denominator if denominator else 0.0


def compute_metrics(
    samples: Sequence[ScreeningSample],
    *,
    group_by: Iterable[tuple[str, Callable[[ScreeningSample], str]]] = (),
) -> Metrics:
    """纯函数：输入样本，输出 precision / recall / 误杀率与分组明细。"""
    metrics = Metrics(total=len(samples))
    for sample in samples:
        if sample.passed and sample.actual:
            metrics.true_positive += 1
        elif sample.passed and not sample.actual:
            metrics.false_positive += 1
        elif not sample.passed and not sample.actual:
            metrics.true_negative += 1
        else:
            metrics.false_negative += 1

    metrics.precision = _ratio(metrics.true_positive, metrics.true_positive + metrics.false_positive)
    metrics.recall = _ratio(metrics.true_positive, metrics.true_positive + metrics.false_negative)
    metrics.false_positive_rate = _ratio(
        metrics.false_positive, metrics.false_positive + metrics.true_negative
    )
    metrics.false_negative_rate = _ratio(
        metrics.false_negative, metrics.false_negative + metrics.true_positive
    )
    if metrics.total == 0:
        metrics.note = "还没有可用样本：需要候选人走到「主管反馈/淘汰且未被捞回」才有 ground truth"
    elif metrics.total < 30:
        metrics.note = f"样本仅 {metrics.total} 条，指标波动很大，仅作趋势参考"
    else:
        metrics.note = "样本量可用于趋势判断；阈值调整前建议人工抽查误杀样本"

    for group_name, key_fn in group_by:
        buckets: dict[str, list[ScreeningSample]] = {}
        for sample in samples:
            buckets.setdefault(str(key_fn(sample) or "未知"), []).append(sample)
        metrics.groups[group_name] = {
            key: {
                **compute_metrics(items).as_dict(),
                "small_sample": len(items) < 5,
            }
            for key, items in sorted(buckets.items())
            if key != "未知" or len(buckets) == 1
        }
    return metrics


async def collect_samples(
    session: AsyncSession, *, limit: int = 2000
) -> list[ScreeningSample]:
    """从库里回放「被评估过的候选人」，只保留有 HR 结论的样本。"""
    candidates = list(
        (
            await session.execute(
                select(Candidate)
                .where(Candidate.deleted_at.is_(None))
                .order_by(Candidate.id.desc())
                .limit(limit)
            )
        ).scalars().all()
    )
    reconsidered: set[int] = set(
        (
            await session.execute(
                select(Event.object_id).where(Event.action == "candidate.reconsidered")
            )
        ).scalars().all()
    )
    positions = {
        position.id: position
        for position in (
            await session.execute(select(Position))
        ).scalars().all()
    }

    samples: list[ScreeningSample] = []
    for candidate in candidates:
        if candidate.status in _UNLABELED_STATUSES:
            continue
        if candidate.status == CandidateStatus.SCREENED_REJECTED and candidate.id in reconsidered:
            actual: bool | None = True
        elif candidate.status in _INTERVIEWED_STATUSES:
            actual = True
        elif candidate.status == CandidateStatus.SCREENED_REJECTED:
            actual = False
        else:
            continue
        if actual is None:
            continue

        detail = candidate.score_detail or {}
        passed = detail.get("passed")
        if passed is None:
            passed = candidate.status != CandidateStatus.SCREENED_REJECTED
        position = positions.get(candidate.position_id or -1)
        samples.append(
            ScreeningSample(
                candidate_id=candidate.id,
                name=candidate.name or "",
                position_title=position.title if position else "",
                department=candidate.department or (position.department if position else ""),
                passed=bool(passed),
                actual=actual,
                score=float(candidate.score or 0),
                threshold=float(detail.get("threshold") or (position.threshold if position else 0)),
                education_level=candidate.education_level or "未知",
                school=candidate.school or "",
                reconsidered=candidate.id in reconsidered,
            )
        )
    return samples


def build_report(samples: Sequence[ScreeningSample]) -> dict[str, Any]:
    """生成可直接落盘/返回接口的报告结构。"""
    metrics = compute_metrics(
        samples,
        group_by=(
            ("education_level", lambda sample: sample.education_level),
            ("department", lambda sample: sample.department),
        ),
    )
    false_negatives = [
        {
            "candidate_id": sample.candidate_id,
            "name": sample.name,
            "position_title": sample.position_title,
            "score": round(sample.score, 1),
            "threshold": sample.threshold,
            "reconsidered": sample.reconsidered,
        }
        for sample in samples
        if (not sample.passed) and sample.actual
    ]
    false_positives = [
        {
            "candidate_id": sample.candidate_id,
            "name": sample.name,
            "position_title": sample.position_title,
            "score": round(sample.score, 1),
            "threshold": sample.threshold,
        }
        for sample in samples
        if sample.passed and not sample.actual
    ]
    return {
        "metrics": metrics.as_dict(),
        "false_negatives": false_negatives,
        "false_positives": false_positives,
        "bias_note": (
            "偏见审计仅覆盖学历与部门：候选人表没有性别/年龄字段，"
            "无法在不新增采集的前提下审计这两项。"
        ),
    }


__all__ = [
    "Metrics",
    "ScreeningSample",
    "build_report",
    "collect_samples",
    "compute_metrics",
]
