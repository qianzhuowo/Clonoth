"""/v1/admin/config/*：节点、config.yaml、runtime、policy、schedules 与外部工具脚本的原文读写。"""
from __future__ import annotations

import ast
from pathlib import Path
from typing import Any

import yaml
from fastapi import APIRouter, Depends, HTTPException
from pydantic import BaseModel

from clonoth_fs import atomic_write_text, remove_file

from ._deps import get_workspace_root

router = APIRouter(prefix="/v1/admin/config")


class RawContent(BaseModel):
    content: str


class NodeCreate(BaseModel):
    id: str
    content: str


class FragmentCreate(BaseModel):
    content: str


def _safe_path(base_dir: Path, rel_path: str, suffix: str = "") -> Path:
    name = rel_path if not suffix or rel_path.endswith(suffix) else rel_path + suffix
    p = (base_dir / name).resolve()
    if not str(p).startswith(str(base_dir.resolve())):
        raise HTTPException(status_code=400, detail="Invalid path")
    return p


def _read_yaml(p: Path) -> dict[str, Any]:
    if not p.exists():
        return {}
    try:
        data = yaml.safe_load(p.read_text(encoding="utf-8"))
        return data if isinstance(data, dict) else {}
    except Exception:
        return {}


def _read_text(p: Path) -> dict[str, str]:
    if not p.exists():
        raise HTTPException(status_code=404, detail="File not found")
    return {"content": p.read_text(encoding="utf-8")}


def _extract_tool_spec_ast(py_path: Path) -> tuple[dict[str, Any] | None, float | None]:
    try:
        text = py_path.read_text(encoding="utf-8")
        tree = ast.parse(text, filename=str(py_path))
    except Exception:
        return None, None
    vals: dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if isinstance(tgt, ast.Name) and tgt.id in {"SPEC", "TIMEOUT_SEC"}:
                try:
                    vals[tgt.id] = ast.literal_eval(node.value)
                except Exception:
                    continue
    spec = vals.get("SPEC")
    timeout = float(vals["TIMEOUT_SEC"]) if isinstance(vals.get("TIMEOUT_SEC"), (int, float)) else None
    return (spec if isinstance(spec, dict) else None), timeout

# ----- Nodes -----
def _node_row(nid: str, data: dict[str, Any], source: str) -> dict[str, Any]:
    ta_raw = data.get("tool_access", {})
    if isinstance(ta_raw, str):
        ta_raw = {"mode": ta_raw}
    elif not isinstance(ta_raw, dict):
        ta_raw = {"mode": "none"}
    return {
        "id": nid,
        "name": data.get("name", ""),
        "type": data.get("type", ""),
        "model": data.get("model", ""),
        "provider": data.get("provider", ""),
        "base_url": data.get("base_url", ""),
        "tool_access": ta_raw,
        "skills": data.get("skills", {}),
        "description": data.get("description", ""),
        "delegate_targets": list(data.get("delegate_targets") or []),
        "source": source,
    }


@router.get("/nodes")
def list_nodes(workspace_root: Path = Depends(get_workspace_root)) -> list[dict[str, Any]]:
    # 系统节点目录分离：扫描 engine/system_nodes/ 和 config/nodes/ 两个目录，
    # engine 内建目录优先，同 id 节点只保留首次出现的。
    # [AutoC 2026-08-30] 插件声明节点优先级最高（Paradox 式覆盖），
    # source 标记为 "plugin"（附带声明者插件名，便于 UI 区分）。
    from engine.faces.nodes import iter_declared_nodes
    from engine.builtin.agent_manage import ensure_worker_node_yaml
    ensure_worker_node_yaml(workspace_root)
    dirs = [
        (workspace_root / "engine" / "system_nodes", "system"),
        (workspace_root / "config" / "nodes", "user"),
    ]
    res = []
    seen_ids: set[str] = set()
    for entry in iter_declared_nodes():
        nid = entry["id"]
        if nid in seen_ids:
            continue
        seen_ids.add(nid)
        row = _node_row(nid, entry["data"], "plugin")
        row["plugin"] = entry["owner"]
        res.append(row)
    for nodes_dir, source in dirs:
        if not nodes_dir.exists():
            continue
        files = sorted(
            nodes_dir.glob("*.yaml"),
            key=lambda p: (not p.name.endswith(".local.yaml"), p.name),
        )
        for f in files:
            data = _read_yaml(f)
            nid = data.get("id", f.stem.removesuffix(".local"))
            if nid in seen_ids:
                continue
            seen_ids.add(nid)
            res.append(_node_row(nid, data, source))
    return res


def _resolve_node_path(workspace_root: Path, node_id: str) -> Path:
    """Resolve the file path for a node.

    [AutoC 2026-09-02] Plugin-declared nodes resolve to their declaration
    file inside the plugin package (e.g. engine/builtin/nodes/*.yaml);
    then fall back to system_nodes and config/nodes. Why first: after the
    system-node migration, plugin declarations are the authoritative
    source and the only place whose edit takes effect (on plugin reload).
    """
    from engine.faces.nodes import declared_node_path
    plugin_path = declared_node_path(node_id)
    if plugin_path:
        pp = Path(plugin_path)
        if pp.is_file():
            return pp
    sys_path = _safe_path(workspace_root / "engine" / "system_nodes", node_id, ".yaml")
    if sys_path.exists():
        return sys_path
    local_path = _safe_path(workspace_root / "config" / "nodes", node_id, ".local.yaml")
    if local_path.exists():
        return local_path
    return _safe_path(workspace_root / "config" / "nodes", node_id, ".yaml")


@router.get("/nodes/{node_id}/raw")
def get_node_raw(
    node_id: str,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, str]:
    p = _resolve_node_path(workspace_root, node_id)
    return _read_text(p)


@router.put("/nodes/{node_id}/raw")
def update_node_raw(
    node_id: str,
    payload: RawContent,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = _resolve_node_path(workspace_root, node_id)
    atomic_write_text(p, payload.content)
    return {"ok": True}


@router.post("/nodes")
def create_node(
    payload: NodeCreate,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = _safe_path(workspace_root / "config" / "nodes", payload.id, ".yaml")
    if p.exists():
        raise HTTPException(status_code=409, detail="Node already exists")
    atomic_write_text(p, payload.content)
    return {"ok": True}


@router.delete("/nodes/{node_id}")
def delete_node(node_id: str, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    # 插件声明节点不受此端点管理：删 config/nodes 下的文件不会影响声明，
    # 静默成功会误导。卸载或修改归属插件才是正确操作。
    from engine.faces.nodes import declared_node
    if declared_node(node_id) is not None:
        raise HTTPException(
            status_code=400,
            detail="node is declared by a plugin; manage it via the owning plugin",
        )
    p = _safe_path(workspace_root / "config" / "nodes", node_id, ".yaml")
    remove_file(p)
    return {"ok": True}

# ----- Runtime config -----
# ----- Config (data/config.yaml) -----
@router.get("/config/raw")
def get_config_raw(workspace_root: Path = Depends(get_workspace_root)) -> dict[str, str]:
    p = workspace_root / "data" / "config.yaml"
    return _read_text(p)


@router.put("/config/raw")
def update_config_raw(
    payload: RawContent,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = workspace_root / "data" / "config.yaml"
    atomic_write_text(p, payload.content)
    return {"ok": True}

# ----- Runtime -----
@router.get("/runtime/raw")
def get_runtime(workspace_root: Path = Depends(get_workspace_root)) -> dict[str, str]:
    p = workspace_root / "config" / "runtime.yaml"
    return _read_text(p)


@router.put("/runtime/raw")
def update_runtime(
    payload: RawContent,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = workspace_root / "config" / "runtime.yaml"
    atomic_write_text(p, payload.content)
    return {"ok": True}

# ----- Policy -----
@router.get("/policy/raw")
def get_policy(workspace_root: Path = Depends(get_workspace_root)) -> dict[str, str]:
    p = workspace_root / "data" / "policy.yaml"
    if not p.exists():
        p = workspace_root / "policy.example.yaml"
    return _read_text(p)


@router.put("/policy/raw")
def update_policy(
    payload: RawContent,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = workspace_root / "data" / "policy.yaml"
    atomic_write_text(p, payload.content)
    return {"ok": True}

# ----- Schedules -----
@router.get("/schedules/raw")
def get_schedules(workspace_root: Path = Depends(get_workspace_root)) -> dict[str, str]:
    p = workspace_root / "data" / "schedules.yaml"
    if not p.exists():
        return {"content": "schedules: []"}
    return _read_text(p)


@router.put("/schedules/raw")
def update_schedules(
    payload: RawContent,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = workspace_root / "data" / "schedules.yaml"
    atomic_write_text(p, payload.content)
    return {"ok": True}

# ----- Tools (external scripts) -----
@router.get("/tools")
def list_tools(workspace_root: Path = Depends(get_workspace_root)) -> list[dict[str, Any]]:
    tools_dir = workspace_root / "tools"
    if not tools_dir.exists():
        return []
    res = []
    for f in sorted(tools_dir.glob("*.py")):
        if f.name.startswith("_"):
            continue
        spec_data, timeout = _extract_tool_spec_ast(f)
        item: dict[str, Any] = {
            "name": f.stem,
            "file": f.name,
            "has_spec": spec_data is not None,
        }
        if spec_data:
            item["description"] = spec_data.get("description", "")
            item["input_schema"] = spec_data.get("input_schema", {})
        if timeout is not None:
            item["timeout_sec"] = timeout
        res.append(item)
    return res


@router.get("/tools/{name}/raw")
def get_tool_raw(name: str, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, str]:
    p = _safe_path(workspace_root / "tools", name, ".py")
    return _read_text(p)


@router.put("/tools/{name}/raw")
def update_tool_raw(
    name: str,
    payload: RawContent,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = _safe_path(workspace_root / "tools", name, ".py")
    atomic_write_text(p, payload.content)
    return {"ok": True}


@router.post("/tools")
def create_tool(
    payload: NodeCreate,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    p = _safe_path(workspace_root / "tools", payload.id, ".py")
    if p.exists():
        raise HTTPException(status_code=409, detail="Tool already exists")
    atomic_write_text(p, payload.content)
    return {"ok": True}


@router.delete("/tools/{name}")
def delete_tool(name: str, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    p = _safe_path(workspace_root / "tools", name, ".py")
    remove_file(p)
    return {"ok": True}

# ----- MCP Clients -----
# [AutoC 2026-08-27] 三个 mcp-clients 端点迁移到 engine/builtin/mcp 插件
# （mount="admin/config"，路径与响应形状不变），此处不再持有 MCP 专属代码。

# ----- All tool names (builtin + external) -----
@router.get("/all-tool-names")
def all_tool_names(workspace_root: Path = Depends(get_workspace_root)) -> list[str]:
    from toolbox.builtins import RESERVED_TOOL_NAMES
    builtin = set(RESERVED_TOOL_NAMES)
    # Also include tools registered but not in _RESERVED
    extra_builtins: set[str] = set()
    names = builtin | extra_builtins
    # Scan external tools
    tools_dir = workspace_root / "tools"
    if tools_dir.exists():
        for f in tools_dir.glob("*.py"):
            if f.name.startswith("_"):
                continue
            spec, _ = _extract_tool_spec_ast(f)
            if spec and isinstance(spec.get("name"), str):
                names.add(spec["name"])
    return sorted(names)
