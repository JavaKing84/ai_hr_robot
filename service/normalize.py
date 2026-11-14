"""匹配层文本归一化与同义词扩展。

为什么单独一层
--------------
抽取要忠实、匹配要宽松（见 ``docs/quality/open_id绑定与筛选误杀_问题与方案_20261114.md``
第 269-271 行）。让大模型在抽取阶段顺手补同义词，会让 ``candidate.skills`` 里出现
简历原文没有的词，污染下游判断和给主管看的证据链。所以同义扩展只能发生在**比较时**。

本模块只读配置、不改 ``Candidate`` 上的任何字段。三道工序：

1. :func:`normalize_text` —— 字符级归一（全角转半角、大小写、括号、空白）。
   解决 ``Ｊａｖａ`` / ``Java（Spring）`` 这类**写法差异**。
2. :class:`AliasIndex` —— 别名 ↔ 规范名。解决**真正的同义词**
   （北邮 ↔ 北京邮电大学、NLP ↔ 自然语言处理）。
3. :func:`canonical_value` —— 把单个字段值归一成规范名，供匹配用。

中文别名的误命中
----------------
``北大`` 是 ``北京大学的`` 别名，但 ``东北大学`` 里也含「北大」两字。
纯 ``substring`` 判断会把东北大学判成北大，误杀变误放。所以短别名（中文 ≤ 2 字）
额外要求**词边界**：只能出现在字符串开头/结尾，或前后是分隔符。
"""

from __future__ import annotations

import re
import unicodedata
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Iterable, Mapping

import yaml

__all__ = [
    "AliasConflict",
    "AliasIndex",
    "canonical_value",
    "load_alias_index",
    "normalize_text",
]

# 分隔符：出现这些字符即认为词的边界到了。中英文标点、空白、常见连接符都算。
_BOUNDARY_CHARS = frozenset(
    " \t\r\n,，、;；:：|/\\·・()（）[]【】{}<>《》\"'“”‘’-—_+&~!！?？.。"
)

#: 需要卡词边界的组。院校/机构简称会嵌在别的实体名里——「东北大学」含「北大」、
#: 「华中大」含「中大」，宽松匹配会把不相干的人算成名校毕业。其余组（技能、专业、
#: 项目词）是普通词汇，宽松匹配才是想要的：「主导订单服务重构」里的「重构」两侧
#: 是「务」和「，」，卡边界反而会把正确的命中丢掉。
_STRICT_GROUPS = frozenset({"schools", "universities", "companies"})


class AliasConflict(ValueError):
    """同一个别名被挂到两个不同规范名下——配置写错了，早报早改。"""


def normalize_text(text: Any) -> str:
    """字符级归一化。

    - 全角转半角（NFKC，``Ｊａｖａ`` → ``Java``、``（）`` → ``()``）
    - 大小写统一
    - 各种空白（含不换行空格）压成单个空格并去掉首尾
    """
    if text is None:
        return ""
    value = unicodedata.normalize("NFKC", str(text))
    value = value.casefold()
    value = re.sub(r"\s+", " ", value)
    return value.strip()


def _has_boundary(haystack: str, start: int, end: int) -> bool:
    """判断 ``haystack[start:end]`` 两侧是否为词边界。"""
    if start > 0 and haystack[start - 1] not in _BOUNDARY_CHARS:
        return False
    if end < len(haystack) and haystack[end] not in _BOUNDARY_CHARS:
        return False
    return True


def _find(haystack: str, needle: str, *, require_boundary: bool) -> bool:
    """在 haystack 里找 needle，可选要求词边界。"""
    if not needle:
        return False
    if not require_boundary:
        return needle in haystack
    start = haystack.find(needle)
    while start != -1:
        if _has_boundary(haystack, start, start + len(needle)):
            return True
        start = haystack.find(needle, start + 1)
    return False


@dataclass(frozen=True)
class _Alias:
    """一条别名记录：canonical 是规范名，form 是它的某种写法。"""

    form: str  # 已 normalize
    canonical: str  # 已 normalize
    require_boundary: bool


@dataclass
class AliasIndex:
    """别名 → 规范名的双向索引。

    ``groups`` 形态：``{"北京邮电大学": ["北邮", "BUPT"], ...}``。
    规范名自身也算自己的一个写法，所以 ``groups`` 里可以只写别名。

    ``strict_forms`` 里的写法要求词边界才命中，用于院校这类会嵌在别的实体名里的简称。
    """

    groups: Mapping[str, Iterable[str]] = field(default_factory=dict)
    strict_forms: frozenset[str] = frozenset()
    _aliases: tuple[_Alias, ...] = field(default=(), init=False, repr=False)
    _variants: dict[str, tuple[str, ...]] = field(default_factory=dict, init=False, repr=False)
    _exact: dict[str, str] = field(default_factory=dict, init=False, repr=False)

    def __post_init__(self) -> None:
        aliases: list[_Alias] = []
        variants: dict[str, tuple[str, ...]] = {}
        exact: dict[str, str] = {}
        conflicts: list[str] = []
        strict = frozenset(normalize_text(form) for form in (self.strict_forms or ()))

        for raw_canonical, raw_forms in (self.groups or {}).items():
            canonical = normalize_text(raw_canonical)
            if not canonical:
                continue
            forms = [canonical]
            for raw in raw_forms or ():
                form = normalize_text(raw)
                if form:
                    forms.append(form)
            # 去重但保序：规范名放最前，别名按配置顺序
            ordered = list(dict.fromkeys(forms))
            variants[canonical] = tuple(ordered)

            for form in ordered:
                previous = exact.get(form)
                if previous is not None and previous != canonical:
                    conflicts.append(f"{form}：{previous} ↔ {canonical}")
                    continue
                exact[form] = canonical
                # 卡边界的两种情形：
                #   1) 院校类简称会嵌在别的实体名里（东北大学含「北大」）
                #   2) 3 个字母以内的英文缩写会嵌在普通单词里（CS ⊂ CSS、JS ⊂ JSON、ML ⊂ HTML）
                # 其余普通词汇不卡——中文句子没有空格，「主导服务重构」里的「重构」两侧是
                # 「务」和「，」，卡边界反而会把正确的命中丢掉。
                need_boundary = form in strict or (form.isascii() and len(form) <= 3)
                aliases.append(
                    _Alias(form=form, canonical=canonical, require_boundary=need_boundary)
                )

        if conflicts:
            raise AliasConflict(
                "别名重复挂在多个规范名下：" + "；".join(sorted(set(conflicts)))
            )

        # 长的先试，避免「北京大学」被「北大」抢先匹配
        aliases.sort(key=lambda item: len(item.form), reverse=True)
        object.__setattr__(self, "_aliases", tuple(aliases))
        object.__setattr__(self, "_variants", variants)
        object.__setattr__(self, "_exact", exact)

    # ---------------------------------------------------------------- 查询

    @property
    def is_empty(self) -> bool:
        return not self._aliases

    def canonical(self, value: Any) -> str:
        """整值归一：值（规范化后）恰好是某个写法 → 返回规范名，否则原样返回。"""
        normalized = normalize_text(value)
        return self._exact.get(normalized, normalized)

    def variants(self, keyword: Any) -> tuple[str, ...]:
        """关键词的所有等价写法。没配别名时只返回它自己。"""
        normalized = normalize_text(keyword)
        if not normalized:
            return ()
        canonical = self._exact.get(normalized, normalized)
        return self._variants.get(canonical, (canonical,))

    def matches(self, haystack: str, keyword: Any) -> bool:
        """haystack（已归一）里是否出现 keyword 的任一写法。"""
        for form in self.variants(keyword):
            if _find(haystack, form, require_boundary=self._needs_boundary(form)):
                return True
        return False

    def _needs_boundary(self, form: str) -> bool:
        for alias in self._aliases:
            if alias.form == form:
                return alias.require_boundary
        # 没登记的写法（比如临时拼出来的）：按普通词汇处理，不卡边界
        return False


def canonical_value(index: AliasIndex, value: Any) -> str:
    """把字段值归一成规范名，用于拼 haystack。"""
    if index.is_empty:
        return normalize_text(value)
    return index.canonical(value)


def load_alias_index(path: str | Path | None) -> AliasIndex:
    """从 yaml 加载别名表。文件不存在 / 为空 / 格式不认识 → 返回空索引（行为不变）。"""
    if not path:
        return AliasIndex()
    candidate = Path(path)
    if not candidate.exists():
        return AliasIndex()
    try:
        raw = yaml.safe_load(candidate.read_text(encoding="utf-8")) or {}
    except (OSError, yaml.YAMLError):
        return AliasIndex()
    if not isinstance(raw, dict):
        return AliasIndex()

    # 允许顶层分组（schools / majors / skills ...），把各组合并成一张扁平表。
    # 分组只是为了人好读，匹配时不分字段——「NLP」出现在 skills 还是 project 里都该认。
    # 例外是院校组：简称会嵌在别的校名里（东北大学含「北大」），要卡词边界。
    groups: dict[str, Iterable[str]] = {}
    strict_forms: set[str] = set()
    for group_name, value in raw.items():
        if not isinstance(value, dict):
            continue
        strict = str(group_name).strip().lower() in _STRICT_GROUPS
        for canonical, aliases in value.items():
            if isinstance(aliases, str):
                forms: Iterable[str] = [aliases]
            elif isinstance(aliases, (list, tuple)):
                forms = [str(item) for item in aliases if str(item).strip()]
            else:
                forms = []
            merged = list(forms)
            groups.setdefault(str(canonical), [])
            existing = list(groups[str(canonical)])
            groups[str(canonical)] = list(dict.fromkeys([*existing, *merged]))
            if strict:
                # 规范名与别名都要卡——「北京大学」本身也可能被当成子串截出来
                strict_forms.add(normalize_text(canonical))
                strict_forms.update(normalize_text(item) for item in forms)
    return AliasIndex(groups=groups, strict_forms=frozenset(strict_forms))
