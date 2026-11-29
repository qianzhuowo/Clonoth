"""全局 WS /v1/ws 按 last_seq 补发：先补发再实时、无重无漏；历史不可得发 stream_gap 并关闭 4010。"""
from __future__ import annotations

import time
from pathlib import Path

import pytest
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect


@pytest.fixture
def app_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import supervisor.auth as auth
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    monkeypatch.setattr(auth, "get_admin_token", lambda: "t")
    monkeypatch.setattr(auth, "get_web_auth", lambda: None)
    state = SupervisorState(
        workspace_root=tmp_path, eventlog=EventLog(tmp_path / "events.jsonl", run_id="r"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / "config.yaml"))
    return app, state


def _append(state, n: int = 1) -> None:
    for _ in range(n):
        state.eventlog.append(session_id="s", component="t", type_="x", payload={})


def _wait_subscribed(state) -> None:
    deadline = time.monotonic() + 5
    while not state.eventlog._global_subscribers:
        assert time.monotonic() < deadline
        time.sleep(0.01)


def test_last_seq_zero_receives_live_only(app_state) -> None:
    app, state = app_state
    base = state.eventlog.latest_seq
    _append(state, 3)
    with TestClient(app) as client, client.websocket_connect("/v1/ws?token=t") as ws:
        ws.send_json({"last_seq": 0})
        _wait_subscribed(state)
        _append(state)
        evt = ws.receive_json()
    assert evt["seq"] == base + 4 and "replayed" not in evt


def test_replay_then_live_without_duplicates(app_state, monkeypatch: pytest.MonkeyPatch) -> None:
    app, state = app_state
    _append(state, 5)
    base = state.eventlog.latest_seq
    original = type(state.eventlog).iter_after

    def racing_iter_after(self, after_seq, **kwargs):
        # 订阅之后、读取历史之前插入一条：它既在历史快照里也在实时队列里。
        _append(state)
        yield from original(self, after_seq, **kwargs)

    monkeypatch.setattr(type(state.eventlog), "iter_after", racing_iter_after)
    with TestClient(app) as client, client.websocket_connect("/v1/ws?token=t") as ws:
        ws.send_json({"last_seq": base - 2})
        replayed = [ws.receive_json() for _ in range(3)]
        _append(state)
        live = ws.receive_json()
    assert [(e["seq"], e.get("replayed")) for e in replayed] == [
        (base - 1, True), (base, True), (base + 1, True),
    ]
    assert live["seq"] == base + 2 and "replayed" not in live


def test_history_gap_sends_stream_gap_and_closes(app_state) -> None:
    app, state = app_state
    _append(state, 2)
    latest = state.eventlog.latest_seq
    with TestClient(app) as client, client.websocket_connect("/v1/ws?token=t") as ws:
        ws.send_json({"last_seq": latest + 10})
        gap = ws.receive_json()
        with pytest.raises(WebSocketDisconnect) as exc:
            ws.receive_json()
    assert gap == {"type": "stream_gap", "reason": "history_expired", "earliest_seq": latest + 1, "latest_seq": latest}
    assert exc.value.code == 4010
