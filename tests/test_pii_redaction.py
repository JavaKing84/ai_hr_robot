"""PII 脱敏（G-06）：外部模型请求里不能出现手机号/邮箱/身份证/住址。"""

from __future__ import annotations

import pytest

from client.llm import LLMClient
from config.settings import Settings
from core.pii import contains_pii, redact_pii, redact_pii_with_stats


def test_redact_removes_direct_contact_fields() -> None:
    text = (
        "姓名：张明\n"
        "手机：13800001111\n"
        "邮箱：zhangming@example.com\n"
        "身份证：110101199001011234\n"
        "现居：北京市海淀区中关村大街1号院3号楼\n"
    )
    cleaned = redact_pii(text)

    assert "13800001111" not in cleaned
    assert "zhangming@example.com" not in cleaned
    assert "110101199001011234" not in cleaned
    assert "中关村大街1号" not in cleaned
    assert "[手机号]" in cleaned
    assert "[邮箱]" in cleaned
    assert "[身份证]" in cleaned
    assert "[住址]" in cleaned
    assert not contains_pii(cleaned)


def test_redact_keeps_non_pii_fields_needed_for_screening() -> None:
    text = "姓名：李四\n毕业院校：北京邮电大学\n专业：计算机科学与技术\n技能：Python、Kubernetes"
    cleaned = redact_pii(text)
    # 院校/专业/技能是筛选依据，不能被当成住址或联系方式抹掉。
    assert "北京邮电大学" in cleaned
    assert "计算机科学与技术" in cleaned
    assert "Kubernetes" in cleaned


def test_redact_stats_count_each_type() -> None:
    _, stats = redact_pii_with_stats("13800001111 13900002222 a@b.com")
    assert stats["phone"] == 2
    assert stats["email"] == 1


def _live_settings(**overrides) -> Settings:
    values = dict(
        _env_file=None,
        llm_mode="live",
        openai_api_key="test-key",
        llm_model="openai/gpt-4o-mini",
        llm_providers='[{"name":"p","model":"openai/gpt-4o-mini","api_base":"http://x/v1","api_key":"k"}]',
    )
    values.update(overrides)
    return Settings(**values)


@pytest.mark.asyncio
async def test_llm_client_redacts_before_external_call() -> None:
    client = LLMClient(_live_settings())
    captured: dict[str, str] = {}

    async def fake_call(provider, *, system, user, temperature, max_tokens):
        captured["user"] = user
        return {"candidate_names": []}

    client._call_litellm = fake_call  # type: ignore[method-assign]
    await client.complete_json(system="sys", user="联系 13800001111 或 a@b.com")

    assert "13800001111" not in captured["user"]
    assert "a@b.com" not in captured["user"]


@pytest.mark.asyncio
async def test_local_model_skips_redaction() -> None:
    client = LLMClient(_live_settings(llm_mode="local"))
    captured: dict[str, str] = {}

    async def fake_call(provider, *, system, user, temperature, max_tokens):
        captured["user"] = user
        return {"ok": 1}

    client._call_litellm = fake_call  # type: ignore[method-assign]
    await client.complete_json(system="sys", user="联系 13800001111")

    assert "13800001111" in captured["user"]
