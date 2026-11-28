from __future__ import annotations

import logging
import os
from pathlib import Path

from fastapi import FastAPI

from .config_store import ConfigStore
from .process_manager import ProcessManager
from .remote_workers import RemoteWorkerManager
from .state import SupervisorState
from .admin_api import create_admin_router
from .auth import get_admin_token, init_web_auth, install as install_auth
from clonoth_runtime import load_runtime_config
from .local_onnx_tts import LocalOnnxTts, config_from_mapping
from .panel_auth import PanelAuth
from .routes import CORE_ROUTERS
from .routes.static import mount_static
from .routes._ws import send_worker_ws_json

logger = logging.getLogger(__name__)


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

    # ------------------------------------------------------------------ #
    #  异步工具登记（engine 生命周期上报 + admin 清单）
    # ------------------------------------------------------------------ #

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
