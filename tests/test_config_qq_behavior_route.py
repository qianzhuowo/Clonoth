"""GET/PUT /v1/config/qq-behavior: writes only the qq: block, one audited change, 422 writes nothing."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

HEADERS = {"Authorization": "Bearer t"}


@pytest.fixture
def app_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import supervisor.auth as auth
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    monkeypatch.setattr(auth, "get_admin_token", lambda: "t")
    state = SupervisorState(
        workspace_root=tmp_path, eventlog=EventLog(tmp_path / "events.jsonl", run_id="r"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    cs = ConfigStore(path=tmp_path / "data" / "config.yaml")
    return create_app(state=state, process_manager=None, config_store=cs), state, cs.path


def _changes(state) -> list[dict]:
    return [e for e in state.eventlog.iter_after(0) if e["type"] == "config_changed"]


def test_put_writes_qq_block_and_audits_once(app_state) -> None:
    app, state, path = app_state
    before = yaml.safe_load(path.read_text(encoding="utf-8"))
    with TestClient(app) as client:
        assert client.get("/v1/config/qq-behavior", headers=HEADERS).json()["debounce"]["private_seconds"] == 0.0
        r = client.put("/v1/config/qq-behavior", headers=HEADERS, json={"debounce": {"private_seconds": 3}})
        assert r.status_code == 200, r.text
        assert r.json()["debounce"]["private_seconds"] == 3.0
        assert r.json()["chunk_chars"] == 4300
    after = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert after["qq"]["debounce"]["private_seconds"] == 3.0
    assert {k: v for k, v in after.items() if k != "qq"} == before
    [event] = _changes(state)
    changes = {c["key"]: c for c in event["payload"]["files"][0]["changes"]}
    assert changes["qq.debounce.private_seconds"]["new"] == 3.0


def test_invalid_put_is_422_without_write_or_event(app_state) -> None:
    app, state, path = app_state
    before = path.read_bytes()
    with TestClient(app) as client:
        r = client.put("/v1/config/qq-behavior", headers=HEADERS, json={"debounce": {"private_seconds": 99}})
    assert r.status_code == 422
    assert "debounce.private_seconds" in r.text
    assert path.read_bytes() == before
    assert _changes(state) == []
