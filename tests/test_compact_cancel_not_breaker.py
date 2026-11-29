"""An engine shutdown (compactor result ``cancelled``) is not a compaction failure."""
from __future__ import annotations

from datetime import datetime, timezone

import pytest

import engine.compact as compact


@pytest.mark.parametrize("action, counted", [("cancelled", False), ("failed", True)])
def test_cancelled_compactor_is_not_counted_by_breaker(tmp_path, action, counted):
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState
    from supervisor.types import Task, TaskKind, TaskStatus

    state = SupervisorState(
        workspace_root=tmp_path,
        eventlog=EventLog(tmp_path / "events.jsonl", run_id="compact-cancel"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    sid = state.get_or_create_session(channel="test", conversation_key="test:compact-cancel")
    now = datetime.now(timezone.utc)
    caller = Task(task_id="caller", session_id=sid, kind=TaskKind.node, node_id="entry",
                  status=TaskStatus.suspended, created_at=now, updated_at=now,
                  input={"_compact_target_session_id": sid})
    compactor = Task(task_id="compactor", session_id=sid, kind=TaskKind.node, node_id="system.compactor",
                     status=TaskStatus.completed, created_at=now, updated_at=now,
                     caller_task_id="caller", result={"action": action})
    state.tasks.update({"caller": caller, "compactor": compactor})

    for _ in range(compact._MAX_CONSECUTIVE_FAILURES):
        caller.status = TaskStatus.suspended
        state._apply_compact_result_locked(compactor)
        assert caller.status == TaskStatus.pending

    assert compact.is_compact_circuit_open(sid) is counted
    notices = [e for e in state.eventlog.list_events(session_id=sid) if e.get("type") == "system_notice"]
    assert bool(notices) is counted
