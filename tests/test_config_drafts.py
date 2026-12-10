"""业务配置草稿：只覆盖「主管」，其余一个字不动。

这一组守住的核心是配置台最容易做错的一件事——**改一个主管，把别的都改没了**。
``config/departments.d`` 是「页面能碰的唯一一块」，所以它必须满足：

1. 同名部门只替换 supervisor，岗位列表、部门名、历史归属全部保留；
2. 新部门才整份追加；
3. 程序生成的草稿要能被清理（部门改名后不能凭空多出一个部门）；
4. 人手写的草稿一律不动（没带标记的文件）。
"""

from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from config.settings import Settings
from service import config_admin
from service.config_admin import ConfigError, SupervisorDraft

FIXTURE = Path(__file__).parent / "fixtures" / "positions.test.yaml"


@pytest.fixture
def config_copy(tmp_path: Path) -> Path:
    """把测试用业务配置复制到临时目录，草稿也写在旁边，绝不污染仓库。"""
    target = tmp_path / "positions.yaml"
    shutil.copyfile(FIXTURE, target)
    return target


def _load(config_path: Path) -> object:
    settings = Settings(config_path=config_path)
    return settings.load_company_config()


def _supervisor_of(config: object, name: str) -> object:
    for department in config.departments:  # type: ignore[attr-defined]
        if department.name == name:
            return department.supervisor
    raise AssertionError(f"没有部门 {name}")


def test_supervisor_override_keeps_positions(config_copy: Path) -> None:
    """改主管不能把部门下的岗位弄丢——这是「保存成功但没人收简历」的根因。"""
    draft_dir = config_admin.default_draft_dir(config_copy)
    config_admin.write_department_drafts(
        {"技术部": SupervisorDraft(name="李四", title="李总", email="lisi@x.com")},
        draft_dir=draft_dir,
        known_departments=["技术部", "产品部", "市场部"],
    )

    config = _load(config_copy)
    tech = next(d for d in config.departments if d.name == "技术部")  # type: ignore[attr-defined]
    assert tech.supervisor.name == "李四"
    assert tech.supervisor.title == "李总"
    assert tech.supervisor.email == "lisi@x.com"
    # 岗位一个都不能少，code 也要原样
    assert {p.code for p in tech.positions} == {
        "backend_senior",
        "algorithm_engineer",
        "python_developer",
    }
    # 别的部门不受影响
    assert _supervisor_of(config, "产品部").name == "李娜"  # type: ignore[attr-defined]


def test_draft_only_overrides_supervisor_when_empty_positions(config_copy: Path) -> None:
    """草稿里没写岗位，也不能把岗位「覆盖成空」。"""
    draft_dir = config_admin.default_draft_dir(config_copy)
    path = draft_dir / "manual.yaml"
    draft_dir.mkdir(parents=True, exist_ok=True)
    path.write_text(
        yaml.safe_dump(
            {"name": "市场部", "supervisor": {"name": "王五", "title": "王总"}},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    config = _load(config_copy)
    market = next(d for d in config.departments if d.name == "市场部")  # type: ignore[attr-defined]
    assert market.supervisor.name == "王五"
    assert [p.code for p in market.positions] == ["marketing_specialist"]


def test_new_department_is_appended(config_copy: Path) -> None:
    """草稿里出现主配置没有的部门 = 新增，整份追加。"""
    draft_dir = config_admin.default_draft_dir(config_copy)
    draft_dir.mkdir(parents=True, exist_ok=True)
    (draft_dir / "finance.yaml").write_text(
        yaml.safe_dump(
            {"name": "财务部", "supervisor": {"name": "赵六", "title": "赵总"}},
            allow_unicode=True,
        ),
        encoding="utf-8",
    )

    config = _load(config_copy)
    names = [d.name for d in config.departments]  # type: ignore[attr-defined]
    assert names[-1] == "财务部"
    assert _supervisor_of(config, "财务部").name == "赵六"  # type: ignore[attr-defined]


def test_stale_managed_draft_is_pruned(config_copy: Path) -> None:
    """部门改名后，旧草稿要清掉，否则会凭空多出一个旧部门。"""
    draft_dir = config_admin.default_draft_dir(config_copy)
    config_admin.write_department_drafts(
        {"技术部": SupervisorDraft(name="李四")},
        draft_dir=draft_dir,
        known_departments=["技术部", "产品部", "市场部"],
    )
    assert list(draft_dir.glob("*.yaml")), "先确认草稿真的写下去了"

    # 第二次保存时，技术部已经不在列表里（比如改名成「研发部」）
    config_admin.write_department_drafts(
        {"研发部": SupervisorDraft(name="李四")},
        draft_dir=draft_dir,
        known_departments=["研发部", "产品部", "市场部"],
    )
    loaded = _load(config_copy)
    names = [d.name for d in loaded.departments]  # type: ignore[attr-defined]
    assert "研发部" in names
    # 主配置里的技术部还在（改名要人手动做），但草稿不能重复添加同一个部门
    assert names.count("技术部") == 1


def test_handwritten_draft_is_never_deleted(config_copy: Path) -> None:
    """清理只认标记：人手写的文件即使部门对不上也要留着。"""
    draft_dir = config_admin.default_draft_dir(config_copy)
    draft_dir.mkdir(parents=True, exist_ok=True)
    handmade = draft_dir / "handmade.yaml"
    handmade.write_text(
        yaml.safe_dump({"name": "旧部门", "supervisor": {"name": "手写"}}, allow_unicode=True),
        encoding="utf-8",
    )

    config_admin.write_department_drafts(
        {"技术部": SupervisorDraft(name="李四")},
        draft_dir=draft_dir,
        known_departments=["技术部", "产品部", "市场部"],
    )
    assert handmade.exists(), "没有 managed-by 标记的文件不该被清理"


@pytest.mark.parametrize(
    ("draft", "keyword"),
    [
        (SupervisorDraft(name=""), "姓名"),
        (SupervisorDraft(name="张三", email="not-an-email"), "邮箱"),
        (SupervisorDraft(name="张三", feishu_open_id="12345"), "ou_"),
    ],
)
def test_validation_rejects_obvious_mistakes(draft: SupervisorDraft, keyword: str) -> None:
    with pytest.raises(ConfigError) as exc:
        config_admin.validate_supervisor(draft, department="技术部")
    assert keyword in str(exc.value)


def test_empty_email_and_open_id_are_allowed() -> None:
    """留空是合法状态：主管可以晚点自己认领，邮箱也可以不要。"""
    cleaned = config_admin.validate_supervisor(
        SupervisorDraft(name="张三", email="", feishu_open_id=""), department="技术部"
    )
    assert cleaned.name == "张三"
    assert cleaned.email == ""
    assert cleaned.feishu_open_id == ""


def test_draft_file_has_managed_marker(config_copy: Path) -> None:
    draft_dir = config_admin.default_draft_dir(config_copy)
    files = config_admin.write_department_drafts(
        {"技术部": SupervisorDraft(name="李四")}, draft_dir=draft_dir
    )
    text = files[0].read_text(encoding="utf-8")
    assert text.startswith(config_admin.MANAGED_MARK)
    assert "positions.yaml" in text
