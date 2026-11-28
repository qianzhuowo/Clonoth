"""/v1/admin/auth/*：Web JWT 登录 / 初始化 / 改密，插件面板短期会话。鉴权本身在 supervisor/auth.py。"""
from __future__ import annotations

import secrets
import time
from typing import Any
from urllib.parse import unquote, urlsplit

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from .. import auth
from ..panel_auth import (
    MAX_GRANTS,
    Grant,
    PanelAuth,
    PanelEntry,
    bearer_credential,
    cookie_name,
    cookie_path,
    static_owner,
)

router = APIRouter()


# 认证校验端点：前端用来验证 token/JWT 是否正确
@router.get("/v1/admin/auth/check")
async def admin_auth_check() -> dict[str, Any]:
    return {"ok": True}


# Web JWT 设置状态查询（无需认证，前端决定显示登录还是设置页面）
@router.get("/v1/admin/auth/status")
async def admin_auth_status() -> dict[str, Any]:
    wa = auth.get_web_auth()
    if not wa or not wa.available:
        return {"mode": "token", "setup_completed": False, "jwt_available": False}
    return {
        "mode": "jwt" if wa.setup_completed else "setup",
        "setup_completed": wa.setup_completed,
        "jwt_available": True,
    }


# Web JWT 初始化设置（只能调用一次）
@router.post("/v1/admin/auth/setup")
async def admin_auth_setup(request: Request) -> dict[str, Any]:
    wa = auth.get_web_auth()
    if not wa or not wa.available:
        raise HTTPException(status_code=501, detail="JWT not available (missing bcrypt/PyJWT)")
    if wa.setup_completed:
        raise HTTPException(status_code=409, detail="Setup already completed")
    body = await request.json()
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    expire_hours = int(body.get("jwt_expire_hours", 720))
    result = wa.setup(username, password, jwt_expire_hours=expire_hours)
    if not result.get("ok"):
        raise HTTPException(status_code=400, detail=result.get("error", "setup failed"))
    return result


# Web JWT 登录
@router.post("/v1/admin/auth/login")
async def admin_auth_login(request: Request) -> dict[str, Any]:
    wa = auth.get_web_auth()
    if not wa or not wa.available or not wa.setup_completed:
        raise HTTPException(status_code=501, detail="JWT auth not configured")
    body = await request.json()
    username = str(body.get("username") or "").strip()
    password = str(body.get("password") or "")
    result = wa.login(username, password)
    if not result.get("ok"):
        raise HTTPException(status_code=401, detail=result.get("error", "login failed"))
    return result


# Web JWT 修改密码（需认证）
@router.post("/v1/admin/auth/change-password")
async def admin_auth_change_password(request: Request) -> dict[str, Any]:
    wa = auth.get_web_auth()
    if not wa or not wa.available or not wa.setup_completed:
        raise HTTPException(status_code=501, detail="JWT auth not configured")
    body = await request.json()
    username = str(body.get("username") or "").strip()
    new_password = str(body.get("new_password") or "")
    if not username or not new_password:
        raise HTTPException(status_code=400, detail="username and new_password required")
    if not wa.change_password(username, new_password):
        raise HTTPException(status_code=404, detail="user not found")
    return {"ok": True}


@router.post("/v1/admin/auth/panel-session")
async def issue(request: Request, body: PanelEntry) -> JSONResponse:
    panel: PanelAuth = request.app.state.panel_auth
    credential, ttl = bearer_credential(request)
    try:
        url = urlsplit(body.entry)
    except ValueError:
        raise HTTPException(400, "Invalid plugin entry URL") from None
    # No arbitrary origins, redirects or caller-selected Cookie Path.
    if url.scheme or url.netloc or url.fragment or not body.entry.startswith("/v1/plugins/"):
        raise HTTPException(400, "Expected a same-origin plugin entry")
    scope = {**request.scope, "method": "GET", "path": unquote(url.path), "query_string": b""}
    owner = static_owner(Request(scope))
    if owner is None:
        raise HTTPException(400, "Entry is not a registered static panel")
    now = time.monotonic()
    scheme = request.url.scheme
    panel.grants = {key: grant for key, grant in panel.grants.items() if grant.expires > now}
    # Concurrent same-plugin panels reuse their grant, avoiding out-of-order
    # Set-Cookie responses that would otherwise invalidate each other.
    key = next((key for key, g in panel.grants.items()
                if g.owner == owner and g.credential == credential and g.scheme == scheme), None)
    if key is None:
        if len(panel.grants) >= MAX_GRANTS:
            raise HTTPException(503, "Panel session capacity reached")
        key = secrets.token_urlsafe(32)
    panel.grants[key] = Grant(owner, credential, scheme, now + ttl)
    response = JSONResponse({"ok": True, "expires_in": ttl}, headers={"Cache-Control": "no-store"})
    response.set_cookie(cookie_name(owner, scheme), key, max_age=ttl, path=cookie_path(owner),
                        httponly=True, samesite="strict", secure=scheme == "https")
    return response


@router.delete("/v1/admin/auth/panel-session")
async def revoke(request: Request) -> JSONResponse:
    panel: PanelAuth = request.app.state.panel_auth
    credential, _ = bearer_credential(request)
    scopes = {(g.owner, g.scheme) for g in panel.grants.values() if g.credential == credential}
    panel.grants = {key: g for key, g in panel.grants.items() if g.credential != credential}
    response = JSONResponse({"ok": True}, headers={"Cache-Control": "no-store"})
    for owner, scheme in sorted(scopes):
        response.delete_cookie(cookie_name(owner, scheme), path=cookie_path(owner), httponly=True,
                               samesite="strict", secure=scheme == "https")
    return response
