"""完成路由抛异常后，同一 worker 重交可重新路由且不重复输出（R4）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import pytest

from supervisor.types import TaskKind, TaskStatus


def _state(tmp_path: Path):
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    return SupervisorState(
        workspace_root=tmp_path, eventlog=EventLog(tmp_path / "events.jsonl", run_id="r"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )


def _finish(text: str = "你好") -> dict[str, Any]:
    return {"action": "finish", "node_id": "n", "result": {"text": text}}


def _outbound(state: Any, sid: str) -> list[dict[str, Any]]:
    return [e for e in state.eventlog.list_events(session_id=sid) if e.get("type") == "outbound_message"]


@pytest.fixture
def setup(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    state = _state(tmp_path)
    sid = state.get_or_create_session(channel="test", conversation_key="test:reroute")
    with state._lock:
        task = state._create_task_locked(
            session_id=sid, session_generation=state._current_session_generation_locked(sid) or 1,
            kind=TaskKind.node, node_id="n", input_data={"instruction": "hi"},
        )
    calls = {"n": 0}
    original = type(state)._maybe_trigger_turn_summary_locked

    def flaky(self, t):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("route boom after outbound")
        return original(self, t)

    monkeypatch.setattr(type(state), "_maybe_trigger_turn_summary_locked", flaky)
    return state, sid, task, calls


def test_same_worker_resubmit_reroutes_without_duplicate_output(setup) -> None:
    state, sid, task, calls = setup
    with pytest.raises(RuntimeError):
        state.complete_task(task_id=task.task_id, worker_id="w1", result=_finish())
    assert task.status == TaskStatus.completed
    assert len(_outbound(state, sid)) == 1

    again = state.complete_task(task_id=task.task_id, worker_id="w1", result=_finish())
    assert again is task
    assert len(_outbound(state, sid)) == 1
    assert "_route_pending" not in task.input
    # 路由已完成后再交一次只是返回终态，不再路由。
    assert state.complete_task(task_id=task.task_id, worker_id="w1", result=_finish()) is task
    assert calls["n"] == 2


def test_route_failure_before_output_is_delivered_on_resubmit(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    state = _state(tmp_path)
    sid = state.get_or_create_session(channel="test", conversation_key="test:reroute2")
    with state._lock:
        task = state._create_task_locked(
            session_id=sid, session_generation=state._current_session_generation_locked(sid) or 1,
            kind=TaskKind.node, node_id="n", input_data={"instruction": "hi"},
        )
    original = type(state).append_outbound_message
    calls = {"n": 0}

    def flaky(self, **kwargs):
        calls["n"] += 1
        if calls["n"] == 1:
            raise RuntimeError("route boom before outbound")
        return original(self, **kwargs)

    monkeypatch.setattr(type(state), "append_outbound_message", flaky)
    with pytest.raises(RuntimeError):
        state.complete_task(task_id=task.task_id, worker_id="w1", result=_finish())
    assert not _outbound(state, sid)
    state.complete_task(task_id=task.task_id, worker_id="w1", result=_finish())
    assert len(_outbound(state, sid)) == 1


def test_other_worker_cannot_resubmit_pending_route(setup) -> None:
    state, sid, task, _ = setup
    with pytest.raises(RuntimeError):
        state.complete_task(task_id=task.task_id, worker_id="w1", result=_finish())
    assert state.complete_task(task_id=task.task_id, worker_id="w2", result=_finish("x")) is None
    assert len(_outbound(state, sid)) == 1
