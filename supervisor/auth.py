"""Supervisor HTTP / WebSocket 鉴权：唯一入口。

- 凭据：管理 token（``CLONOTH_ADMIN_TOKEN`` 或启动时生成）与 Web JWT（web_auth.json）。
  两者在进程内各只有一份，测试可直接 monkeypatch 本模块的 ``get_admin_token``
  / ``get_web_auth``。
- HTTP：``install(app)`` 装上唯一的鉴权中间件。规则：
  1. 只管 ``/v1/`` 开头的路径；``/web``、``/admin`` 静态资源与跳转、``/docs`` 不鉴权；
  2. ``/v1/`` 下除豁免集外一律要求 Bearer 管理 token / JWT，或 ``?token=`` 管理 token；
  3. 豁免集 = ``PUBLIC_PATHS``（下列登录前必须可用的端点）+ 插件 routes face
     以 ``public=True`` 声明、运行期写入 ``app.state.auth_exempt_paths`` 的路径；
  4. 凭据不通过时，``app.state.panel_auth.permits`` 只对已注册插件静态面板
     （``/v1/plugins/{owner}/web/...``）的短期 cookie 放行。
  路由里不再各自校验 token。
- WebSocket 不经过 http 中间件：会话 / 全局事件流调用 ``verify_ws``；
  ``/v1/ws/worker`` 用远程 worker 自己的 token（RemoteWorkerManager.register_worker）。
"""
from __future__ import annotations

import json
import os
import secrets
from pathlib import Path
from typing import TYPE_CHECKING

from fastapi import FastAPI, HTTPException, Request, WebSocket
from fastapi.responses import Response

if TYPE_CHECKING:
    from .web_auth import WebAuthManager

# 登录前必须可访问的 /v1/ 端点（显式白名单）
PUBLIC_PATHS = frozenset({
    "/v1/admin/auth/status",
    "/v1/admin/auth/setup",
    "/v1/admin/auth/login",
    "/v1/health",
})

_admin_token: str = ""
_web_auth: "WebAuthManager | None" = None


def get_admin_token() -> str:
    global _admin_token
    if _admin_token:
        return _admin_token
    token = os.environ.get("CLONOTH_ADMIN_TOKEN", "").strip()
    if not token:
        token = secrets.token_urlsafe(24)
        # The value is written to data/.admin_token at startup; never print it.
        print("[admin] 未设置 CLONOTH_ADMIN_TOKEN，已自动生成管理 token（见 data/.admin_token）", flush=True)
    _admin_token = token
    return _admin_token


def get_web_auth() -> "WebAuthManager | None":
    return _web_auth


def init_web_auth(data_dir: Path) -> None:
    """Initialize the WebAuthManager. Called once at app setup."""
    global _web_auth
    from .web_auth import WebAuthManager
    _web_auth = WebAuthManager(data_dir)
    if _web_auth.available:
        if _web_auth.setup_completed:
            print("[admin] Web JWT 认证已启用 (web_auth.json)", flush=True)
        else:
            print("[admin] Web JWT 认证待初始化，请访问 /admin/ 完成设置", flush=True)
    else:
        print("[admin] Web JWT 不可用 (缺少 bcrypt/PyJWT)，仅使用 admin token", flush=True)


def _credential_actor(request: Request) -> str | None:
    """Who the request's credential belongs to, or None when it carries none valid.

    Dual-mode: JWT first (``web:<sub>``), then the static admin token (``token``),
    so the Web UI uses JWT while machine clients (engine, SDK, bots) keep the token.
    """
    auth = request.headers.get("Authorization", "")
    bearer_value = auth[7:].strip() if auth.startswith("Bearer ") else ""

    wa = get_web_auth()
    if wa and wa.available and wa.setup_completed and bearer_value:
        payload = wa.verify_jwt(bearer_value)
        if payload is not None:
            return f"web:{payload.get('sub') or ''}"

    token = get_admin_token()
    if bearer_value == token or request.query_params.get("token") == token:
        return "token"
    return None


def verify_admin_token(request: Request) -> None:
    """Raise 401 unless the request carries a valid JWT or admin token."""
    if _credential_actor(request) is None:
        raise HTTPException(status_code=401, detail="Unauthorized")


def request_actor(request: Request) -> str:
    """Audit identity: ``web:<user>`` (JWT), ``token`` (admin token), ``panel`` (plugin panel cookie)."""
    actor = _credential_actor(request)
    if actor is not None:
        return actor
    if request.app.state.panel_auth.permits(request):
        return "panel"
    return "anonymous"


def is_authenticated(request: Request) -> bool:
    """Same decision as the middleware for a non-exempt /v1/ request."""
    return _credential_actor(request) is not None or request.app.state.panel_auth.permits(request)


async def verify_ws(websocket: WebSocket) -> bool:
    """Admin token / JWT check for event WebSockets (Bearer header or ``?token=``)."""
    auth = str(websocket.headers.get("authorization") or "")
    token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    if not token:
        token = str(websocket.query_params.get("token") or "").strip()
    jwt_ok = False
    wa = get_web_auth()
    if wa and wa.available and wa.setup_completed and token:
        jwt_ok = wa.verify_jwt(token) is not None
    return jwt_ok or token == get_admin_token()


def _path_matches_template(path: str, template: str) -> bool:
    """Segment-wise match of a concrete path against a route template.

    Why: public plugin routes may be templates carrying ``{name}`` or
    ``{name:path}`` segments (e.g. static file routers); the auth middleware's
    literal set-membership check never matches those against real request
    paths. How: split both sides on "/"; a ``{name}`` segment matches exactly
    one path segment, a ``{name:path}`` segment (must be last) matches the
    remaining one-or-more segments. Purpose: ``public=True`` declarations
    stay exempt regardless of route shape.
    """
    ps = path.split("/")
    ts = template.split("/")
    i = 0
    for j, seg in enumerate(ts):
        if seg.startswith("{") and seg.endswith(":path}"):
            return j == len(ts) - 1 and i < len(ps)
        if i >= len(ps):
            return False
        if seg.startswith("{") or seg == ps[i]:
            i += 1
        else:
            return False
    return i == len(ps)


def _is_exempt(path: str, exempt: set[str]) -> bool:
    return path in exempt or any(
        "{" in pattern and _path_matches_template(path, pattern) for pattern in exempt
    )


async def _auth_middleware(request: Request, call_next):
    path = request.url.path
    if path.startswith("/v1/") and not _is_exempt(path, request.app.state.auth_exempt_paths):
        if not is_authenticated(request):
            return Response(
                content=json.dumps({"detail": "Unauthorized"}),
                status_code=401,
                media_type="application/json",
            )
    return await call_next(request)


def install(app: FastAPI) -> None:
    """Install the auth middleware and the per-app exempt set.

    The routes face adds ``public=True`` plugin paths to the same set object at
    runtime, so the middleware sees them without being rebuilt.
    """
    app.state.auth_exempt_paths = set(PUBLIC_PATHS)
    app.middleware("http")(_auth_middleware)
