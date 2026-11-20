"""LLM 调用前的 PII 脱敏（对应产品文档 G-06）。

简历属于个人信息。规则抽取和筛选打分都会把简历文本拼进提示词发给外部模型，
所以「调用前脱敏」必须发生在**发送边界**（``LLMClient``），而不是散落在各个
调用点——漏掉一处就等于没做。

这里只做确定性的文本替换，不依赖模型：
- 身份证号 → ``[身份证]``
- 邮箱 → ``[邮箱]``
- 手机号 / 座机 → ``[手机号]`` / ``[电话]``
- 住址（省市区 + 街道/路/号）→ ``[住址]``

脱敏后的文本仍然足够做「技能、经验、项目」判断；姓名、学历、院校等
非直接联系方式保留，否则抽取和语义打分都会失真。
"""

from __future__ import annotations

import re
from typing import Pattern

#: 顺序不能乱：身份证里有一串数字，先挡住它，否则会被手机号/座机的规则切碎。
_RULES: tuple[tuple[str, Pattern[str], str], ...] = (
    (
        "id_card",
        re.compile(r"(?<!\d)(?:\d{17}[\dXx]|\d{15})(?!\d)"),
        "[身份证]",
    ),
    (
        "email",
        re.compile(r"[A-Za-z0-9._%+\-]+@[A-Za-z0-9.\-]+\.[A-Za-z]{2,}"),
        "[邮箱]",
    ),
    (
        "phone",
        re.compile(r"(?<!\d)(?:\+?86[\s\-]?)?1[3-9]\d{9}(?!\d)"),
        "[手机号]",
    ),
    (
        "landline",
        re.compile(r"(?<!\d)0\d{2,3}[\s\-]?\d{7,8}(?!\d)"),
        "[电话]",
    ),
    (
        # 中文住址：至少包含「省/市 + 区/县/街道/路/号」中的两级，避免把
        # 「北京邮电大学」这种机构名误判成住址（它没有区/路/号）。
        "address",
        re.compile(
            r"[\u4e00-\u9fa5]{2,12}(?:省|自治区|市)"
            r"(?:[\u4e00-\u9fa5]{2,12}(?:市|区|县|镇|街道))?"
            r"[\u4e00-\u9fa5A-Za-z0-9\-]{0,24}(?:路|街|道|号|小区|大厦|公寓)"
            r"[\u4e00-\u9fa5A-Za-z0-9\-]{0,24}"
        ),
        "[住址]",
    ),
)


def redact_pii_with_stats(text: str) -> tuple[str, dict[str, int]]:
    """脱敏并返回每类命中的次数（日志里只留计数，不留原值）。"""
    if not text:
        return text, {}
    stats: dict[str, int] = {}
    cleaned = text
    for name, pattern, label in _RULES:
        cleaned, count = pattern.subn(label, cleaned)
        if count:
            stats[name] = count
    return cleaned, stats


def redact_pii(text: str) -> str:
    """只返回脱敏后的文本。"""
    return redact_pii_with_stats(text)[0]


def contains_pii(text: str) -> bool:
    """是否仍含有未被脱敏的 PII（测试与告警自检用）。"""
    if not text:
        return False
    return any(pattern.search(text) for _, pattern, _ in _RULES)


__all__ = ["contains_pii", "redact_pii", "redact_pii_with_stats"]
