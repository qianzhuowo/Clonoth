"""scripts/migrate_prompts_to_presets.py 的绘图规划一步：旧私有提示词 → 片段，settings 去掉 layout / content_template，
并自检迁移前后的规划请求逐条一致。"""
from __future__ import annotations

import shutil
from pathlib import Path

import pytest
import yaml

from engine.faces.prompts import declared_target
from scripts import migrate_prompts_to_presets as mig

REPO = Path(__file__).resolve().parents[1]
OLD = Path("tools/drawtools/prompts/novelai")
NEW = Path("config/prompts/fragments/novelai")


@pytest.fixture(autouse=True)
def _no_leaked_target():
    had = declared_target("draw.planner") is not None
    yield
    if not had and declared_target("draw.planner") is not None:
        from engine.faces import prompts as face

        face._TARGETS.pop("draw.planner", None)


def _workspace(tmp_path: Path, planner: dict) -> Path:
    shutil.copytree(REPO / NEW, tmp_path / NEW)
    shutil.copy(REPO / "config/prompts/draw.novelai_planner.example.yaml",
                tmp_path / "config/prompts/draw.novelai_planner.example.yaml")
    (tmp_path / OLD).mkdir(parents=True)
    (tmp_path / OLD / "top-system.md").write_text("MY-OPENING\n", encoding="utf-8")
    (tmp_path / OLD / "tag-guide.example.md").write_bytes((REPO / NEW / "tag-guide.example.md").read_bytes())
    (tmp_path / "tools/drawtools/settings.yaml").write_text(
        yaml.safe_dump({"planner": planner, "api": {"api_key": ""}}, sort_keys=False, allow_unicode=True), encoding="utf-8")
    return tmp_path


def test_draw_prompts_move_to_fragments_and_selfcheck(tmp_path: Path):
    tpl = "<c>{{characterInfo}}|{{drawRequest}}</c>"
    root = _workspace(tmp_path, {"layout": None, "content_template": tpl, "max_plan_images": 3})
    plan = mig.build_plan(root)
    assert plan.errors == []
    assert any("draw.novelai_planner" in line and "逐条一致" in line for line in plan.checked)
    mig.apply(plan)
    assert (root / NEW / "top-system.md").read_text(encoding="utf-8") == "MY-OPENING\n"
    assert (root / NEW / "content.md").read_text(encoding="utf-8") == tpl
    assert not (root / "tools/drawtools/prompts").exists()  # 旧私有文件与残留模板都删掉，空目录一并删
    settings = yaml.safe_load((root / "tools/drawtools/settings.yaml").read_text(encoding="utf-8"))
    assert settings["planner"] == {"max_plan_images": 3} and settings["api"] == {"api_key": ""}
    again = mig.build_plan(root)
    assert again.errors == [] and not again.writes and not again.removes


def test_custom_layout_messages_need_manual_rebuild(tmp_path: Path):
    layout = {"version": 2, "blocks": [{"id": "opening"}, {"id": "msg-1", "role": "user", "content": "提醒"}]}
    root = _workspace(tmp_path, {"layout": layout})
    plan = mig.build_plan(root)
    assert any("自定义消息" in e for e in plan.errors)


def test_conflicting_existing_fragment_is_not_overwritten(tmp_path: Path):
    root = _workspace(tmp_path, {})
    (root / NEW / "top-system.md").write_text("OTHER", encoding="utf-8")
    plan = mig.build_plan(root)
    assert any("目标已存在且内容不同" in e for e in plan.errors)
