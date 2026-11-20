"""筛选评估（G-09）：precision / recall / 误杀率计算。"""

from __future__ import annotations

from service.evaluation import ScreeningSample, compute_metrics


def _sample(*, passed: bool, actual: bool, education: str = "本科", department: str = "技术部",
            name: str = "") -> ScreeningSample:
    return ScreeningSample(
        candidate_id=1,
        name=name,
        position_title="后端",
        department=department,
        passed=passed,
        actual=actual,
        score=80.0,
        threshold=60.0,
        education_level=education,
    )


def test_metrics_confusion_matrix_and_rates() -> None:
    samples = [
        _sample(passed=True, actual=True),   # TP
        _sample(passed=True, actual=True),   # TP
        _sample(passed=True, actual=False),  # FP
        _sample(passed=False, actual=False), # TN
        _sample(passed=False, actual=False), # TN
        _sample(passed=False, actual=True),  # FN（误杀）
    ]
    metrics = compute_metrics(samples)
    assert (metrics.true_positive, metrics.false_positive) == (2, 1)
    assert (metrics.true_negative, metrics.false_negative) == (2, 1)
    assert metrics.precision == 2 / 3
    assert metrics.recall == 2 / 3
    assert metrics.false_negative_rate == 1 / 3
    assert metrics.false_positive_rate == 1 / 3


def test_empty_sample_is_explicitly_noted() -> None:
    metrics = compute_metrics([])
    assert metrics.total == 0
    assert "还没有可用样本" in metrics.note


def test_group_metrics_flag_small_samples() -> None:
    samples = [
        _sample(passed=True, actual=True, education="本科"),
        _sample(passed=False, actual=True, education="硕士"),
        _sample(passed=True, actual=False, education="本科"),
        _sample(passed=True, actual=True, education="本科"),
        _sample(passed=True, actual=True, education="本科"),
        _sample(passed=False, actual=False, education="本科"),
    ]
    metrics = compute_metrics(
        samples, group_by=(("education_level", lambda s: s.education_level),)
    )
    groups = metrics.groups["education_level"]
    assert groups["本科"]["small_sample"] is False
    assert groups["硕士"]["small_sample"] is True
    assert groups["硕士"]["recall"] == 0.0
