"""同义词匹配：只放宽「比较」，不动简历字段。

设计依据见 ``docs/quality/open_id绑定与筛选误杀_问题与方案_20261114.md`` 第 269-271 行：
抽取要忠实、匹配要宽松。让大模型在抽取阶段补同义词，会让 ``candidate.skills``
出现简历上没有的词，污染下游判断和给主管看的证据链。

这些用例分成两类：
- 「该命中」：缩写、简称、中英混写、全角写法
- 「不许命中」：简称嵌在别的实体名里（东北大学含「北大」、华中大含「中大」）
"""

from __future__ import annotations

import pytest

from model.candidate import Candidate
from schema.config import ScreeningConfig
from service.normalize import AliasConflict, AliasIndex, load_alias_index, normalize_text
from service.screening import _check_operator, evaluate


@pytest.fixture()
def index() -> AliasIndex:
    return load_alias_index("config/aliases.yaml")


def _weighted(field: str, operator: str, value, weight: int = 100) -> ScreeningConfig:
    return ScreeningConfig.model_validate(
        {
            "threshold": 60,
            "hard_conditions": [],
            "weighted": [
                {"field": field, "operator": operator, "weight": weight, "value": value}
            ],
        }
    )


def _candidate(**fields) -> dict:
    base = {
        "education_level": "本科",
        "school": "",
        "major": "",
        "years_experience": 3,
        "skills": [],
        "project_highlights": "",
    }
    base.update(fields)
    return base


# --------------------------------------------------------------- 字符级归一


def test_fullwidth_and_case_are_normalized() -> None:
    """全角字母、大小写不同，应该算同一个词。"""
    config = _weighted("skills", "contains_any", ["Java", "Python"])
    result = evaluate(_candidate(skills=["ＪＡＶＡ", "python"]), config)
    assert result.score == pytest.approx(100.0)


def test_chinese_parentheses_do_not_break_match() -> None:
    config = _weighted("skills", "contains_any", ["Spring"])
    result = evaluate(_candidate(skills=["Spring（Spring Boot）"]), config)
    assert result.score == pytest.approx(100.0)


# ------------------------------------------------------------- 该命中的同义词


def test_school_abbreviation_matches_whitelist(index: AliasIndex) -> None:
    """简历写「北邮」，岗位白名单写「北京邮电大学」——该算命中。"""
    matched, ratio, hits, _ = _check_operator(
        "any_of", "北邮", ["清华大学", "北京大学", "北京邮电大学"], "school", index=index
    )
    assert matched is True
    assert ratio == 1.0
    assert hits == ["北京邮电大学"]


def test_skill_acronym_matches_full_name(index: AliasIndex) -> None:
    """NLP 与「自然语言处理」是同一个技能。"""
    matched, _, hits, _ = _check_operator(
        "contains_any", ["NLP", "LLM"], ["自然语言处理", "大语言模型"], "skills", index=index
    )
    assert matched is True
    assert hits == ["自然语言处理", "大语言模型"]


def test_kubernetes_alias(index: AliasIndex) -> None:
    matched, _, _, _ = _check_operator(
        "contains_any", ["K8s", "Docker"], ["Kubernetes", "Docker"], "skills", index=index
    )
    assert matched is True


def test_english_short_alias_needs_word_boundary(index: AliasIndex) -> None:
    """短英文缩写会嵌在普通单词里，必须卡边界。

    JS ⊂ JSON、CS ⊂ CSS、ML ⊂ HTML——不卡边界的话，前端写 CSS 的人会被算成
    「计算机专业」，写 HTML 的人会被算成「机器学习」。
    """
    assert _check_operator("contains_any", ["JS"], ["JavaScript"], "skills", index=index)[0] is True
    assert _check_operator("contains_any", ["CSS3"], ["JavaScript"], "skills", index=index)[0] is False
    assert _check_operator("contains_any", ["JSON"], ["JavaScript"], "skills", index=index)[0] is False
    assert _check_operator("contains_any", ["CSS3"], ["CS"], "major", index=index)[0] is False
    assert _check_operator("contains_any", ["HTML5"], ["ML"], "skills", index=index)[0] is False


def test_short_ascii_alias_still_matches_standalone(index: AliasIndex) -> None:
    """卡边界不是不认：独立写的 JS / CS 仍要命中。"""
    assert _check_operator("contains_any", ["JS", "Python"], ["JavaScript"], "skills", index=index)[0] is True
    assert _check_operator("contains_any", ["CS 硕士"], ["CS"], "major", index=index)[0] is True


def test_seo_is_not_a_synonym_for_advertising(index: AliasIndex) -> None:
    """SEO 和「投放」是两个技能。合成一个会让只懂 SEO 的人白拿投放的分。"""
    matched, _, _, _ = _check_operator(
        "contains_any", ["SEO 优化"], ["投放"], "skills", index=index
    )
    assert matched is False


# ----------------------------------------------------------- 不许误命中的同义词


def test_northeastern_university_is_not_peking(index: AliasIndex) -> None:
    """「东北大学」里含「北大」两字，但它是东北大学，不是北京大学。"""
    matched, _, _, _ = _check_operator(
        "any_of", "东北大学", ["北京大学", "清华大学"], "school", index=index
    )
    assert matched is False


def test_huazhong_university_is_not_sun_yat_sen(index: AliasIndex) -> None:
    """「华中科技大学」的简称「华中大」里含「中大」，不能算中山大学。"""
    matched, _, _, _ = _check_operator(
        "any_of", "华中科技大学", ["中山大学", "武汉大学"], "school", index=index
    )
    assert matched is False


def test_peking_abbreviation_at_word_start_still_matches(index: AliasIndex) -> None:
    """卡边界不等于不认简称：独立出现的「北大」仍要命中。"""
    assert (
        _check_operator("any_of", "北大 计算机", ["北京大学"], "school", index=index)[0] is True
    )


# --------------------------------------------------------- 清单内同义项不重复计分


def test_synonym_entries_in_list_count_once(index: AliasIndex) -> None:
    """清单里同时写了「NLP」和「自然语言处理」，那是**一个**要求。

    不合并的话，一个人写 NLP 会同时命中两项，比例虚高；合并后 2 项里命中 2 项仍是满分，
    但只写了一项的人不会被错误地打成 1/2 以下。
    """
    keywords = ["NLP", "自然语言处理", "PyTorch"]
    _, ratio_hit, _, _ = _check_operator(
        "contains_any", ["自然语言处理"], keywords, "skills", index=index
    )
    # 只写「自然语言处理」：合并后清单是 [自然语言处理, PyTorch]，命中 1/2
    assert ratio_hit == pytest.approx(0.5)

    # 不启用别名时清单 3 项，同一份简历命中 1/3
    _, ratio_off, _, _ = _check_operator(
        "contains_any", ["自然语言处理"], keywords, "skills", index=AliasIndex()
    )
    assert ratio_off == pytest.approx(1 / 3)


# ------------------------------------------------------------- 关闭时行为不变


def test_empty_index_keeps_old_behaviour() -> None:
    """没有别名表（文件缺失/未配置）时，匹配逻辑与引入本功能前一致。"""
    config = _weighted("skills", "contains_any", ["Python", "FastAPI", "Docker"])
    result = evaluate(_candidate(skills=["Python", "Java"]), config)
    # 命中 1/3，不给任何同义扩展
    assert result.score == pytest.approx(100 / 3, abs=0.01)


def test_missing_alias_file_returns_empty_index(tmp_path) -> None:
    index = load_alias_index(tmp_path / "not-exists.yaml")
    assert index.is_empty is True
    assert index.canonical("北邮") == "北邮"
    assert index.variants("NLP") == ("nlp",)


# --------------------------------------------------------------- 配置错误要早报


def test_duplicate_alias_raises() -> None:
    """同一个别名挂到两个规范名下，「这个人算哪个专业」就说不清了。"""
    with pytest.raises(AliasConflict):
        AliasIndex(groups={"北京大学": ["北大"], "北京大专": ["北大"]})


def test_alias_conflict_is_reported_when_loading(tmp_path) -> None:
    bad = tmp_path / "aliases.yaml"
    bad.write_text(
        "schools:\n  北京大学: [北大]\n  北京大专: [北大]\n", encoding="utf-8"
    )
    with pytest.raises(AliasConflict):
        load_alias_index(bad)


# ----------------------------------------------------- 证据链：不动候选人字段


def test_candidate_fields_are_not_rewritten(index: AliasIndex) -> None:
    """同义扩展只发生在比较时；给主管看的简历证据必须还是原话。"""
    candidate = Candidate(
        name="测试",
        email="a@b.com",
        phone="13800000000",
        school="北邮",
        major="计算机科学与技术",
        skills=["NLP"],
    )
    config = _weighted("skills", "contains_any", ["自然语言处理"])
    evaluate(candidate, config)
    assert candidate.school == "北邮"
    assert candidate.skills == ["NLP"]


def test_normalize_does_not_change_short_text() -> None:
    assert normalize_text("  NLP  ") == "nlp"
