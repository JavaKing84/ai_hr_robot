"""配置服务层测试：预演、冲突、白名单、生效凭证、审计。

这些是「保存成功 ≠ 生效」那类事故的护栏，比页面测试更重要——
页面只是把结果画出来，判断都在这里。
"""

from __future__ import annotations

from datetime import datetime, timedelta, timezone
from pathlib import Path

import pytest
from sqlalchemy import select

from config.settings import Settings
from model.config_audit import ConfigAudit
from model.runtime_state import RuntimeState
from service import config_admin, config_service, config_state, config_validate


def _write(path: Path, text: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


@pytest.fixture
def isolated(monkeypatch, tmp_path: Path):
    """把 .env 与 config_path 都指到临时目录，绝不碰真实配置。"""
    env_file = _write(tmp_path / ".env", "LLM_MODE=auto\nOUTBOUND_MAX_RETRY=2\n")
    monkeypatch.setattr(config_admin, "ENV_PATH", env_file)
    monkeypatch.setattr(config_admin, "BACKUP_DIR", tmp_path / "backup")
    config_file = _write(tmp_path / "config" / "positions.yaml", "departments: []\n")
    return env_file, config_file


# --------------------------------------------------------------------------- #
# 白名单
# --------------------------------------------------------------------------- #
def test_filter_updates_drops_unknown_keys() -> None:
    """表单里塞 DATABASE_URL / 任意键，都不能进 .env。"""
    kept = config_service.filter_updates(
        "system", {"OUTBOUND_MAX_RETRY": "3", "DATABASE_URL": "sqlite:///evil", "SECRET": "x"}
    )
    assert kept == {"OUTBOUND_MAX_RETRY": "3"}


def test_unknown_section_rejected() -> None:
    with pytest.raises(config_service.SectionError):
        config_service.filter_updates("../etc/passwd", {"A": "b"})


# --------------------------------------------------------------------------- #
# 预演
# --------------------------------------------------------------------------- #
def test_preview_provider_toggle_affects_real_chain(settings: Settings) -> None:
    """停用一个供应商，预演里必须真的少一项——不是文件字节变了才算变化。"""
    settings.llm_providers = (
        '[{"name":"甲","model":"qwen1","enabled":true,"priority":1},'
        '{"name":"乙","model":"qwen2","enabled":true,"priority":2}]'
    )
    after = (
        '[{"name":"甲","model":"qwen1","enabled":true,"priority":1},'
        '{"name":"乙","model":"qwen2","enabled":false,"priority":2}]'
    )
    changes = config_service.preview("models", {"LLM_PROVIDERS": after}, settings)
    assert any("甲 → 乙" in item or "变为" in item for item in changes)
    assert any("启用" in item and "off" in item for item in changes)


def test_preview_ignores_identical_values(settings: Settings) -> None:
    current = settings.outbound_max_retry
    assert config_service.preview("system", {"OUTBOUND_MAX_RETRY": str(current)}, settings) == []


def test_preview_reports_key_rotation(settings: Settings) -> None:
    settings.llm_providers = '[{"name":"甲","model":"qwen1","api_key":"old-key-123456"}]'
    after = '[{"name":"甲","model":"qwen1","api_key":"new-key-654321"}]'
    changes = config_service.preview("models", {"LLM_PROVIDERS": after}, settings)
    assert any("API Key" in item for item in changes)
    # 预演文案里不能出现密钥本身
    assert all("old-key" not in item and "new-key" not in item for item in changes)


# --------------------------------------------------------------------------- #
# 保存
# --------------------------------------------------------------------------- #
def test_save_writes_env_and_keeps_comment(settings: Settings, isolated) -> None:
    env_file, _ = isolated
    env_file.write_text("# 这段注释必须留下\nLLM_MODE=auto\n", encoding="utf-8")

    outcome = config_service.save(
        "system",
        {"OUTBOUND_MAX_RETRY": "4"},
        reason="测试改动",
        base_rev=config_service.section_rev(settings),
        settings=settings,
    )
    text = env_file.read_text(encoding="utf-8")
    assert "# 这段注释必须留下" in text
    assert "OUTBOUND_MAX_RETRY=4" in text
    assert outcome.changes and outcome.before_rev != outcome.after_rev


def test_save_requires_reason(settings: Settings, isolated) -> None:
    with pytest.raises(config_validate.FieldError):
        config_service.save(
            "system",
            {"OUTBOUND_MAX_RETRY": "4"},
            reason="",
            base_rev=config_service.section_rev(settings),
            settings=settings,
        )


def test_save_rejects_no_change(settings: Settings, isolated) -> None:
    """内容没变就不写，也不记审计——审计里不该有"改了个寂寞"。"""
    with pytest.raises(config_service.SectionError):
        config_service.save(
            "system",
            {"OUTBOUND_MAX_RETRY": str(settings.outbound_max_retry)},
            reason="没有变化",
            base_rev=config_service.section_rev(settings),
            settings=settings,
        )


def test_save_detects_conflict(settings: Settings, isolated) -> None:
    env_file, _ = isolated
    stale = config_service.section_rev(settings)
    env_file.write_text("LLM_MODE=auto\nOUTBOUND_MAX_RETRY=9\n", encoding="utf-8")

    with pytest.raises(config_service.ConflictError) as exc:
        config_service.save(
            "system",
            {"OUTBOUND_MAX_RETRY": "4"},
            reason="基于旧页面提交",
            base_rev=stale,
            settings=settings,
        )
    assert exc.value.expected == stale
    # 冲突时一个字节都不许写
    assert "OUTBOUND_MAX_RETRY=9" in env_file.read_text(encoding="utf-8")


# --------------------------------------------------------------------------- #
# 生效凭证
# --------------------------------------------------------------------------- #
def test_compute_rev_changes_with_file(settings: Settings, isolated) -> None:
    env_file, config_file = isolated
    settings.config_path = config_file
    before = config_state.compute_rev(settings)
    env_file.write_text("LLM_MODE=off\n", encoding="utf-8")
    assert config_state.compute_rev(settings) != before


async def test_record_loaded_then_status_ok(container) -> None:
    await config_state.record_loaded(container)
    status = await config_state.effect_status(container)
    assert status["state"] == "ok"


async def test_status_pending_when_file_newer(container, monkeypatch, tmp_path: Path) -> None:
    """保存了但没重启：磁盘 rev 变了、文件时间比加载时间新 → 待重启。"""
    await config_state.record_loaded(container)
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_MODE=auto\n", encoding="utf-8")
    monkeypatch.setattr(config_admin, "ENV_PATH", env_file)

    status = await config_state.effect_status(container)
    assert status["state"] == "pending"


async def test_status_mismatch_when_loaded_after_file(container, monkeypatch, tmp_path: Path) -> None:
    """重启过却仍不一致 → 加载过程出了问题（例如某个 yaml 被静默跳过）。"""
    env_file = tmp_path / ".env"
    env_file.write_text("LLM_MODE=auto\n", encoding="utf-8")
    monkeypatch.setattr(config_admin, "ENV_PATH", env_file)

    async with container.session_factory() as session:
        row = await session.get(RuntimeState, 1)
        if row is None:
            row = RuntimeState(id=1, active_im_channel="")
            session.add(row)
        row.config_loaded_rev = "deadbeefdeadbeef"
        row.config_loaded_at = datetime.now(timezone.utc).replace(tzinfo=None) + timedelta(seconds=5)
        await session.commit()

    status = await config_state.effect_status(container)
    assert status["state"] == "mismatch"


# --------------------------------------------------------------------------- #
# 审计
# --------------------------------------------------------------------------- #
async def test_write_audit_persists_and_hides_values(container) -> None:
    async with container.session_factory() as session:
        ok = await config_service.write_audit(
            session,
            section="system",
            keys=["OUTBOUND_MAX_RETRY"],
            reason="把重试调到 3",
            before_rev="aaa",
            after_rev="bbb",
            detail="外发失败重试次数：2 → 3",
        )
    assert ok is True

    async with container.session_factory() as session:
        rows = (await session.execute(select(ConfigAudit))).scalars().all()
    assert len(rows) == 1
    assert rows[0].reason == "把重试调到 3"
    assert rows[0].keys == ["OUTBOUND_MAX_RETRY"]


async def test_write_audit_failure_does_not_raise(container, monkeypatch) -> None:
    """审计写不进去时只记日志，不能让"保存成功"变成"保存失败"。"""

    class _Broken:
        def add(self, _item):  # noqa: ANN001
            raise RuntimeError("db down")

        async def commit(self) -> None:
            raise RuntimeError("db down")

        async def rollback(self) -> None:
            return None

    ok = await config_service.write_audit(
        _Broken(), section="system", keys=["A"], reason="测试"
    )
    assert ok is False


# --------------------------------------------------------------------------- #
# rev 的两个口径：.env 与全量
# --------------------------------------------------------------------------- #
def test_section_rev_only_tracks_env(isolated, monkeypatch) -> None:
    """撤销与冲突检测只该盯 .env。

    反例（修复前的行为）：保存完系统参数，顺手改了个部门草稿——全量摘要变了，
    「撤销」被拒，可他明明只是想撤掉刚才那次参数修改。撤销根本不碰草稿文件，
    所以这种拒绝是纯误伤。

    生效凭证（``compute_rev``）必须继续用全量：它的职责是证明进程加载了哪一版配置。
    """
    env_file, config_file = isolated
    # config_path 必须一起指到临时目录：``compute_rev`` 读的是 settings.config_path，
    # 不传就会去读仓库里那份真配置，这个用例就变成"什么都没改"。
    settings = Settings(_env_file=str(env_file), config_path=str(config_file))

    env_rev_before = config_service.section_rev(settings)
    full_rev_before = config_state.compute_rev(settings)
    assert env_rev_before and full_rev_before

    # 改「别的配置文件」：部门草稿 / 岗位 yaml 都算这一类
    config_file.write_text("departments:/n  - name: 技术部\n", encoding="utf-8")

    assert config_service.section_rev(settings) == env_rev_before, ".env 没动，撤销口径就不该变"
    assert config_state.compute_rev(settings) != full_rev_before, "全量摘要要能感知到草稿变了"

    # 改 .env：两个口径都应该变
    env_file.write_text(env_file.read_text(encoding="utf-8") + "OUTBOUND_MAX_RETRY=3\n", encoding="utf-8")
    assert config_service.section_rev(settings) != env_rev_before
