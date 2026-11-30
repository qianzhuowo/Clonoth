"""会话入口节点只有一条校验规则：switch_node、/v1/inbound 外部指定入口、定时任务都用它。"""
from __future__ import annotations

from pathlib import Path
from types import SimpleNamespace

import pytest

from supervisor.config_store import ConfigStore
from supervisor.eventlog import EventLog
from supervisor.policy import PolicyEngine
from supervisor.scheduler import SchedulerThread
from supervisor.state import SupervisorState

REPO = Path(__file__).resolve().parents[1]


@pytest.mark.parametrize("node_id", [
    "qq.orchestrator",               # QQ 群聊/私聊的入口（生产绝大多数入站）
    "bootstrap.shell_orchestrator",  # 默认入口
    "draw.novelai_planner",          # QQ 画图直达命令；它同时是 qq.orchestrator 的委派目标
])
def test_repo_entry_nodes_used_in_production_pass(node_id):
    assert SupervisorState.entry_node_error(SimpleNamespace(workspace_root=REPO), node_id) == ""


@pytest.mark.parametrize("node_id", ["bootstrap.cmd_reviewer", "bootstrap.executor"])
def test_repo_delegate_only_nodes_are_rejected(node_id):
    assert "switchable: false" in SupervisorState.entry_node_error(SimpleNamespace(workspace_root=REPO), node_id)


@pytest.fixture()
def state(tmp_path):
    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    (nodes / "root.yaml").write_text("id: root\ntype: ai\n", encoding="utf-8")
    (nodes / "child.yaml").write_text("id: child\ntype: ai\nswitchable: false\n", encoding="utf-8")
    data = tmp_path / "data"
    data.mkdir()
    return SupervisorState(
        workspace_root=tmp_path,
        eventlog=EventLog(data / "events.jsonl", "entry-node-test"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )


def _inbound_events(st: SupervisorState) -> list[dict]:
    return [e for e in st.eventlog.iter_from(0) if e.get("type") == "inbound_message"]


def test_inbound_route_rejects_bad_entry_and_accepts_valid_and_dispatch(state, tmp_path):
    from fastapi.testclient import TestClient
    from supervisor.api import create_app
    from supervisor.auth import get_admin_token

    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / "data" / "config.yaml"))
    headers = {"Authorization": f"Bearer {get_admin_token()}"}
    base = {"channel": "web", "conversation_key": "web:conv-1", "text": "just test"}
    with TestClient(app) as client:
        for bad, reason in (("child", "switchable: false"), ("missing", "not found"), ("system.compactor", "system node")):
            resp = client.post("/v1/inbound", json={**base, "entry_node_id": bad}, headers=headers)
            assert resp.status_code == 400 and reason in resp.json()["detail"]
        # 被拒绝时不建会话、不落入站事件，也不会悄悄改用默认入口。
        assert state.sessions == {} and _inbound_events(state) == []

        assert client.post("/v1/inbound", json={**base, "entry_node_id": "root"}, headers=headers).status_code == 200
        # 委派消息由调用方精确指定子节点，不受入口规则限制。
        dispatch = {**base, "conversation_key": "agent:x", "entry_node_id": "child",
                    "dispatch_origin": {"parent_session_id": "", "caller_node_id": "root"}}
        assert client.post("/v1/inbound", json=dispatch, headers=headers).status_code == 200
    assert [e["payload"]["entry_node_id"] for e in _inbound_events(state)] == ["root", "child"]


def test_switch_node_and_scheduler_use_the_same_rule(state, tmp_path):
    sid = state.get_or_create_session(channel="web", conversation_key="web:conv-2")
    assert "switchable: false" in state.switch_session_node(sid, "child")["error"]
    assert "not found" in state.switch_session_node(sid, "missing")["error"]
    assert state.switch_session_node(sid, "root")["ok"]

    runner = SchedulerThread(state=state, workspace_root=tmp_path)
    runner._inject_inbound("job-bad", "hi", "scheduler:job-bad", "child")
    assert _inbound_events(state) == []
    runner._inject_inbound("job-ok", "hi", "scheduler:job-ok", "root")
    assert [e["payload"]["entry_node_id"] for e in _inbound_events(state)] == ["root"]
