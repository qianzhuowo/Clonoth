"""配置变更审计：clonoth_fs 写入口登记 + 中间件按请求汇总为一条 config_changed。"""
from __future__ import annotations

import json
from pathlib import Path

import pytest
from fastapi import FastAPI
from starlette.testclient import TestClient

import clonoth_fs
from supervisor.config_audit import EVENT_TYPE, ConfigAuditMiddleware, key_changes, list_changes
from supervisor.eventlog import EventLog

# 运行时拼出，避免提交前密钥扫描把测试数据当成真密钥
SECRET = "-".join(["sk", "test", "0123456789abcdefghijklmnop"])


class _FakeWebAuth:
    available = True
    setup_completed = True

    def verify_jwt(self, token: str):
        return {"sub": "alice"} if token == "jwt-alice" else None


@pytest.fixture
def app_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import supervisor.auth as auth
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    monkeypatch.setattr(auth, "get_admin_token", lambda: "t")
    monkeypatch.setattr(auth, "get_web_auth", lambda: _FakeWebAuth())
    state = SupervisorState(
        workspace_root=tmp_path, eventlog=EventLog(tmp_path / "events.jsonl", run_id="r"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    cs = ConfigStore(path=tmp_path / "data" / "config.yaml")
    app = create_app(state=state, process_manager=None, config_store=cs)
    return app, state


def _changes(state) -> list[dict]:
    return [e for e in state.eventlog.iter_after(0) if e["type"] == "config_changed"]


def test_channel_change_records_actor_and_masks_key(app_state) -> None:
    app, state = app_state
    jwt = {"Authorization": "Bearer jwt-alice"}
    with TestClient(app) as client:
        r = client.put("/v1/config/channels/main", headers=jwt,
                       json={"type": "openai", "model": "m1", "api_key": SECRET})
        assert r.status_code == 200, r.text
        r = client.put("/v1/config/channels/main", headers=jwt, json={"model": "m2", "api_key": SECRET + "x"})
        assert r.status_code == 200, r.text
    events = _changes(state)
    assert len(events) == 2
    payload = events[-1]["payload"]
    assert payload["actor"] == "web:alice"
    assert payload["method"] == "PUT" and payload["path"] == "/v1/config/channels/main"
    [entry] = payload["files"]
    assert entry["file"] == "data/config.yaml" and entry["op"] == "update"
    changes = {c["key"]: c for c in entry["changes"]}
    assert changes["channels[main].api_key"] == {"key": "channels[main].api_key", "secret": True}
    assert changes["channels[main].model"]["old"] == "m1" and changes["channels[main].model"]["new"] == "m2"
    assert SECRET not in json.dumps([e["payload"] for e in events])


def test_failed_request_and_unauthenticated_produce_no_event(app_state) -> None:
    app, state = app_state
    with TestClient(app) as client:
        assert client.put("/v1/config/channels/main", headers={"Authorization": "Bearer t"},
                          json={"type": "nope"}).status_code == 400
        assert client.put("/v1/admin/config/config/raw", json={"content": "a: 1\n"}).status_code == 401
    assert _changes(state) == []


def test_node_delete_records_op_delete_and_token_actor(app_state, tmp_path: Path) -> None:
    app, state = app_state
    node = tmp_path / "config" / "nodes" / "x.yaml"
    node.parent.mkdir(parents=True)
    node.write_text("id: x\ntype: ai\n", encoding="utf-8")
    with TestClient(app) as client:
        assert client.delete("/v1/admin/config/nodes/x?token=t").status_code == 200
    [evt] = _changes(state)
    assert evt["payload"]["actor"] == "token"
    assert evt["payload"]["files"] == [{"file": "config/nodes/x.yaml", "op": "delete"}]


def test_one_request_many_files_is_one_event_and_no_scope_no_event(tmp_path: Path, monkeypatch) -> None:
    import supervisor.auth as auth

    monkeypatch.setattr(auth, "get_admin_token", lambda: "t")
    monkeypatch.setattr(auth, "get_web_auth", lambda: None)
    eventlog = EventLog(tmp_path / "events.jsonl", run_id="r")
    app = FastAPI()

    @app.post("/v1/admin/config/both")
    def both() -> dict:
        clonoth_fs.atomic_write_yaml(tmp_path / "a.yaml", {"k": 1})
        clonoth_fs.atomic_write_yaml(tmp_path / "a.yaml", {"k": 2})  # 同一文件多次写只算一处
        clonoth_fs.atomic_write_text(tmp_path / "tool.py", "x = 1\ny = 2\n")
        return {}

    app.add_middleware(ConfigAuditMiddleware, eventlog=eventlog, workspace_root=tmp_path)
    clonoth_fs.atomic_write_yaml(tmp_path / "outside.yaml", {"k": 1})  # 无 scope
    with TestClient(app) as client:
        assert client.post("/v1/admin/config/both?token=t").status_code == 200
    events = [e for e in eventlog.iter_after(0) if e["type"] == "config_changed"]
    assert len(events) == 1
    files = {f["file"]: f for f in events[0]["payload"]["files"]}
    assert set(files) == {"a.yaml", "tool.py"}
    assert files["a.yaml"]["op"] == "create" and files["a.yaml"]["changes"] == [{"key": "k", "op": "add", "new": 2}]
    assert files["tool.py"]["lines_added"] == 2 and len(files["tool.py"]["sha12"]) == 12


def test_secret_values_masked_under_plain_keys() -> None:
    changes, total = key_changes(
        {"a": {"b": {"c": {"d": {"api_key": "plain"}}}}, "url": "x"},
        {"a": {"b": {"c": {"d": {"api_key": SECRET}}}}, "url": SECRET, "max_tokens": 5},
    )
    text = json.dumps(changes)
    assert SECRET not in text and "plain" not in text
    assert {c["key"] for c in changes} == {"a.b.c.d", "url", "max_tokens"}
    assert next(c for c in changes if c["key"] == "max_tokens") == {"key": "max_tokens", "op": "add", "new": 5}
    assert total == 3


def test_list_changes_pages_to_oldest_file_and_reports_end(tmp_path: Path, monkeypatch) -> None:
    """只有还有未扫描的更早历史时才给续读游标；读到最旧文件头为 None（不再误报截断）。"""
    path = tmp_path / "events.jsonl"
    log = EventLog(path, run_id="r")
    old = log.append(session_id="__system__", component="supervisor", type_=EVENT_TYPE,
                     payload={"actor": "token", "method": "PUT", "path": "/v1/config/x", "files": []})["seq"]
    for _ in range(30):
        log.append(session_id="s", component="t", type_="x", payload={"pad": "p" * 500})
    path.rename(tmp_path / "events.jsonl.2")
    for _ in range(30):
        log.append(session_id="s", component="t", type_="x", payload={"pad": "p" * 500})
    log = EventLog(path, run_id="r2")
    log._events = log._events[-3:]
    page = list_changes(log, limit=50, before_seq=None)  # 默认预算一次读完
    assert [i["seq"] for i in page["items"]] == [old] and page["next_before_seq"] is None
    monkeypatch.setattr(log, "iter_before", lambda before_seq=None: EventLog.iter_before(log, before_seq, max_bytes=6000))
    found, cursor, pages = [], None, 0
    while True:
        page = list_changes(log, limit=50, before_seq=cursor)
        found += [item["seq"] for item in page["items"]]
        pages += 1
        if (cursor := page["next_before_seq"]) is None:
            break
    assert found == [old] and pages > 2
