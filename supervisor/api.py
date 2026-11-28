from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Any

from fastapi import Body, FastAPI, HTTPException, Query, Request

from .config_store import ConfigStore
from .process_manager import ProcessManager
from .remote_workers import RemoteWorkerManager
from .state import SupervisorState
from .types import TaskKind
from .admin_api import create_admin_router
from .auth import get_admin_token, init_web_auth, install as install_auth
from engine.model import resolve_provider
from clonoth_channels import ChannelError
from engine.node import load_node
from clonoth_runtime import load_runtime_config
from .local_onnx_tts import LocalOnnxTts, config_from_mapping
from .panel_auth import PanelAuth
from .routes import CORE_ROUTERS
from .routes.static import mount_static
from .routes._ws import send_worker_ws_json

logger = logging.getLogger(__name__)

def _resolve_session_active_node_effective(
    *,
    st: SupervisorState,
    cs: ConfigStore,
    session_id: str,
    base: dict[str, Any],
) -> dict[str, Any]:
    """Return active_node data with backend-authoritative provider resolution."""
    result = dict(base)
    node_id = str(result.get("node_id") or result.get("target_node_id") or "").strip()
    if not node_id:
        return result

    try:
        node = load_node(Path(st.workspace_root), node_id)
    except Exception:
        result.update({
            "effective_provider": "",
            "effective_model": "",
            "effective_base_url": "",
        })
        return result

    route_session_id = str(result.get("session_id") or session_id or "").strip()
    override = st.get_session_provider_override(route_session_id) or {}
    try:
        rp = resolve_provider(Path(st.workspace_root), node, session_override=override)
    except ChannelError:
        result.update({"effective_provider": "", "effective_model": "", "effective_base_url": "",
                       "effective_channel": ""})
        return result
    result.update({
        "effective_provider": rp.provider_type,
        "effective_model": rp.model,
        "effective_base_url": rp.base_url,
        "effective_channel": rp.channel_id,
    })
    return result

def _conversation_message_to_compact_dict(message: Any) -> dict[str, Any]:
    """Convert ConversationStore rows to the dict shape expected by compact."""
    # [2026-06-06] Why: the API reads persisted Message objects, while the shared
    # compact planner receives the in-memory dict shape used by the engine. How:
    # preserve role/content/tool fields and mirror source_task_id into _meta.
    # Purpose: API-triggered compaction sees the same task boundaries as engine
    # manual and automatic compaction.
    if isinstance(message, dict):
        raw = dict(message)
    else:
        to_dict = getattr(message, "to_dict", None)
        raw = dict(to_dict()) if callable(to_dict) else {
            "role": getattr(message, "role", "unknown"),
            "content": getattr(message, "content", ""),
            "message_type": getattr(message, "message_type", ""),
            "meta": getattr(message, "meta", {}),
            "source_task_id": getattr(message, "source_task_id", ""),
            "tool_calls": getattr(message, "tool_calls", []),
            "tool_call_id": getattr(message, "tool_call_id", ""),
            "name": getattr(message, "name", ""),
            "ephemeral": getattr(message, "ephemeral", False),
        }

    compact_message: dict[str, Any] = {
        "role": str(raw.get("role") or "unknown"),
        "content": raw.get("content", ""),
    }
    raw_meta = raw.get("_meta") if isinstance(raw.get("_meta"), dict) else raw.get("meta")
    meta = dict(raw_meta) if isinstance(raw_meta, dict) else {}
    source_task_id = str(raw.get("source_task_id") or "").strip()
    if source_task_id:
        meta.setdefault("source_task_id", source_task_id)
    message_type = str(raw.get("message_type") or "").strip()
    if message_type:
        compact_message["message_type"] = message_type
        meta.setdefault("message_type", message_type)
    if meta:
        compact_message["_meta"] = meta
    from engine.conversation_store import is_dynamic_context
    if raw.get("ephemeral") or is_dynamic_context(raw):
        compact_message["_dynamic"] = True
        compact_message.setdefault("message_type", "dynamic_context")
    if isinstance(raw.get("tool_calls"), list) and raw.get("tool_calls"):
        compact_message["tool_calls"] = raw.get("tool_calls")
    if raw.get("tool_call_id"):
        compact_message["tool_call_id"] = str(raw.get("tool_call_id") or "")
    if raw.get("name"):
        compact_message["name"] = str(raw.get("name") or "")
    return compact_message

def create_app(
    *,
    state: SupervisorState,
    process_manager: ProcessManager | None,
    config_store: ConfigStore,
) -> FastAPI:
    _enable_docs = os.environ.get("CLONOTH_ENABLE_DOCS", "").strip().lower() in {"1", "true", "yes"}
    app = FastAPI(
        title="Service",
        version="0.1.0",
        docs_url="/docs" if _enable_docs else None,
        redoc_url="/redoc" if _enable_docs else None,
        openapi_url="/openapi.json" if _enable_docs else None,
    )
    app.state.state = state
    app.state.process_manager = process_manager
    app.state.config_store = config_store
    app.state.remote_workers = RemoteWorkerManager(
        workspace_root=state.workspace_root,
        eventlog=state.eventlog,
        send_json=send_worker_ws_json,
        on_tools_changed=state.bump_tools_reload,
    )

    # 鉴权唯一 HTTP 关口：supervisor/auth.py 的中间件（白名单 auth.PUBLIC_PATHS +
    # 插件 public 路径）。PanelAuth 先构造，中间件经 app.state.panel_auth 调用它。
    app.state.panel_auth = PanelAuth()
    install_auth(app)

    @app.on_event("startup")
    async def _remote_workers_startup() -> None:
        # [AutoC 2026-08-01] Start the Supervisor-side stale heartbeat reaper.
        # Why: a worker may disappear without a clean WebSocket close. How: run the
        # manager's background loop with FastAPI startup. Purpose: stale workers are
        # removed and their calls fail instead of waiting forever.
        mgr: RemoteWorkerManager = app.state.remote_workers
        await mgr.start()

    @app.on_event("shutdown")
    async def _remote_workers_shutdown() -> None:
        # [AutoC 2026-08-01] Stop remote worker runtime state on application shutdown.
        # Why: background tasks and pending calls belong to this app instance. How:
        # cancel the manager's reaper and mark connected workers offline. Purpose:
        # tests and process restarts do not leak async tasks.
        mgr: RemoteWorkerManager = app.state.remote_workers
        await mgr.stop()
    runtime_config = load_runtime_config(Path(state.workspace_root))
    process_config = runtime_config.get("supervisor", {}).get("process_manager", {})
    # 合成接口未指定 backend 时的默认值，启动时定一次（routes/audio.py 读取）。
    app.state.tts_backend = str(
        process_config.get("tts_backend") or os.getenv("CLONOTH_TTS_BACKEND", "mimo")
    ).strip().lower()
    app.state.local_onnx_tts = LocalOnnxTts(
        config_from_mapping(process_config, Path(state.workspace_root)),
        Path(state.workspace_root) / "data" / "tts" / "ryza_onnx",
    )

    # ================================================================
    #  Channels (data/config.yaml channels / fallbacks / node_models)
    # ================================================================

    @app.post("/v1/sessions/{session_id}/async_tool_result")
    async def session_async_tool_result(session_id: str, request: Request) -> dict[str, Any]:
        """Engine 调用：异步工具完成后注入结果到 session。

        复用子节点三级回退：preempt running → 标记 suspended → 创建 inbound。
        """
        body = {}
        try:
            body = await request.json()
        except Exception:
            pass
        msg = body.get("message", "")
        atts = body.get("attachment_paths", [])
        source_task_id = str(body.get("task_id") or "").strip()
        st: SupervisorState = app.state.state
        if session_id not in st.sessions:
            raise HTTPException(status_code=404, detail="session not found")
        result = st.inject_async_result(
            session_id, text=msg, attachments=atts, source_task_id=source_task_id,
            node_id=str(body.get("node_id") or ""),
            tool_name=str(body.get("tool_name") or ""),
            success=body.get("success") if isinstance(body.get("success"), bool) else None,
        )
        if not result.get("ok"):
            raise HTTPException(status_code=500, detail=result.get("error", "unknown"))
        return result

    # ------------------------------------------------------------------ #
    #  异步工具登记（engine 生命周期上报 + admin 清单）
    # ------------------------------------------------------------------ #

    @app.post("/v1/sessions/{session_id}/cancel")
    async def session_cancel(session_id: str) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        ok = st.cancel_session(session_id)
        if not ok:
            raise HTTPException(status_code=404, detail="session not found")
        return {"ok": True, "session_id": session_id}

    @app.get("/v1/sessions/{session_id}/cancelled")
    async def session_cancelled(session_id: str) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        return {"cancelled": st.is_cancelled(session_id)}

    @app.post("/v1/sessions/{session_id}/cancel/clear")
    async def session_cancel_clear(session_id: str) -> dict[str, Any]:
        st: SupervisorState = app.state.state
        st.clear_cancelled(session_id)
        return {"ok": True}

    @app.post("/v1/conversations/reset")
    async def conversation_reset(body: dict[str, Any]) -> dict[str, Any]:
        """Reset a conversation, forcing next message to create a new session."""
        st: SupervisorState = app.state.state
        conv_key = str(body.get("conversation_key") or "").strip()
        if not conv_key:
            raise HTTPException(status_code=400, detail="conversation_key required")
        # [2026-10-19] Why: a reset triggered from inside a running task used to
        # cancel that task (it lives in one of the entry branches being wiped),
        # so the user saw "task cancelled" instead of "context reset".
        # How: accept optional exclusion ids from the caller and forward them.
        # Purpose: the caller's own branch survives its own reset.
        exclude_session_id = str(body.get("exclude_session_id") or "").strip()
        exclude_task_id = str(body.get("exclude_task_id") or "").strip()
        result = st.reset_conversation(
            conversation_key=conv_key,
            exclude_session_id=exclude_session_id,
            exclude_task_id=exclude_task_id,
        )
        if not result.get("ok"):
            raise HTTPException(status_code=404, detail=result.get("error", "not found"))
        # emit context_reset 事件，通知 bot 侧重置高水位
        old_sid = result.get("old_session_id", "")
        if old_sid:
            st.eventlog.append(
                session_id=old_sid,
                component="supervisor",
                type_="context_reset",
                payload={"conversation_key": conv_key, "reason": "clear"},
            )
        # Also clean up node_contexts for old session
        if old_sid:
            from engine.context_store import cleanup_session_contexts
            try:
                cleaned = cleanup_session_contexts(st.workspace_root, old_sid)
                result["context_files_cleaned"] = cleaned
            except Exception:
                pass
        return result

    @app.post("/v1/sessions/{session_id}/cancel_active_tasks")
    async def session_cancel_active_tasks(
        session_id: str,
        exclude_task_id: str = Query(""),
        # [2026-05-28] 可选 node_id 过滤：只取消指定节点的活跃任务。
        # 为什么：有时只想取消某个子节点的任务，而非 session 内全部。
        # 怎么改：新增 query param，透传到 cancel_active_tasks 方法。
        # 目的：更细粒度的任务取消控制。
        node_id: str = Query(""),
    ) -> dict[str, Any]:
        """取消 session 中所有活跃 task。供 AI 工具调用。"""
        st: SupervisorState = app.state.state
        with st._lock:
            # [Fork/Merge 2026-05-17] Why: this endpoint can still be called with
            # a branch id from ToolContext in older workers. How: normalize entry
            # branches to the parent before cancellation. Purpose: sibling branches
            # under the same user conversation are included.
            route_session_id = st._route_session_id_for_session_locked(session_id)
            if route_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
        return st.cancel_active_tasks(
            route_session_id, exclude_task_id=exclude_task_id,
            node_id=node_id or None,
        )

    @app.post("/v1/sessions/{session_id}/switch_node")
    async def session_switch_node(session_id: str, body: dict[str, Any]) -> dict[str, Any]:
        """AI 或外部调用：设置/清除 session 级入口节点覆盖。"""
        st: SupervisorState = app.state.state
        cs: ConfigStore = app.state.config_store
        target = str(body.get("target_node_id") or "").strip()
        result = st.switch_session_node(session_id, target)
        if result.get("ok") is False:
            return result
        route_session_id = str(result.get("session_id") or session_id or "").strip()
        base = st.get_session_active_node(route_session_id)
        enriched = _resolve_session_active_node_effective(st=st, cs=cs, session_id=route_session_id, base=base)
        return {**result, **enriched, "target_node_id": enriched.get("node_id", result.get("target_node_id", ""))}

    @app.get("/v1/sessions/{session_id}/active_node")
    async def session_active_node(session_id: str) -> dict[str, Any]:
        """查询 session 当前实际使用的入口节点，并返回后端解析后的模型渠道。"""
        st: SupervisorState = app.state.state
        cs: ConfigStore = app.state.config_store
        base = st.get_session_active_node(session_id)
        return _resolve_session_active_node_effective(st=st, cs=cs, session_id=session_id, base=base)

    @app.get("/v1/sessions/{session_id}/provider_override")
    async def session_provider_override_get(session_id: str) -> dict[str, Any]:
        """查询 session 级 provider 覆盖配置。"""
        st: SupervisorState = app.state.state
        result = st.get_session_provider_override(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.put("/v1/sessions/{session_id}/provider_override")
    async def session_provider_override_put(
        session_id: str,
        body: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """设置 session 级 provider 覆盖配置。"""
        st: SupervisorState = app.state.state
        # [AutoC 2026-06-01] Why: provider overrides are intentionally generic
        # JSON dictionaries, but the endpoint must reject non-object bodies before
        # they reach SessionInfo. How: FastAPI parses the body and this guard keeps
        # only dict values. Purpose: provider adapters can add fields later while
        # malformed requests get a clear 400 response.
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="provider_override must be a JSON object")
        result = st.set_session_provider_override(session_id, body)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.delete("/v1/sessions/{session_id}/provider_override")
    async def session_provider_override_delete(session_id: str) -> dict[str, Any]:
        """清除 session 级 provider 覆盖配置。"""
        st: SupervisorState = app.state.state
        result = st.clear_session_provider_override(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.get("/v1/sessions/{session_id}/workspace")
    async def session_workspace_get(session_id: str) -> dict[str, Any]:
        """查询 session 级工作区配置 {name, path}。"""
        st: SupervisorState = app.state.state
        result = st.get_session_workspace(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.put("/v1/sessions/{session_id}/workspace")
    async def session_workspace_put(
        session_id: str,
        body: dict[str, Any] = Body(...),
    ) -> dict[str, Any]:
        """设置 session 级工作区配置 {name, path}。"""
        st: SupervisorState = app.state.state
        if not isinstance(body, dict):
            raise HTTPException(status_code=400, detail="workspace must be a JSON object")
        result = st.set_session_workspace(session_id, body)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.delete("/v1/sessions/{session_id}/workspace")
    async def session_workspace_delete(session_id: str) -> dict[str, Any]:
        """清除 session 级工作区配置。"""
        st: SupervisorState = app.state.state
        result = st.clear_session_workspace(session_id)
        if result is None:
            raise HTTPException(status_code=404, detail="session not found")
        return result

    @app.post("/v1/sessions/{session_id}/compact")
    async def session_compact(session_id: str, body: dict[str, Any] | None = Body(default=None)) -> dict[str, Any]:
        """手动触发上下文压缩。"""
        st: SupervisorState = app.state.state
        raw_body = body or {}
        try:
            raw_keep_recent = int(raw_body.get("keep_recent", 6))
        except (TypeError, ValueError):
            raise HTTPException(status_code=400, detail="keep_recent must be an integer")
        keep_recent = max(1, min(20, raw_keep_recent))

        with st._lock:
            route_session_id = st._route_session_id_for_session_locked(session_id)
            if route_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
            session_generation = st._current_session_generation_locked(route_session_id) or 1

        from engine.compact_flow import prepare_compaction
        from engine.conversation_store import ConversationStore

        # [2026-06-06] Why: the API must not inject a synthetic inbound prompt to
        # make the engine call compact_context. How: read the durable session
        # history directly, convert it to compact input dicts, and ask the shared
        # planner for the compactor payload. Purpose: API, pseudo tool, and
        # automatic compact all use one planning implementation.
        store = ConversationStore(Path(st.workspace_root) / "data" / "conversations")
        messages = [_conversation_message_to_compact_dict(msg) for msg in store.load(route_session_id)]
        plan = await prepare_compaction(
            messages=messages,
            target_session_id=route_session_id,
            node_id="api",
            keep_recent=keep_recent,
        )
        if plan.status != "dispatch":
            return {
                "status": plan.status,
                "session_id": route_session_id,
                "task_id": "",
                "keep_recent": keep_recent,
                "reason": plan.reason,
            }

        dispatch_input = dict(plan.dispatch_input)
        # [2026-06-06] Why: an API-created compactor task has no suspended caller
        # task for task_router to inspect. How: mark the durable target session on
        # the compactor task input itself. Purpose: standalone compact results can
        # be recognized and written back through the same result router.
        dispatch_input["_compact_apply_to_session_id"] = route_session_id

        with st._lock:
            if route_session_id not in st.sessions:
                raise HTTPException(status_code=404, detail="session not found")
            session_generation = st._current_session_generation_locked(route_session_id) or session_generation or 1
            child_session_id, _ = st.get_or_create_child_session(
                route_session_id, "system.compactor", "", "fresh",
            )
            dispatch_input["child_session_id"] = child_session_id
            dispatch_input["context_mode"] = "fresh"
            dispatch_input["use_context"] = False
            task = st._create_task_locked(
                session_id=route_session_id,
                session_generation=session_generation,
                kind=TaskKind.node,
                node_id="system.compactor",
                input_data=dispatch_input,
                continuation={},
                source_inbound_seq=None,
                caller_task_id=None,
            )

        return {
            "status": plan.status,
            "session_id": route_session_id,
            "task_id": task.task_id,
            "keep_recent": keep_recent,
        }

    admin_router = create_admin_router(workspace_root=state.workspace_root)
    app.include_router(admin_router, prefix="/v1/admin/config")

    # ---- Web JWT auth 初始化 ----
    _data_dir = state.workspace_root / "data"
    init_web_auth(_data_dir)

    for router in CORE_ROUTERS:
        app.include_router(router)
    mount_static(app, state.workspace_root)

    # 插件路由挂载必须放在 create_app 尾部：核心路由全部先注册，
    # 路由面的冲突检测才能以完整核心集合为基准，插件无法遮蔽核心端点。
    if getattr(state, "routes_face", None) is not None:
        state.routes_face.attach(app, workspace_root=state.workspace_root)

    # 启动时把 token 写入共享文件供 engine/适配器读取。token 本身不进日志：
    # stdout 会被 journald 等长期保存，能读日志的人不应顺带拿到管理权限。
    token = get_admin_token()
    _token_file = state.workspace_root / "data" / ".admin_token"
    _token_file.parent.mkdir(parents=True, exist_ok=True)
    _token_file.write_text(token, encoding="utf-8")
    try:
        _token_file.chmod(0o600)
    except OSError:
        pass
    print(f"[admin] 管理 Token 已写入: {_token_file}（不在日志中显示）", flush=True)

    return app
