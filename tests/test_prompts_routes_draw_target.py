"""supervisor 提示词路由对插件 target（draw.planner）的处理：绑定校验、占位符检查、预览走插件拼装入口。"""
from __future__ import annotations

import shutil
from pathlib import Path
from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from engine.faces.prompts import PluginPromptsFace
from plugins.draw.planner.preset import TARGET, TARGET_SPEC
from supervisor.routes.prompts import router

REPO = Path(__file__).resolve().parents[1]
PRESET = "draw.novelai_planner"
BASE = "/v1/admin/config"


@pytest.fixture
def client(tmp_path: Path):
    from plugins.draw.agent.texts import preview_messages

    dispose = PluginPromptsFace().register_target(TARGET, TARGET_SPEC, preview=preview_messages)
    for rel in ("config/nodes/draw.novelai_planner.yaml", "config/nodes/qq.orchestrator.yaml",
                "config/prompts/draw.novelai_planner.example.yaml", "tools/drawtools/settings.example.yaml"):
        (tmp_path / rel).parent.mkdir(parents=True, exist_ok=True)
        shutil.copy(REPO / rel, tmp_path / rel)
    shutil.copytree(REPO / "config/prompts/fragments/novelai", tmp_path / "config/prompts/fragments/novelai")
    app = FastAPI()
    app.state.state = SimpleNamespace(workspace_root=tmp_path)
    app.include_router(router)
    try:
        yield TestClient(app), tmp_path
    finally:
        dispose()


def test_targets_and_bindings_expose_plugin_target(client):
    c, _root = client
    targets = c.get(f"{BASE}/prompts/targets").json()["targets"]
    assert targets[TARGET]["slots"][0]["parts"][0]["key"] == "opening"
    assert targets[TARGET]["sections"] == [] and "node" in targets
    row = next(r for r in c.get(f"{BASE}/prompts").json()["presets"] if r["id"] == PRESET)
    assert row["target"] == TARGET and row["error"] is None


def test_node_preset_binding_checks_target(client):
    c, root = client
    text = (root / "config/nodes/qq.orchestrator.yaml").read_text(encoding="utf-8")
    from engine.prompt_presets import revision_of

    resp = c.put(f"{BASE}/nodes/qq.orchestrator/preset", json={"preset": PRESET, "revision": revision_of(text)})
    assert resp.status_code == 422 and TARGET in resp.text


def test_content_fragment_placeholders_enforced(client):
    c, root = client
    src = c.get(f"{BASE}/prompts/fragments/novelai/content").json()
    bad = c.put(f"{BASE}/prompts/fragments/novelai/content", json={"content": "只有 {{drawRequest}}",
                                                                     "revision": src["revision"]})
    assert bad.status_code == 422 and "{{characterInfo}}" in str(bad.json())
    assert not (root / "config/prompts/fragments/novelai/content.md").exists()
    ok = c.put(f"{BASE}/prompts/fragments/novelai/content",
               json={"content": "A {{characterInfo}} B {{drawRequest}}", "revision": src["revision"]})
    assert ok.status_code == 200


def test_preview_uses_plugin_assembly_with_drafts(client):
    c, _root = client
    body = {"node_id": PRESET, "sample_input": "画一张海边日落",
            "fragments": {"novelai/top-system": "DRAFT-OPENING"}}
    data = c.post(f"{BASE}/prompts/preview", json=body).json()
    roles = [m["role"] for m in data["messages"]]
    assert roles[:3] == ["system", "user", "assistant"] and roles[-1] == "tool"
    assert data["messages"][0]["content"].startswith("DRAFT-OPENING")
    assert "画一张海边日落" in data["messages"][3]["content"]
    assert any(s.get("ref", {}).get("fragment") == "novelai/top-system" for s in data["segments"])
    # 草稿里缺占位符：预览照常出，但给出警告
    body["fragments"]["novelai/content"] = "没有占位符"
    warnings = c.post(f"{BASE}/prompts/preview", json=body).json()["warnings"]
    assert any("{{drawRequest}}" in w for w in warnings)
