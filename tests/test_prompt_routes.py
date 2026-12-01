"""/v1/admin/config/prompts/*：私有文件读写、恢复默认、409、绑定中禁止删除、换绑、预览返回段与审计事件。"""
from __future__ import annotations

from pathlib import Path

import pytest
from starlette.testclient import TestClient

AUTH = {"Authorization": "Bearer t"}
BASE = "/v1/admin/config/prompts"

TEMPLATE = """id: demo
name: 示例
entries:
  - id: shared
    fragment: shared
  - id: main
    role: system
    content: |
      你是 {{node_name}}。
      本轮：{{instruction}}
  - slot: history
  - id: tail
    role: user
    content: 历史后提醒
"""


@pytest.fixture
def client(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import supervisor.auth as auth
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    prompts = tmp_path / "config" / "prompts"
    (prompts / "fragments").mkdir(parents=True)
    (prompts / "demo.example.yaml").write_text(TEMPLATE, encoding="utf-8")
    (prompts / "fragments" / "shared.example.md").write_text("通用规则", encoding="utf-8")
    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    (nodes / "demo.yaml").write_text("id: demo\ntype: ai\nname: Demo\n", encoding="utf-8")
    monkeypatch.setattr(auth, "get_admin_token", lambda: "t")
    state = SupervisorState(
        workspace_root=tmp_path, eventlog=EventLog(tmp_path / "events.jsonl", run_id="r"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / "data" / "config.yaml"))
    with TestClient(app, headers=AUTH) as c:
        c.root = tmp_path  # type: ignore[attr-defined]
        c.state = state  # type: ignore[attr-defined]
        yield c


def _audits(state) -> list[dict]:
    return [e["payload"] for e in state.eventlog.iter_after(0) if e["type"] == "config_changed"]


def test_template_read_private_write_restore_default_and_409(client) -> None:
    root = client.root
    listing = client.get(BASE).json()
    demo = next(p for p in listing["presets"] if p["id"] == "demo")
    assert demo["source"] == "template" and demo["bound_nodes"] == ["demo"] and demo["error"] is None
    assert {"node_id": "demo", "preset": "demo", "explicit": False}.items() <= next(
        b for b in listing["bindings"] if b["node_id"] == "demo").items()

    got = client.get(f"{BASE}/demo").json()
    assert got["raw"] == TEMPLATE and got["preset"]["entries"][1]["id"] == "main"
    data = got["preset"]
    data["entries"][1]["role"] = "user"
    # 旧 revision 与磁盘不一致 → 409，且不写
    assert client.put(f"{BASE}/demo", json={"revision": "stale", "preset": data}).status_code == 409
    r = client.put(f"{BASE}/demo", json={"revision": got["revision"], "preset": data})
    assert r.status_code == 200, r.text
    private = root / "config" / "prompts" / "demo.yaml"
    assert private.is_file() and (root / "config" / "prompts" / "demo.example.yaml").read_text(encoding="utf-8") == TEMPLATE
    after = client.get(f"{BASE}/demo").json()
    assert after["source"] == "private" and after["has_template"] and after["revision"] == r.json()["revision"]
    assert after["preset"]["entries"][1]["role"] == "user"

    # 校验失败（两个 history）→ 422，不写
    bad = dict(data, entries=[*data["entries"], {"slot": "history"}])
    assert client.put(f"{BASE}/demo", json={"revision": after["revision"], "preset": bad}).status_code == 422
    # 恢复默认 = 删私有文件；有模板时即使被绑定也允许
    r = client.delete(f"{BASE}/demo", params={"revision": after["revision"]})
    assert r.status_code == 200 and r.json()["source"] == "template" and not private.exists()
    [put_audit, delete_audit] = _audits(client.state)
    assert put_audit["files"][0]["file"] == "config/prompts/demo.yaml" and put_audit["files"][0]["op"] == "create"
    assert delete_audit["files"][0]["op"] == "delete"


def test_copy_rebind_and_delete_bound_custom(client) -> None:
    root = client.root
    r = client.post(f"{BASE}/demo/copy", json={"new_id": "demo-cat", "name": "猫娘"})
    assert r.status_code == 200, r.text
    assert client.post(f"{BASE}/demo/copy", json={"new_id": "demo-cat"}).status_code == 409
    assert client.post(f"{BASE}/demo/copy", json={"new_id": "targets"}).status_code == 400
    node = next(b for b in client.get(BASE).json()["bindings"] if b["node_id"] == "demo")

    r = client.put("/v1/admin/config/nodes/demo/preset", json={"revision": node["revision"], "preset": "demo-cat"})
    assert r.status_code == 200, r.text
    node_file = root / "config" / "nodes" / "demo.yaml"
    assert node_file.read_text(encoding="utf-8") == "id: demo\npreset: demo-cat\ntype: ai\nname: Demo\n"
    assert client.put("/v1/admin/config/nodes/demo/preset", json={"revision": node["revision"], "preset": "demo"}).status_code == 409

    custom = client.get(f"{BASE}/demo-cat").json()
    assert custom["name"] == "猫娘" and custom["bound_nodes"] == ["demo"] and not custom["has_template"]
    r = client.delete(f"{BASE}/demo-cat", params={"revision": custom["revision"]})
    assert r.status_code == 409 and r.json()["detail"]["bound_nodes"] == ["demo"]

    # 换回缺省绑定 = 删掉 preset 行；之后可删除自定义预设
    node = next(b for b in client.get(BASE).json()["bindings"] if b["node_id"] == "demo")
    assert node["preset"] == "demo-cat" and node["explicit"]
    r = client.put("/v1/admin/config/nodes/demo/preset", json={"revision": node["revision"], "preset": ""})
    assert r.status_code == 200 and node_file.read_text(encoding="utf-8") == "id: demo\ntype: ai\nname: Demo\n"
    assert client.delete(f"{BASE}/demo-cat", params={"revision": custom["revision"]}).status_code == 200
    assert client.get(f"{BASE}/demo-cat").status_code == 404


def test_fragments_write_private_and_refuse_deleting_referenced_without_template(client) -> None:
    root = client.root
    frag = client.get(f"{BASE}/fragments/shared").json()
    assert frag["source"] == "template" and frag["referenced_by"] == ["demo"]
    r = client.put(f"{BASE}/fragments/shared", json={"revision": frag["revision"], "content": "私有规则"})
    assert r.status_code == 200
    assert (root / "config" / "prompts" / "fragments" / "shared.md").read_text(encoding="utf-8") == "私有规则"
    restored = client.delete(f"{BASE}/fragments/shared", params={"revision": r.json()["revision"]})
    assert restored.status_code == 200 and restored.json()["source"] == "template"

    # 新建多级片段并让预设引用它；没有模板时删除被拒绝
    r = client.put(f"{BASE}/fragments/persona/cat", json={"revision": "", "content": "喵"})
    assert r.status_code == 200
    got = client.get(f"{BASE}/demo").json()
    data = got["preset"]
    data["entries"][0]["fragment"] = "persona/cat"
    assert client.put(f"{BASE}/demo", json={"revision": got["revision"], "preset": data}).status_code == 200
    names = {row["name"]: row for row in client.get(f"{BASE}/fragments").json()}
    assert names["persona/cat"]["referenced_by"] == ["demo"] and names["shared"]["referenced_by"] == []
    r = client.delete(f"{BASE}/fragments/persona/cat", params={"revision": names["persona/cat"]["revision"]})
    assert r.status_code == 409 and r.json()["detail"]["referenced_by"] == ["demo"]
    # 引用不存在的片段 → 422
    data["entries"][0]["fragment"] = "nope"
    latest = client.get(f"{BASE}/demo").json()["revision"]
    assert client.put(f"{BASE}/demo", json={"revision": latest, "preset": data}).status_code == 422


def test_plugin_preset_is_read_only_but_copyable(client) -> None:
    row = client.get(f"{BASE}/system.compactor").json()
    assert row["source"] == "plugin" and row["owner"]
    assert client.put(f"{BASE}/system.compactor", json={"revision": row["revision"], "raw": row["raw"]}).status_code == 400
    assert client.post(f"{BASE}/system.compactor/copy", json={"new_id": "my.compactor"}).status_code == 200


def test_targets_list_slot_vocabulary_and_static_sections(client) -> None:
    node = client.get(f"{BASE}/targets").json()["targets"]["node"]
    assert [s["slot"] for s in node["slots"]] == ["history", "section:<name>"]
    assert node["roles"] == ["system", "user", "assistant"]
    assert isinstance(node["sections"], list)


def test_preview_uses_draft_without_writing_and_returns_entry_segments(client) -> None:
    root = client.root
    got = client.get(f"{BASE}/demo").json()
    draft = got["preset"]
    draft["entries"][1]["content"] = "草稿：{{instruction}}"
    r = client.post(f"{BASE}/preview", json={"node_id": "demo", "preset": draft, "fragments": {"shared": "草稿规则"},
                                             "sample_input": "你好"})
    assert r.status_code == 200, r.text
    body = r.json()
    roles = [m["role"] for m in body["messages"]]
    contents = [m["content"] for m in body["messages"]]
    # 缺省合并相邻同角色条目（换行连接）；history 后的条目在本轮输入之后
    assert contents[0] == "草稿规则\n草稿：你好" and contents[-2:] == ["你好", "历史后提醒"]
    assert roles[-1] == "user"
    refs = [(s["kind"], s["ref"].get("entry_id")) for s in body["segments"] if s["message_index"] == 0]
    assert refs == [("fragment", "shared"), ("separator", None), ("preset_entry", "main"), ("turn_input", None)]
    assert all(s["tokens_est"] is not None for s in body["segments"] if s["range"])
    assert body["summary"]["unknown"] == 0 and body["tools"]["included"] is False
    # 预设关掉合并：每个条目各成一条
    r = client.post(f"{BASE}/preview", json={"node_id": "demo", "preset": {**draft, "merge_adjacent_roles": False},
                                             "fragments": {"shared": "草稿规则"}, "sample_input": "你好"})
    assert [m["content"] for m in r.json()["messages"]][:2] == ["草稿规则", "草稿：你好"]
    assert not (root / "config" / "prompts" / "demo.yaml").exists()
    assert _audits(client.state) == []
    # 不存在的节点 / 非法草稿
    assert client.post(f"{BASE}/preview", json={"node_id": "nope"}).status_code == 404
    bad = dict(draft, entries=[e for e in draft["entries"] if e.get("slot") != "history"])
    assert client.post(f"{BASE}/preview", json={"node_id": "demo", "preset": bad}).status_code == 422


def test_preview_with_real_session_reads_history_read_only(client) -> None:
    from engine.conversation_store import ConversationStore, Message

    store_dir = client.root / "data" / "conversations"
    store = ConversationStore(store_dir)
    store.append("s1", Message(id="m1", role="user", content="上一句"))
    store.append("s1", Message(id="m2", role="assistant", content="上一答"))
    before = (store_dir / "s1.jsonl").read_text(encoding="utf-8")
    r = client.post(f"{BASE}/preview", json={"node_id": "demo", "session_id": "s1", "sample_input": "新问题"})
    assert r.status_code == 200, r.text
    body = r.json()
    history = [(m["role"], m["content"]) for m in body["messages"] if m["role"] in ("user", "assistant")][:2]
    assert history == [("user", "上一句"), ("assistant", "上一答")]
    kinds = {s["message_index"]: s["kind"] for s in body["segments"] if s["kind"] == "history"}
    assert len(kinds) == 2
    assert (store_dir / "s1.jsonl").read_text(encoding="utf-8") == before
