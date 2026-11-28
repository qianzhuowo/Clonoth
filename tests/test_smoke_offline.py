"""离线烟测：用真实 SupervisorState 构造 app，经 ASGITransport 调健康检查与节点列表。

只覆盖“能起 app、插件声明节点在 supervisor 进程可见”这一层；LLM 调用路径已由
provider 级 MockTransport 测试覆盖（test_odysseia_merge 等），完整联调探针放第二阶段。
"""
from __future__ import annotations

import asyncio

import httpx


def test_supervisor_app_health_and_node_list(tmp_path, monkeypatch):
    import supervisor.admin_api as admin_api
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    monkeypatch.setattr(admin_api, "get_admin_token", lambda: "smoke-token")
    monkeypatch.setattr(admin_api, "get_web_auth", lambda: None)
    nodes_dir = tmp_path / "config" / "nodes"
    nodes_dir.mkdir(parents=True)
    (nodes_dir / "smoke.entry.yaml").write_text("id: smoke.entry\ntype: ai\nprompt: hi\n", encoding="utf-8")
    state = SupervisorState(
        workspace_root=tmp_path,
        eventlog=EventLog(tmp_path / "events.jsonl", run_id="smoke"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=tmp_path / "config.yaml"))

    async def run():
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=app), base_url="http://supervisor",
            headers={"Authorization": "Bearer smoke-token"},
        ) as http:
            health = await http.get("/v1/health")
            nodes = await http.get("/v1/admin/config/nodes")
        return health, nodes

    health, nodes = asyncio.run(run())
    assert health.status_code == 200 and health.json()["status"] == "ok"
    assert nodes.status_code == 200
    rows = {row["id"]: row for row in nodes.json()}
    assert rows["smoke.entry"]["source"] == "user"
    assert any(row["source"] == "plugin" for row in rows.values())
