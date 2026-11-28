"""Static web frontend (/web) and legacy admin (/admin) mounts.

Not a router: whether these routes exist depends on which build outputs are
present under workspace_root, so create_app calls mount_static() once after the
core routers. Each redirect is registered before its mount.
"""
from __future__ import annotations

import os
from pathlib import Path
from typing import Any

from fastapi import FastAPI
from fastapi.staticfiles import StaticFiles


class _WebFiles(StaticFiles):
    """index.html must be revalidated, or browsers keep loading an old bundle after a deploy."""

    async def get_response(self, path: str, scope: Any) -> Any:
        response = await super().get_response(path, scope)
        if path in ("", ".", "index.html") or path.endswith(".html"):
            response.headers["Cache-Control"] = "no-cache"
        return response


def mount_static(app: FastAPI, workspace_root: Path) -> None:
    # 搬迁时原样保留：局部导入使返回注解在 `from __future__ import annotations` 下
    # 无法解析，有 web 前端且开启 docs 时 app.openapi() 会失败（见拆分实现说明遗留问题）。
    from starlette.responses import RedirectResponse as _RR

    # [2026-05-16] Web chat frontend
    _display_host = os.getenv("CLONOTH_HOST", "127.0.0.1")
    _port_file_path = workspace_root / "data" / "supervisor.port"
    _display_port = os.getenv("CLONOTH_PORT", "8765")
    if _port_file_path.is_file():
        _port_text = _port_file_path.read_text(encoding="utf-8").strip()
        if _port_text:
            _display_port = _port_text

    web_dist = workspace_root / "adapters" / "web" / "frontend" / "dist"
    web_mounted = False
    if web_dist.is_dir():
        # [2026-06-22] 反代 Host 头为 localhost 时，StaticFiles 的 307 /web→/web/
        # 会生成 http://localhost/web/ 导致浏览器跳转错误。
        # 用相对路径重定向绕过，不依赖 Host 头。
        @app.get("/web")
        async def _web_trailing_slash() -> _RR:
            return _RR("./web/")

        app.mount("/web", _WebFiles(directory=str(web_dist), html=True), name="web")
        web_mounted = True
        print(f"[web] 前端地址: http://{_display_host}:{_display_port}/web/", flush=True)

    # Legacy admin assets are optional. If adapters/admin is absent, keep /admin
    # as a stable entry point by redirecting it to the current web frontend.
    admin_dir = workspace_root / "adapters" / "admin"
    if admin_dir.is_dir():
        @app.get("/admin")
        async def _admin_trailing_slash() -> _RR:
            return _RR("./admin/")

        app.mount("/admin", StaticFiles(directory=str(admin_dir), html=True), name="admin")
        print(f"[admin] 管理界面地址: http://{_display_host}:{_display_port}/admin/", flush=True)
    elif web_mounted:
        @app.get("/admin")
        @app.get("/admin/")
        async def _admin_redirect_to_web() -> _RR:
            return _RR("/web/")
