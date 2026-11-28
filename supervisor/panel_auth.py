"""Revocable, short-lived access to registered plugin static resources.

This is not a second API login: normal API authentication never accepts these
cookies. Grants are bounded and process-local; a Supervisor restart clears them.
"""
from __future__ import annotations

import hashlib
import re
import time
from dataclasses import dataclass

from fastapi import HTTPException, Request
from pydantic import BaseModel, Field
from starlette.routing import Match

from engine.faces.routes import _iter_http_routes
from .auth import get_web_auth, verify_admin_token

TTL = 120
MAX_GRANTS = 1024
STATIC_PATH = re.compile(r"/v1/plugins/([A-Za-z0-9_-]{1,64})/web/.*", re.ASCII)


def cookie_name(owner: str, scheme: str) -> str:
    return f"clonoth_panel_{scheme}_{owner}"


def cookie_path(owner: str) -> str:
    return f"/v1/plugins/{owner}/web/"


def static_owner(request: Request) -> str | None:
    """Check the actual registered handler, not just a path prefix."""
    path = request.url.path
    match = STATIC_PATH.fullmatch(path)
    if request.method not in {"GET", "HEAD"} or not match:
        return None
    if "\\" in path or "%" in path or any(p in {".", ".."} for p in path.split("/")):
        return None
    for route in _iter_http_routes(request.app.router):
        matched, _ = route.matches(dict(request.scope))
        if matched == Match.FULL:
            return match[1] if getattr(getattr(route, "endpoint", None), "_clonoth_panel_static", False) else None
    return None


def bearer_credential(request: Request) -> tuple[str, int]:
    auth = request.headers.get("authorization", "")
    token = auth[7:].strip() if auth.startswith("Bearer ") else ""
    if not token:
        raise HTTPException(401, "Bearer authentication required")
    # A query token or panel cookie cannot bootstrap/renew/revoke grants.
    verify_admin_token(Request({**request.scope, "query_string": b""}))
    origin = request.headers.get("origin")
    if (origin and origin != f"{request.url.scheme}://{request.url.netloc}") or request.headers.get("sec-fetch-site") == "cross-site":
        raise HTTPException(403, "Cross-origin panel authentication refused")
    ttl = TTL
    wa = get_web_auth()
    payload = wa.verify_jwt(token) if wa and wa.available and wa.setup_completed else None
    if payload is not None:
        ttl = min(ttl, int(payload["exp"] - time.time()))
    if ttl <= 0:
        raise HTTPException(401, "Authentication expired")
    return hashlib.sha256(token.encode()).hexdigest(), ttl


class PanelEntry(BaseModel):
    entry: str = Field(min_length=1, max_length=2048)


@dataclass
class Grant:
    owner: str
    credential: str
    scheme: str
    expires: float


class PanelAuth:
    """Process-local panel grants; issued and revoked by routes/auth.py."""

    def __init__(self) -> None:
        self.grants: dict[str, Grant] = {}

    def permits(self, request: Request) -> bool:
        owner = static_owner(request)
        if owner is None or request.headers.get("sec-fetch-site") == "cross-site":
            return False
        scheme = request.url.scheme
        grant = self.grants.get(request.cookies.get(cookie_name(owner, scheme), ""))
        return bool(grant and grant.owner == owner and grant.scheme == scheme
                    and grant.expires > time.monotonic())
