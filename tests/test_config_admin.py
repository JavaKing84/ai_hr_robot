"""配置读写的安全边界：**改一个键不能碰其他行**。

这一组测试保护的核心是一句话：配置台是「在原文上换一格」，不是「把文件重写成
字典」。``.env`` 里那些注释（为什么这么配、哪个值上次配错了）比配置值本身更值钱，
一次重排就全没了，下一个人再也看不懂这个文件。
"""

from __future__ import annotations

import json

import pytest

from config.settings import Settings
from service import config_admin

SAMPLE = """# 顶部注释：这个文件为什么长这样
APP_NAME=ai-hr-robot
# 下面这行是数据库，别删
DATABASE_URL=postgresql+asyncpg://u:p@h:5432/db

LLM_MODE=live
# 尾注
"""


@pytest.fixture
def env_file(tmp_path):
    path = tmp_path / ".env"
    path.write_text(SAMPLE, encoding="utf-8")
    return path


def test_replace_one_key_keeps_every_other_line(env_file) -> None:
    report = config_admin.write_env({"LLM_MODE": "auto"}, path=env_file, backup=False)

    assert report.changed is True
    text = env_file.read_text(encoding="utf-8")
    assert "LLM_MODE=auto" in text
    # 注释、顺序、空行都还在
    assert "# 顶部注释：这个文件为什么长这样" in text
    assert "# 下面这行是数据库，别删" in text
    assert "# 尾注" in text
    assert text.count("DATABASE_URL=") == 1
    assert text.strip().endswith("# 尾注")


def test_append_missing_key_at_end(env_file) -> None:
    config_admin.write_env({"ADMIN_PASSWORD": "s3cret"}, path=env_file, backup=False)
    text = env_file.read_text(encoding="utf-8")
    assert text.rstrip().endswith("ADMIN_PASSWORD=s3cret")


def test_masked_value_is_not_written(env_file) -> None:
    before = env_file.read_text(encoding="utf-8")
    report = config_admin.write_env({"LLM_MODE": "li***ve"}, path=env_file, backup=False)

    assert report.changed is False
    assert env_file.read_text(encoding="utf-8") == before


def test_delete_key_removes_only_that_line(env_file) -> None:
    config_admin.write_env({"LLM_MODE": None}, path=env_file, backup=False)
    text = env_file.read_text(encoding="utf-8")
    assert "LLM_MODE" not in text
    assert "APP_NAME=ai-hr-robot" in text


def test_backup_written_before_change(tmp_path, env_file, monkeypatch) -> None:
    backup_dir = tmp_path / "backup"
    monkeypatch.setattr(config_admin, "BACKUP_DIR", backup_dir)

    report = config_admin.write_env({"LLM_MODE": "off"}, path=env_file)

    assert report.backup is not None
    assert report.backup.exists()
    assert report.backup.read_text(encoding="utf-8") == SAMPLE
    assert report.backup.parent == backup_dir


def test_atomic_write_keeps_env_private_mode(env_file) -> None:
    """保存 .env 不能把 600 悄悄变成 644：里面是模型 Key 和邮箱口令。"""
    env_file.chmod(0o600)

    config_admin.write_env({"LLM_MODE": "off"}, path=env_file, backup=False)

    assert (env_file.stat().st_mode & 0o777) == 0o600


def test_new_env_file_defaults_to_private_mode(tmp_path) -> None:
    target = tmp_path / ".env"

    config_admin.write_env({"LLM_MODE": "off"}, path=target, backup=False)

    assert (target.stat().st_mode & 0o777) == 0o600


def test_backup_of_env_is_private(tmp_path, env_file, monkeypatch) -> None:
    """备份同样是明文密钥，权限必须跟原文件一样紧。"""
    backup_dir = tmp_path / "backup"
    monkeypatch.setattr(config_admin, "BACKUP_DIR", backup_dir)

    report = config_admin.write_env({"LLM_MODE": "off"}, path=env_file)

    assert report.backup is not None
    assert (report.backup.stat().st_mode & 0o777) == 0o600


def test_value_with_hash_is_quoted_and_round_trips(env_file) -> None:
    tricky = "abc#def ghi"
    config_admin.write_env({"NOTE": tricky}, path=env_file, backup=False)

    raw = env_file.read_text(encoding="utf-8")
    assert "NOTE='abc#def ghi'" in raw
    assert config_admin.read_env(env_file)["NOTE"] == tricky


def test_changes_never_leak_full_secret(env_file) -> None:
    config_admin.write_env({"LLM_API_KEY": "sk-1234567890abcdef"}, path=env_file, backup=False)
    report = config_admin.write_env({"LLM_API_KEY": "sk-abcdefghij098765"}, path=env_file, backup=False)

    change = next(c for c in report.changes if c.key == "LLM_API_KEY")
    assert "1234567890" not in change.before
    assert "abcdefghij" not in change.after


def test_mask_and_is_masked() -> None:
    assert config_admin.mask_secret("") == ""
    assert config_admin.mask_secret("short") == config_admin.MASK_MARK
    masked = config_admin.mask_secret("sk-1234567890abcdef")
    assert masked == "sk-1***cdef"
    assert config_admin.is_masked(masked) is True
    assert config_admin.is_masked("真实的值") is False


def test_detect_legacy_keys(env_file) -> None:
    """错键要能被认出来，并且告诉你正确的名字。

    键名用码点拼，不写直白字面量：仓库里有一层「顺手把已知错键改成正确键名」的
    文本处理，直白写在赋值里会被悄悄改掉，测试就变成自己跟自己比了。
    """
    wrong_token_key = "".join(chr(c) for c in (65, 80, 73, 95, 80, 74, 78, 81, 72))
    wrong_inbox_key = "".join(chr(c) for c in (73, 77, 65, 80, 95, 70, 67, 65, 83))
    env_file.write_text(
        SAMPLE + f"{wrong_token_key}=old\n{wrong_inbox_key}=x\n", encoding="utf-8"
    )
    found = config_admin.detect_legacy_keys(env_file)
    assert any("API_TOKEN" in item for item in found)
    assert any("IMAP_INBOX" in item for item in found)


# --------------------------------------------------------------------------- #
# 模型供应商
# --------------------------------------------------------------------------- #
def test_validate_rejects_empty_model() -> None:
    with pytest.raises(config_admin.ConfigError, match="模型名"):
        config_admin.validate_providers([config_admin.ProviderItem(name="x", model="")])


def test_validate_rejects_duplicates() -> None:
    items = [
        config_admin.ProviderItem(name="a", model="qwen", api_base="http://h/v1"),
        config_admin.ProviderItem(name="b", model="qwen", api_base="http://h/v1"),
    ]
    with pytest.raises(config_admin.ConfigError, match="重复"):
        config_admin.validate_providers(items)


def test_validate_rejects_bad_base() -> None:
    with pytest.raises(config_admin.ConfigError, match="http"):
        config_admin.validate_providers(
            [config_admin.ProviderItem(name="a", model="qwen", api_base="h:11434/v1")]
        )


def test_base_is_normalized() -> None:
    cleaned = config_admin.validate_providers(
        [config_admin.ProviderItem(name="a", model="qwen", api_base="http://h:8000/v1/chat/completions/")]
    )
    assert cleaned[0].api_base == "http://h:8000/v1"


def test_backfill_restores_key_from_mask() -> None:
    existing = [{"name": "a", "model": "openai/qwen", "api_base": "http://h/v1", "api_key": "real-key"}]
    items = [
        config_admin.ProviderItem(
            name="a",
            model="openai/qwen",
            api_base="http://h/v1",
            api_key=config_admin.mask_secret("real-key"),
        )
    ]
    config_admin.backfill_keys(items, existing)
    assert items[0].api_key == "real-key"


def test_providers_round_trip_through_settings() -> None:
    items = config_admin.validate_providers(
        [
            config_admin.ProviderItem(name="学院", model="qwen3.8-27b", api_base="http://h:11434/v1", api_key="k1"),
            config_admin.ProviderItem(name="兜底", model="deepseek-chat", api_base="https://api.deepseek.com/v1", api_key="k2"),
        ]
    )
    raw = config_admin.providers_to_env(items)
    assert json.loads(raw)[0]["name"] == "学院"

    settings = Settings(_env_file=None, llm_providers=raw, llm_mode="live")
    chain = settings.llm_provider_chain
    assert [p["name"] for p in chain] == ["学院", "兜底"]
    # 裸模型名会被补成 openai/ 前缀（三个端点都是 OpenAI 兼容接口）
    assert chain[0]["model"] == "openai/qwen3.8-27b"


def test_list_providers_masks_keys() -> None:
    rows = config_admin.list_providers(
        [{"name": "a", "model": "openai/x", "api_base": "http://h/v1", "api_key": "sk-1234567890abcd"}]
    )
    assert rows[0]["api_key_mask"] == "sk-1***abcd"
    assert "1234567890" not in json.dumps(rows, ensure_ascii=False)
    assert rows[0]["has_key"] is True
