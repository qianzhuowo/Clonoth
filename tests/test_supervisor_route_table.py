"""Supervisor 路由表快照：api.py 拆分（第二阶段 2.1）前后行为不变的依据。

快照在拆分前生成并入库（tests/data/），之后只在有意修改路由时重新生成：

    ROUTE_SNAPSHOT_UPDATE=1 python -m pytest tests/test_supervisor_route_table.py

记录内容（与 handler 放在哪个模块、用什么方式取状态无关）：

- routes：每条路由的类型、路径、方法、name、response_model、鉴权方式。
  鉴权方式是实测结果：不带凭据请求一次，401 记为 admin，否则 public；
  WebSocket 记录不带 token 连接时的结果。
- match_order：同一个具体请求能被多条路由匹配时，这些路由的先后顺序
  （FastAPI 按注册顺序匹配，如 /v1/sessions/get_or_create 与
  /v1/sessions/{session_id}、/web 重定向与 /web 挂载）。只比较这种
  有实际影响的相对顺序，模块拆分后互不冲突的路由可以换位置。
- auth_exempt_paths / middleware / plugin_routes：豁免集、中间件、插件路由。
- OpenAPI 的 paths 与 components（单独一个文件）。
"""
from __future__ import annotations

import asyncio
import json
import os
import re
from pathlib import Path
from typing import Any

import httpx
import pytest
from fastapi.routing import APIRoute, APIWebSocketRoute
from starlette.routing import Match, Mount, Route, WebSocketRoute
from starlette.testclient import TestClient
from starlette.websockets import WebSocketDisconnect

DATA_DIR = Path(__file__).parent / "data"
ROUTE_SNAPSHOT = DATA_DIR / "supervisor_route_table.json"
OPENAPI_SNAPSHOT = DATA_DIR / "supervisor_openapi.json"
UPDATE = os.environ.get("ROUTE_SNAPSHOT_UPDATE") == "1"

SCENARIOS = {
    # 无前端产物：只有核心与插件路由
    "bare": {"web": False, "admin": False},
    # 有 web 前端产物、无旧 admin 目录：/web 重定向 + 挂载，/admin 跳转 /web/
    "web": {"web": True, "admin": False},
    # 两者都有：/admin 走旧 admin 静态目录
    "web_admin": {"web": True, "admin": True},
}


def _build_app(root: Path, monkeypatch, *, web: bool, admin: bool, docs: bool = False):
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    if docs:
        monkeypatch.setenv("CLONOTH_ENABLE_DOCS", "1")
    else:
        monkeypatch.delenv("CLONOTH_ENABLE_DOCS", raising=False)
    root.mkdir(parents=True, exist_ok=True)
    if web:
        dist = root / "adapters" / "web" / "frontend" / "dist"
        dist.mkdir(parents=True)
        (dist / "index.html").write_text("<html></html>", encoding="utf-8")
    if admin:
        admin_dir = root / "adapters" / "admin"
        admin_dir.mkdir(parents=True)
        (admin_dir / "index.html").write_text("<html></html>", encoding="utf-8")
    state = SupervisorState(
        workspace_root=root,
        eventlog=EventLog(root / "events.jsonl", run_id="route-table"),
        policy=PolicyEngine(workspace_root=root),
    )
    app = create_app(state=state, process_manager=None, config_store=ConfigStore(path=root / "config.yaml"))
    return app, state


def _probe_path(path: str) -> str:
    path = re.sub(r"\{[^}:]+:int\}", "1", path)
    return re.sub(r"\{[^}]+\}", "x", path)


def _kind(route: Any) -> str:
    if isinstance(route, APIRoute):
        return "http"
    if isinstance(route, (APIWebSocketRoute, WebSocketRoute)):
        return "ws"
    if isinstance(route, Mount):
        return "mount"
    if isinstance(route, Route):
        return "route"
    return type(route).__name__


def _type_name(tp: Any) -> str:
    if tp is None:
        return ""
    return getattr(tp, "__name__", None) if not getattr(tp, "__args__", None) else str(tp).replace("supervisor.types.", "")


class _Flat:
    """One effective route; FastAPI 0.141+ keeps included routers as lazy wrappers."""

    def __init__(self, original: Any, matcher: Any, path: str, methods: Any, response_model: Any) -> None:
        self.original = original
        self.matcher = matcher
        self.path = path
        self.methods = sorted(methods or [])
        self.response_model = response_model
        self.kind = _kind(original)
        self.name = getattr(original, "name", "")

    def label(self) -> str:
        return " ".join(p for p in (self.kind, ",".join(self.methods), self.path) if p)


def _flat_routes(app) -> list[_Flat]:
    """app.routes in matching order, with included routers expanded in place."""
    out: list[_Flat] = []
    for route in app.routes:
        expand = getattr(route, "effective_route_contexts", None)
        if not callable(expand):
            out.append(_Flat(route, route, route.path, getattr(route, "methods", None),
                             getattr(route, "response_model", None)))
            continue
        for ctx in expand():
            path = ctx.path or getattr(ctx.starlette_route, "path", "")
            methods = ctx.methods or getattr(ctx.original_route, "methods", None)
            out.append(_Flat(ctx.original_route, ctx, path, methods, ctx.response_model))
    return out


async def _http_auth(app, rows: list[dict[str, Any]]) -> None:
    transport = httpx.ASGITransport(app=app, raise_app_exceptions=False)
    async with httpx.AsyncClient(transport=transport, base_url="http://route-table") as http:
        for row in rows:
            if row["kind"] not in {"http", "route"}:
                continue
            auth = {}
            for method in row["methods"]:
                if method == "HEAD":
                    continue
                resp = await http.request(method, _probe_path(row["path"]), follow_redirects=False)
                auth[method] = "admin" if resp.status_code == 401 else "public"
            values = set(auth.values())
            row["auth"] = values.pop() if len(values) == 1 else auth


def _ws_auth(app, path: str) -> str:
    client = TestClient(app)
    try:
        with client.websocket_connect(_probe_path(path)) as ws:
            ws.send_text(json.dumps({"type": "hello"}))
            ack = ws.receive_json()
            return "ws_worker_hello" if ack.get("accepted") is False else "ws_open"
    except WebSocketDisconnect as exc:
        return f"ws_closed_{exc.code}"


def _collect(app, state) -> dict[str, Any]:
    flat = _flat_routes(app)
    rows: list[dict[str, Any]] = []
    for route in flat:
        row: dict[str, Any] = {
            "kind": route.kind,
            "path": route.path,
            "methods": route.methods,
            "name": route.name,
        }
        if route.kind == "http":
            row["response_model"] = _type_name(route.response_model)
        rows.append(row)
    asyncio.run(_http_auth(app, rows))
    for row in rows:
        if row["kind"] == "ws":
            row["auth"] = _ws_auth(app, row["path"])
        elif row["kind"] == "mount":
            row["auth"] = "public"

    match_order: list[dict[str, Any]] = []
    seen: set[str] = set()
    for route in flat:
        probe = _probe_path(route.path) + ("/x" if route.kind == "mount" else "")
        if route.kind == "ws":
            scopes = [("WS", {"type": "websocket", "path": probe, "root_path": ""})]
        else:
            scopes = [(m, {"type": "http", "path": probe, "root_path": "", "method": m})
                      for m in (route.methods or ["GET"]) if m != "HEAD"]
        for method, scope in scopes:
            key = f"{method} {probe}"
            if key in seen:
                continue
            seen.add(key)
            matched = [r.label() for r in flat if r.matcher.matches(dict(scope))[0] == Match.FULL]
            if len(matched) > 1:
                match_order.append({"probe": key, "order": matched})
    match_order.sort(key=lambda item: item["probe"])

    plugin_records = [
        (r["method"], r["path"]) for decl in state.routes_face.list_routes() for r in decl["routes"]
    ]
    plugin_keys = set(plugin_records)
    plugin_idx: list[int] = []
    core_idx: list[int] = []
    for i, route in enumerate(flat):
        if any((m, route.path) in plugin_keys for m in route.methods):
            plugin_idx.append(i)
        else:
            core_idx.append(i)
    # 插件路由必须在全部核心路由之后挂载（routes face 的冲突检测以完整核心集合为基准）
    assert not plugin_idx or min(plugin_idx) > max(core_idx)

    rows.sort(key=lambda r: (r["path"], r["kind"], r["methods"]))
    return {
        "routes": rows,
        "match_order": match_order,
        "auth_exempt_paths": sorted(app.state.auth_exempt_paths),
        "middleware": [getattr(m.cls, "__name__", str(m.cls)) for m in app.user_middleware],
        "plugin_routes": sorted(f"{method} {path}" for method, path in plugin_keys),
    }


def _compare(path: Path, current: Any) -> None:
    text = json.dumps(current, ensure_ascii=False, indent=1, sort_keys=True) + "\n"
    if UPDATE:
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8", newline="\n")
        return
    assert path.is_file(), f"missing snapshot {path}; run with ROUTE_SNAPSHOT_UPDATE=1"
    expected = json.loads(path.read_text(encoding="utf-8"))
    assert json.loads(text) == expected


def test_supervisor_route_table_matches_snapshot(tmp_path, monkeypatch):
    current = {}
    for name, opts in SCENARIOS.items():
        app, state = _build_app(tmp_path / name, monkeypatch, **opts)
        current[name] = _collect(app, state)
    _compare(ROUTE_SNAPSHOT, current)


def test_supervisor_openapi_matches_snapshot(tmp_path, monkeypatch):
    # 快照只覆盖 /v1 API；有无前端只影响 /web、/admin 重定向，由下一条测试覆盖。
    app, _ = _build_app(tmp_path / "docs", monkeypatch, web=False, admin=False, docs=True)
    schema = app.openapi()
    _compare(OPENAPI_SNAPSHOT, {"paths": schema.get("paths", {}), "components": schema.get("components", {})})


@pytest.mark.parametrize("admin", [False, True])
def test_openapi_builds_with_web_frontend(tmp_path, monkeypatch, admin):
    # 重定向处理函数的返回注解必须能在模块作用域解析，否则开启 docs 时
    # /openapi.json 直接 500。
    app, _ = _build_app(tmp_path / "docs_web", monkeypatch, web=True, admin=admin, docs=True)
    paths = app.openapi()["paths"]
    assert "/web" in paths and "/admin" in paths
    with TestClient(app) as client:
        assert client.get("/openapi.json").status_code == 200


def test_admin_token_passes_middleware(tmp_path, monkeypatch):
    from supervisor import auth

    app, _ = _build_app(tmp_path / "token", monkeypatch, web=False, admin=False)
    token = auth.get_admin_token()

    async def run():
        transport = httpx.ASGITransport(app=app)
        async with httpx.AsyncClient(transport=transport, base_url="http://route-table") as http:
            denied = await http.get("/v1/admin/state")
            bearer = await http.get("/v1/admin/state", headers={"Authorization": f"Bearer {token}"})
            query = await http.get("/v1/admin/state", params={"token": token})
            health = await http.get("/v1/health")
        return denied, bearer, query, health

    denied, bearer, query, health = asyncio.run(run())
    assert denied.status_code == 401
    assert bearer.status_code == 200
    assert query.status_code == 200
    assert health.status_code == 200 and health.json()["workspace_root"] == ""


def test_event_websockets_require_token(tmp_path, monkeypatch):
    from supervisor import auth

    app, state = _build_app(tmp_path / "ws", monkeypatch, web=False, admin=False)
    token = auth.get_admin_token()
    client = TestClient(app)
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect("/v1/ws?token=wrong"):
            pass
    assert exc.value.code == 4003
    with client.websocket_connect(f"/v1/ws?token={token}") as ws:
        ws.send_text("{}")
    sid = state.get_or_create_session(channel="web", conversation_key="web:route-table")
    with client.websocket_connect(f"/v1/sessions/{sid}/ws", headers={"Authorization": f"Bearer {token}"}) as ws:
        ws.send_text("{}")
    with pytest.raises(WebSocketDisconnect) as exc:
        with client.websocket_connect(f"/v1/sessions/missing/ws?token={token}"):
            pass
    assert exc.value.code == 4004
