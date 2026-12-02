"""导入酒馆（SillyTavern）预设：engine/prompt_presets_st.py 的映射规则 + POST /v1/admin/config/prompts/import。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

from engine.prompt_presets import parse_preset
from engine.prompt_presets_st import StImportError, convert_st_preset

DATA = Path(__file__).parent / "data" / "sillytavern"
AUTH = {"Authorization": "Bearer t"}
URL = "/v1/admin/config/prompts/import"


def _default() -> dict:
    return json.loads((DATA / "openai-default.json").read_text(encoding="utf-8"))


def _shape(preset: dict) -> list:
    return [e.get("slot") or (e["id"], e.get("depth"), e.get("enabled", True)) for e in preset["entries"]]


def test_default_preset_markers_order_squash_and_macros() -> None:
    r = convert_st_preset(_default(), preset_id="st.default", name="酒馆默认")
    rep = r.report()
    assert "100001" in rep["order_source"]
    assert _shape(r.preset) == [("main", None, True), ("enhanceDefinitions", None, False), ("nsfw", None, True),
                                "history", ("jailbreak", None, True)]
    # 世界书 / 角色卡 / persona / 示例对话：不转换，只列出（100001 那组含 personaDescription）
    assert [m["identifier"] for m in rep["skipped_markers"]] == [
        "worldInfoBefore", "personaDescription", "charDescription", "charPersonality", "scenario",
        "worldInfoAfter", "dialogueExamples"]
    assert r.preset["merge_adjacent_roles"] is False and "默认 false" in rep["merge_note"]
    main = r.preset["entries"][0]
    assert main["role"] == "system" and main["content"].count("{{node_name}}") == 2 and "{{user}}" in main["content"]
    assert {"entry_id": "main", "macro": "{{char}}", "to": "{{node_name}}", "count": 2} in rep["macros_mapped"]
    assert rep["macros_unmapped"] == [{"entry_id": "main", "macro": "{{user}}", "count": 1}]
    assert {"temperature", "top_p", "openai_max_tokens", "new_chat_prompt"} <= set(rep["ignored_fields"])
    assert any("new_chat_prompt" in w for w in rep["warnings"])
    parse_preset(r.preset, preset_id="st.default")  # 通过 A 的预设校验


def _custom() -> dict:
    p = lambda ident, **kw: {"identifier": ident, "name": kw.pop("name", ident), **kw}  # noqa: E731
    return {
        "squash_system_messages": True,
        "temperature": 0.7,
        "prompts": [
            p("main", role="system", content="你是 {{Char}}。{{// 作者注释}}第一行{{newline}}第二行"),
            p("chatHistory", marker=True),
            p("weird", marker=True),
            p("my prompt!", role="narrator", content="回应 {{input}}；{{random::a::b}} {{setvar::x::1}}"),
            p("my_prompt", role="user", content="重名"),
            p("deep_sys", role="system", content="S", injection_position=1, injection_depth=2, injection_order=100),
            p("deep_user_low", role="user", content="U50", injection_position=1, injection_depth=2, injection_order=50),
            p("deep_user", role="user", content="U", injection_position=1, injection_depth=2, injection_order=100),
            p("tail_asst", role="assistant", content="A", injection_position=1, injection_depth=0,
              injection_trigger=["normal"]),
            p("unused", content="不在顺序里"),
        ],
        "prompt_order": [
            {"character_id": 100000, "order": [{"identifier": "main", "enabled": True}]},
            {"character_id": 7, "order": [
                {"identifier": "main", "enabled": True}, {"identifier": "weird", "enabled": True},
                {"identifier": "chatHistory", "enabled": True}, {"identifier": "my prompt!", "enabled": True},
                {"identifier": "my_prompt", "enabled": False}, {"identifier": "deep_sys", "enabled": True},
                {"identifier": "tail_asst", "enabled": True}, {"identifier": "deep_user", "enabled": True},
                {"identifier": "deep_user_low", "enabled": True}, {"identifier": "ghost", "enabled": True},
            ]},
        ],
    }


def test_depth_injection_ids_roles_and_unmapped_macros() -> None:
    r = convert_st_preset(_custom(), preset_id="st.custom")
    rep = r.report()
    # 没有 100001：取最长的一组并提醒
    assert "character_id 7" in rep["order_source"] and any("100001" in w for w in rep["warnings"])
    # 绝对位置 → history 后带 depth；同深度 order 小的先、user 先于 system（与酒馆时间顺序一致）
    assert _shape(r.preset) == [("main", None, True), "history", ("my_prompt", None, True), ("my_prompt_2", None, False),
                                ("deep_user_low", 2, True), ("deep_user", 2, True), ("deep_sys", 2, True),
                                ("tail_asst", 0, True)]
    entries = {e.get("id"): e for e in r.preset["entries"]}
    assert entries["main"]["content"] == "你是 {{node_name}}。第一行\n第二行"
    assert entries["my_prompt"]["role"] == "system" and entries["my_prompt"]["name"] == "my prompt!"
    assert entries["my_prompt"]["content"] == "回应 {{instruction}}；{{random::a::b}} {{setvar::x::1}}"
    assert {m["macro"] for m in rep["macros_unmapped"]} == {"{{random::a::b}}", "{{setvar::x::1}}"}
    assert {m["macro"] for m in rep["macros_mapped"]} == {"{{Char}}", "{{// 作者注释}}", "{{newline}}", "{{input}}"}
    assert [m["identifier"] for m in rep["skipped_markers"]] == ["weird"]
    assert r.preset["merge_adjacent_roles"] is True
    text = "\n".join(rep["warnings"] + rep["notes"])
    for needle in ("role 'narrator'", "ghost", "injection_trigger", "unused", "'my prompt!' → 'my_prompt'"):
        assert needle in text, needle
    parse_preset(r.preset, preset_id="st.custom")


def test_flat_order_export_wrapper_and_plugin_target_slots() -> None:
    flat = {"data": {"prompts": [{"identifier": "main", "content": "x"},
                                 {"identifier": "post", "content": "y", "injection_position": 1, "injection_depth": 1},
                                 {"identifier": "chatHistory", "marker": True}],
                     "prompt_order": [{"identifier": "main", "enabled": True}, {"identifier": "chatHistory", "enabled": True},
                                      {"identifier": "post", "enabled": True}]}, "version": 1}
    slots = [{"slot": "s.a", "parts": [{"key": "p", "default": "frag/a"}]}, {"slot": "s.b", "parts": []}]
    r = convert_st_preset(flat, preset_id="x", target="demo.t", target_slots=slots)
    assert r.order_source == "旧格式平铺的 prompt_order" and "Prompt Manager 导出文件" in r.notes[0]
    assert r.preset["target"] == "demo.t"
    assert r.preset["entries"] == [{"id": "main", "name": "main", "role": "system", "content": "x"},
                                   {"slot": "s.a", "fragments": {"p": "frag/a"}}, {"slot": "s.b"},
                                   {"id": "post", "name": "post", "role": "system", "content": "y"}]
    assert any("没有聊天记录" in w for w in r.warnings)
    with pytest.raises(StImportError):
        convert_st_preset({"temperature": 1}, preset_id="x")


# ----- 接口 -----

@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import supervisor.auth as auth
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    (tmp_path / "config" / "prompts" / "fragments").mkdir(parents=True)
    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    (nodes / "demo.yaml").write_text("id: demo\ntype: ai\nname: Demo\n", encoding="utf-8")
    monkeypatch.setattr(auth, "get_admin_token", lambda: "t")
    state = SupervisorState(workspace_root=tmp_path, eventlog=EventLog(tmp_path / "events.jsonl", run_id="r"),
                            policy=PolicyEngine(workspace_root=tmp_path))
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / "data" / "config.yaml"))
    with TestClient(app, headers=AUTH) as c:
        c.root = tmp_path  # type: ignore[attr-defined]
        c.state = state  # type: ignore[attr-defined]
        yield c


def _audits(state) -> list[dict]:
    return [e["payload"] for e in state.eventlog.iter_after(0) if e["type"] == "config_changed"]


def test_import_dry_run_save_bind_and_409(client) -> None:
    root, private = client.root, client.root / "config" / "prompts" / "st.default.yaml"
    body = {"source": json.dumps(_default()), "preset_id": "st.default", "name": "酒馆默认"}
    dry = client.post(URL, json=body)
    assert dry.status_code == 200, dry.text
    got = dry.json()
    assert got["ok"] and got["error"] is None and not got["exists"] and got["preset"]["entries"][3] == {"slot": "history"}
    assert yaml.safe_load(got["raw"]) == got["preset"] and len(got["report"]["skipped_markers"]) == 7
    assert not private.exists() and _audits(client.state) == []

    node_rev = next(b for b in client.get("/v1/admin/config/prompts").json()["bindings"] if b["node_id"] == "demo")["revision"]
    # 换绑 revision 过期：409，且预设也不写
    stale = client.post(URL, json={**body, "dry_run": False, "bind": {"node_id": "demo", "revision": "stale"}})
    assert stale.status_code == 409 and not private.exists()
    saved = client.post(URL, json={**body, "dry_run": False, "bind": {"node_id": "demo", "revision": node_rev}})
    assert saved.status_code == 200, saved.text
    assert saved.json()["bound"]["preset"] == "st.default" and private.read_text(encoding="utf-8") == got["raw"]
    assert "preset: st.default" in (root / "config" / "nodes" / "demo.yaml").read_text(encoding="utf-8")
    changed = [f["file"] for a in _audits(client.state) for f in a["files"]]
    assert "config/prompts/st.default.yaml" in changed and "config/nodes/demo.yaml" in changed

    again = client.post(URL, json=body).json()
    assert again["exists"] and not again["ok"]
    assert client.post(URL, json={**body, "dry_run": False}).status_code == 409


def test_import_reports_validation_failure_and_bad_input(client) -> None:
    bad = {"prompts": [{"identifier": "main", "content": ["不是字符串"]}, {"identifier": "chatHistory", "marker": True}],
           "prompt_order": [{"identifier": "main", "enabled": True}, {"identifier": "chatHistory", "enabled": True}]}
    body = {"source": bad, "preset_id": "st.bad"}
    dry = client.post(URL, json=body).json()
    assert not dry["ok"] and "content 必须是字符串" in dry["error"]
    r = client.post(URL, json={**body, "dry_run": False})
    assert r.status_code == 422 and not (client.root / "config" / "prompts" / "st.bad.yaml").exists()
    assert client.post(URL, json={"source": "{not json", "preset_id": "x"}).status_code == 422
    assert client.post(URL, json={"source": {"temperature": 1}, "preset_id": "x"}).status_code == 422
    assert client.post(URL, json={"source": bad, "preset_id": "import"}).status_code == 400
    assert client.post(URL, json={"source": bad, "preset_id": "x", "target": "nope"}).status_code == 400
