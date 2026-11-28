"""/v1/plugins：插件能力清单（hook、工具、路由、前端 manifest）。"""
from __future__ import annotations

from typing import Any

from fastapi import APIRouter, Depends

from ..state import SupervisorState
from ._deps import get_state

router = APIRouter()


# Why: 插件声明自己有什么（hook、工具、路由、前端 manifest），不指定给谁用；
# web 前端和 Discord adapter 从这里发现能力。How: 聚合 hook_registry 元数据
# 与 routes face 的声明，PLUGIN_META 的 client 字段原样透传。
@router.get("/v1/plugins")
async def list_registered_plugins(st: SupervisorState = Depends(get_state)) -> dict[str, Any]:
    routes_by_owner: dict[str, list[dict[str, Any]]] = {}
    routes_face = getattr(st, "routes_face", None)
    if routes_face is not None:
        for rec in routes_face.list_routes():
            routes_by_owner.setdefault(rec["owner"], []).append(rec)
    known: set[str] = set()
    plugins_out: list[dict[str, Any]] = []
    for meta in st.hook_registry.list_plugins():
        name = str(meta.get("name") or "")
        known.add(name)
        plugins_out.append({
            "name": name,
            "version": str(meta.get("version") or ""),
            "description": str(meta.get("description") or ""),
            "author": str(meta.get("author") or ""),
            "module": str(meta.get("module") or ""),
            "hooks": list(meta.get("hooks") or []),
            "tools": list(meta.get("tools") or []),
            "routes": routes_by_owner.get(name, []),
            "web": meta.get("web"),
        })
    # 有路由声明但没有元数据的 owner（加载中途失败等）也列出，便于排查。
    for owner, recs in sorted(routes_by_owner.items()):
        if owner not in known:
            plugins_out.append({
                "name": owner, "version": "", "description": "",
                "author": "", "module": "", "hooks": [], "tools": [],
                "routes": recs, "web": None,
            })
    return {"plugins": plugins_out}
