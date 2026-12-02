"""/v1/admin/config/prompts/*：提示词预设、片段、节点绑定与拼装预览。

- 解析、校验、来源优先级都来自 engine/prompt_presets.py（与引擎加载同一套：插件声明 > 私有 > 模板）。
- 只写私有文件：预设 ``config/prompts/<id>.yaml``、片段 ``config/prompts/fragments/<name>.md``；
  「恢复默认」= 删私有文件。插件声明的预设只读（复制为自定义后再改）。
- 写入只经 clonoth_fs，由 supervisor/config_audit.py 的中间件记审计（本前缀在 AUDITED_PREFIXES 内）。
- 并发：读接口返回 ``revision``（当前生效内容的指纹，不存在为 ""），写接口带回；与磁盘不一致返回 409。
- 预览在本进程调用引擎唯一拼装入口 ``assemble_initial_messages(preview=True)``；supervisor 也挂了
  prompt_sections face（supervisor/state.py），section render 以只读方式运行。插件 target 的预设
  （如 draw.planner）调用该 target 注册的 preview（与插件运行时同一个拼装入口）。
- 插件 target 的片段位可声明必需占位符：保存预设、保存片段时检查（missing_placeholders），缺了返回 422。
- 导入酒馆预设：``POST /prompts/import`` 用 engine/prompt_presets_st.py 一次性转换成 A 的预设，
  dry_run 只返回转换结果、报告与校验结果；确认后写私有文件（id 已存在 409），可选同时换绑节点。
"""
from __future__ import annotations

from pathlib import Path
from typing import Any

import json

import yaml
from fastapi import APIRouter, Depends, HTTPException, Query
from pydantic import BaseModel

from clonoth_fs import atomic_write_text, remove_file
from clonoth_runtime import load_runtime_config
from engine.node import NodeConfigError, load_node
from engine.prompt import node_preset_id
from engine.prompt_presets import (
    FRAGMENT_RE,
    PRESET_ID_RE,
    TARGET_NODE,
    Preset,
    PresetError,
    SourceInfo,
    dump_preset,
    fragment_path,
    fragment_references,
    fragment_source,
    iter_fragment_names,
    iter_preset_ids,
    iter_target_specs,
    load_preset,
    missing_placeholders,
    node_target,
    parse_preset,
    preset_path,
    preset_source,
    read_fragment,
    resolve_fragment,
    revision_of,
)

from ..state import SupervisorState
from ._deps import get_state, get_workspace_root

router = APIRouter(prefix="/v1/admin/config")

# 与本路由的固定路径同名的 id 不能做预设 id（否则 /prompts/{id} 无法访问）。
RESERVED_PRESET_IDS = frozenset({"targets", "fragments", "preview", "import"})


class PresetWrite(BaseModel):
    revision: str
    preset: dict[str, Any] | None = None
    raw: str | None = None


class PresetCopy(BaseModel):
    new_id: str
    name: str | None = None


class FragmentWrite(BaseModel):
    revision: str
    content: str


class NodePresetWrite(BaseModel):
    revision: str
    preset: str = ""


class ImportBind(BaseModel):
    node_id: str
    revision: str


class ImportRequest(BaseModel):
    source: dict[str, Any] | str          # 酒馆预设 JSON（对象或原文）
    preset_id: str
    name: str = ""
    target: str = TARGET_NODE
    dry_run: bool = True
    bind: ImportBind | None = None        # 保存后把这个节点换绑到新预设


class PreviewRequest(BaseModel):
    node_id: str
    preset_id: str | None = None
    preset: dict[str, Any] | None = None
    raw: str | None = None
    fragments: dict[str, str] | None = None
    session_id: str | None = None
    sample_input: str = ""


# ----- 公共 -----

def _bad(status: int, message: str, **extra: Any) -> HTTPException:
    return HTTPException(status_code=status, detail={"message": message, **extra})


def _check_revision(current: str, given: str) -> None:
    if current != given:
        raise _bad(409, "内容已被修改，请重新读取后再保存", revision=current)


def _valid_preset_id(pid: str) -> str:
    pid = (pid or "").strip()
    if not PRESET_ID_RE.match(pid) or pid in RESERVED_PRESET_IDS:
        raise _bad(400, f"预设 id {pid!r} 不合法")
    return pid


def _valid_fragment_name(name: str) -> str:
    if not FRAGMENT_RE.match(name or ""):
        raise _bad(400, f"片段名 {name!r} 不合法")
    return name


def _source_fields(src: SourceInfo) -> dict[str, Any]:
    return {"source": src.kind, "owner": src.owner, "path": src.path, "revision": src.revision,
            "has_template": src.has_template, "has_private": src.has_private}


def _parse_draft(data: dict[str, Any] | None, raw: str | None, pid: str) -> tuple[dict[str, Any], Preset, str | None]:
    """请求里的预设草稿（结构化或原文二选一）→ (映射, 校验后的 Preset, 原文或 None)。"""
    if (data is None) == (raw is None):
        raise _bad(400, "preset 与 raw 必须二选一")
    if raw is not None:
        try:
            data = yaml.safe_load(raw)
        except yaml.YAMLError as exc:
            raise _bad(422, f"YAML 解析失败：{exc}") from exc
        if not isinstance(data, dict):
            raise _bad(422, "预设原文必须是 YAML 映射")
    data = dict(data or {})
    data.setdefault("id", pid)
    try:
        preset = parse_preset(data, preset_id=pid, source=f"预设 {pid}")
    except PresetError as exc:
        raise _bad(422, str(exc)) from exc
    return data, preset, raw


def _missing_fragments(root: Path, preset: Preset, drafts: dict[str, str] | None = None) -> list[str]:
    missing = []
    for name in preset.fragment_names():
        if name not in (drafts or {}):
            try:
                resolve_fragment(root, name)
            except PresetError:
                missing.append(name)
    return sorted(set(missing))


def _placeholder_problems(root: Path, preset: Preset, drafts: dict[str, str] | None = None) -> list[str]:
    """片段位声明的必需占位符（插件 target）；不存在的片段由 _missing_fragments 报，这里跳过。"""
    missing = set(_missing_fragments(root, preset, drafts))

    def read_text(name: str) -> str | None:
        if drafts and name in drafts:
            return drafts[name]
        return None if name in missing else read_fragment(root, name)[1]

    return missing_placeholders(preset, read_text)


def _section_warnings(preset: Preset) -> list[str]:
    from engine.faces.prompt_sections import prompt_section_registry

    known = {s["name"] for s in prompt_section_registry.list_sections("static")}
    return [f"section 槽位 {e.slot} 当前没有已注册的静态 section（渲染为空）"
            for e in preset.entries if e.section and e.section not in known]


# ----- 节点与绑定 -----

def _node_ids(root: Path) -> list[str]:
    from engine.faces.nodes import iter_declared_nodes

    ids = [row["id"] for row in iter_declared_nodes()]
    nodes_dir = root / "config" / "nodes"
    if nodes_dir.is_dir():
        ids += [f.name[: -len(".yaml")].removesuffix(".local") for f in nodes_dir.glob("*.yaml")]
    return sorted(dict.fromkeys(ids))


def _node_file(root: Path, node_id: str) -> tuple[Path, bool]:
    """(节点定义文件, 是否插件声明)。与 /nodes/{id}/raw 用同一个解析函数。"""
    from engine.faces.nodes import declared_node

    from .admin_config import _resolve_node_path

    return _resolve_node_path(root, node_id), declared_node(node_id) is not None


def _bindings(root: Path) -> list[dict[str, Any]]:
    rows = []
    for nid in _node_ids(root):
        path, declared = _node_file(root, nid)
        row: dict[str, Any] = {"node_id": nid, "editable": not declared, "target": node_target(nid),
                               "revision": revision_of(path.read_text(encoding="utf-8") if path.is_file() else None)}
        try:
            node = load_node(root, nid)
        except NodeConfigError as exc:
            rows.append({**row, "name": nid, "preset": "", "explicit": False, "error": str(exc)})
            continue
        if node is None or node.type != "ai":
            continue
        rows.append({**row, "name": node.name or nid, "preset": node_preset_id(node), "explicit": bool(node.preset)})
    return rows


def _bound_nodes(bindings: list[dict[str, Any]], pid: str) -> list[str]:
    return [b["node_id"] for b in bindings if b.get("preset") == pid]


def _with_preset(text: str, node_id: str, preset: str) -> str:
    """只改节点 YAML 顶层的 ``preset:`` 一行（缺省绑定 = 删掉这一行），其余文本原样保留。"""
    lines = text.splitlines(keepends=True)
    if lines and not lines[-1].endswith("\n"):
        lines[-1] += "\n"
    kept = [ln for ln in lines if not ln.startswith("preset:")]
    if preset and preset != node_id:
        at = next((i + 1 for i, ln in enumerate(kept) if ln.startswith("id:")), 0)
        kept.insert(at, f"preset: {preset}\n")
    return "".join(kept)


@router.put("/nodes/{node_id}/preset")
def set_node_preset(
    node_id: str,
    payload: NodePresetWrite,
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    """换绑：只改节点 YAML 的 preset 字段；不动预设内容，下一次新请求生效。"""
    return _bind_node(workspace_root, node_id, payload.preset, payload.revision)


def _bind_node(workspace_root: Path, node_id: str, preset_id: str, revision: str) -> dict[str, Any]:
    path, declared = _node_file(workspace_root, node_id)
    if declared:
        raise _bad(400, "插件声明的节点不能在这里换绑，请修改所属插件")
    if not path.is_file():
        raise _bad(404, f"节点 {node_id} 不存在")
    text = path.read_text(encoding="utf-8")
    _check_revision(revision_of(text), revision)
    target = (preset_id or "").strip() or node_id
    try:
        preset = load_preset(workspace_root, _valid_preset_id(target))
    except PresetError as exc:
        raise _bad(422, str(exc)) from exc
    want = node_target(node_id)
    if preset.target != want:
        raise _bad(422, f"预设 {target} 的 target 是 {preset.target}，节点 {node_id} 需要 target {want} 的预设")
    new_text = _with_preset(text, node_id, target)
    data = yaml.safe_load(new_text)
    if not isinstance(data, dict) or str(data.get("preset") or node_id) != target:
        raise _bad(422, "节点 YAML 结构无法安全改写 preset 字段，请在原文中修改")
    atomic_write_text(path, new_text)
    return {"ok": True, "node_id": node_id, "preset": target, "revision": revision_of(new_text)}


# ----- 预设：列表 / 词表 / 片段（固定路径先于 /prompts/{preset_id} 注册）-----

@router.get("/prompts")
def list_presets(workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    bindings = _bindings(workspace_root)
    presets = []
    for pid in iter_preset_ids(workspace_root):
        src = preset_source(workspace_root, pid)
        row: dict[str, Any] = {"id": pid, **_source_fields(src), "bound_nodes": _bound_nodes(bindings, pid)}
        try:
            preset = load_preset(workspace_root, pid)
            row.update(name=preset.name, target=preset.target, error=None)
        except PresetError as exc:
            row.update(name=pid, target="", error=str(exc))
        presets.append(row)
    return {"presets": presets, "bindings": bindings}


@router.get("/prompts/targets")
def list_targets() -> dict[str, Any]:
    from engine.faces.prompt_sections import prompt_section_registry

    static = [{"name": s["name"], "order": s["order"]} for s in prompt_section_registry.list_sections("static")]
    dynamic = [{"name": s["name"], "order": s["order"]} for s in prompt_section_registry.list_sections("dynamic")]
    targets = {name: {**spec, "sections": static if name == TARGET_NODE else [],
                      "dynamic_sections": dynamic if name == TARGET_NODE else []}
               for name, spec in iter_target_specs().items()}
    return {"targets": targets}


@router.get("/prompts/fragments")
def list_fragments(workspace_root: Path = Depends(get_workspace_root)) -> list[dict[str, Any]]:
    refs = fragment_references(workspace_root)
    names = sorted(set(iter_fragment_names(workspace_root)) | set(refs))
    rows = []
    for name in names:
        src = fragment_source(workspace_root, name)
        rows.append({"name": name, **_source_fields(src), "referenced_by": refs.get(name, [])})
    return rows


@router.get("/prompts/fragments/{name:path}")
def get_fragment(name: str, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    src = fragment_source(workspace_root, _valid_fragment_name(name))
    if src.kind == "missing":
        raise _bad(404, f"片段 {name} 不存在")
    return {"name": name, **_source_fields(src), "content": src.text,
            "referenced_by": fragment_references(workspace_root).get(name, [])}


@router.put("/prompts/fragments/{name:path}")
def put_fragment(name: str, payload: FragmentWrite, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    src = fragment_source(workspace_root, _valid_fragment_name(name))
    _check_revision(src.revision, payload.revision)
    problems: list[str] = []
    for pid in fragment_references(workspace_root).get(name, []):
        problems += _placeholder_problems(workspace_root, load_preset(workspace_root, pid), {name: payload.content})
    if problems:
        raise _bad(422, "；".join(dict.fromkeys(problems)), placeholders=list(dict.fromkeys(problems)))
    target = fragment_path(workspace_root, name)
    atomic_write_text(target, payload.content)
    return {"ok": True, "name": name, "source": "private", "revision": revision_of(payload.content)}


@router.delete("/prompts/fragments/{name:path}")
def delete_fragment(
    name: str,
    revision: str = Query(...),
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    """删私有片段：有模板即「恢复默认」；没有模板且仍被预设引用时拒绝。"""
    src = fragment_source(workspace_root, _valid_fragment_name(name))
    if not src.has_private:
        raise _bad(404, f"片段 {name} 没有私有文件")
    _check_revision(src.revision, revision)
    users = fragment_references(workspace_root).get(name, [])
    if not src.has_template and users:
        raise _bad(409, f"片段 {name} 仍被预设引用，删除后它们将无法加载", referenced_by=users)
    remove_file(fragment_path(workspace_root, name))
    after = fragment_source(workspace_root, name)
    return {"ok": True, "name": name, "source": after.kind, "revision": after.revision}


# ----- 预览 -----

def _latest_task_context(st: SupervisorState, session_id: str, node_id: str) -> dict[str, Any]:
    """该会话最近一个同节点任务的 task_context（路由提示等决定 section 是否渲染）；没有则为空。"""
    tasks = [t for t in list(st.tasks.values()) if t.session_id == session_id and t.node_id == node_id]
    if not tasks:
        return {}
    latest = max(tasks, key=lambda t: t.updated_at or t.created_at)
    ctx = (latest.input or {}).get("task_context")
    return dict(ctx) if isinstance(ctx, dict) else {}


def _segment_rows(messages: list[dict[str, Any]], segments: list[Any]) -> list[dict[str, Any]]:
    from engine.context_window.meter import text_tokens
    from engine.prompt_segments import message_text

    texts = [message_text(m) for m in messages]
    rows = []
    for seg in segments:
        row = seg.to_dict()
        row.pop("sha1", None)
        row.pop("preview", None)
        if seg.range is not None and seg.message_index is not None:
            start, end = seg.range
            row["tokens_est"] = text_tokens(texts[seg.message_index][start:end])
        rows.append(row)
    return rows


def _node_preview(st: SupervisorState, root: Path, node: Any, draft: Preset, payload: "PreviewRequest",
                  session_id: str) -> tuple[list[dict[str, Any]], list[Any]]:
    from engine.conversation_store import ConversationStore
    from engine.inference.message_assembly import assemble_initial_messages
    from engine.runner import session_history

    history: list[dict[str, Any]] = []
    task_context: dict[str, Any] = {}
    workspace_name, workspace = "", None
    if session_id:
        history = session_history(ConversationStore(root / "data" / "conversations").load(session_id))
        task_context = _latest_task_context(st, session_id, node.id)
        ws = st.get_session_workspace(session_id) or {}
        workspace_name = str(ws.get("name") or "").strip()
        ws_path = Path(str(ws["path"])).resolve() if ws.get("path") else None
        workspace = ws_path if ws_path is not None and ws_path.is_dir() else None
    assembly = assemble_initial_messages(
        workspace_root=root, runtime_cfg=load_runtime_config(root), node=node, instruction=payload.sample_input,
        history=history, task_context=task_context, session_id=session_id, workspace_name=workspace_name,
        workspace=workspace, preset=draft, fragments=payload.fragments, preview=True,
    )
    return assembly.messages, assembly.segments


@router.post("/prompts/preview")
def preview(
    payload: PreviewRequest,
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """用合成上下文（示例输入或某会话的真实历史，只读）调用唯一拼装入口，返回消息与来源段。"""
    from engine.context_window.meter import message_tokens
    from engine.conversation_store import is_dynamic_context
    from engine.prompt_segments import flatten, message_text, summarize

    root = Path(st.workspace_root)
    try:
        node = load_node(root, payload.node_id)
    except NodeConfigError as exc:
        raise _bad(422, str(exc)) from exc
    if node is None or node.type != "ai":
        raise _bad(404, f"AI 节点 {payload.node_id} 不存在")
    draft: Preset | None = None
    pid = _valid_preset_id(payload.preset_id or node_preset_id(node))
    if payload.preset is not None or payload.raw is not None:
        _data, draft, _raw = _parse_draft(payload.preset, payload.raw, pid)
    else:
        try:
            draft = load_preset(root, pid)
        except PresetError as exc:
            raise _bad(422, str(exc)) from exc
    want = node_target(node.id)
    if draft.target != want:
        raise _bad(422, f"预设 {pid} 的 target 是 {draft.target}，节点 {node.id} 需要 target {want} 的预设")
    for name in payload.fragments or {}:
        _valid_fragment_name(name)

    session_id = (payload.session_id or "").strip()
    try:
        if draft.target == TARGET_NODE:
            assembled, segments = _node_preview(st, root, node, draft, payload, session_id)
        else:
            from engine.faces.prompts import declared_target

            assembled = declared_target(draft.target)["preview"](
                root, node=node, preset=draft, fragments=payload.fragments, sample_input=payload.sample_input)
            segments = flatten(assembled)
    except PresetError as exc:
        raise _bad(422, str(exc)) from exc

    messages = [
        {"index": i, "role": m.get("role"), "content": message_text(m), "multimodal": isinstance(m.get("content"), list),
         "dynamic": is_dynamic_context(m), "chars": len(message_text(m)), "tokens_est": message_tokens(m)}
        for i, m in enumerate(assembled)
    ]
    return {
        "node_id": node.id,
        "preset": {"id": draft.id, "name": draft.name, "draft": payload.preset is not None or payload.raw is not None,
                   "merge_adjacent_roles": draft.merge_adjacent_roles},
        "session_id": session_id,
        "messages": messages,
        "segments": _segment_rows(assembled, segments),
        "summary": {**summarize(segments), "messages": len(messages),
                    "tokens_est": sum(m["tokens_est"] for m in messages)},
        "warnings": _section_warnings(draft) + _placeholder_problems(root, draft, payload.fragments),
        "tools": {
            "included": False,
            "tool_mode": node.tool_mode,
            "tool_access": {"mode": node.tool_access.mode, "allow": list(node.tool_access.allow)},
            "note": "工具定义由 engine 进程按 tool_mode 在请求时序列化（非 native 模式会并入第一条 system 消息），预览未包含",
        },
    }


# ----- 单个预设（参数路径放最后）-----

# ----- 导入酒馆预设（固定路径先于 /prompts/{preset_id}）-----

@router.post("/prompts/import")
def import_st_preset(payload: ImportRequest, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    """酒馆 Chat Completion 预设 → A 预设（一次性转换）。

    dry_run：返回 {preset, raw, report, error, exists}，校验失败只在 error 里报告；
    保存：id 已存在 409，校验失败 422，写 config/prompts/<id>.yaml，bind 给出时再换绑节点。
    """
    from engine.prompt_presets_st import StImportError, convert_st_preset

    pid = _valid_preset_id(payload.preset_id)
    target = (payload.target or TARGET_NODE).strip()
    specs = iter_target_specs()
    if target not in specs:
        raise _bad(400, f"未知 target {target!r}（可用 {', '.join(specs)}）")
    source: Any = payload.source
    if isinstance(source, str):
        try:
            source = json.loads(source)
        except json.JSONDecodeError as exc:
            raise _bad(422, f"JSON 解析失败：{exc}") from exc
    try:
        result = convert_st_preset(source, preset_id=pid, name=(payload.name or "").strip(), target=target,
                                   target_slots=None if target == TARGET_NODE else list(specs[target].get("slots") or []))
    except StImportError as exc:
        raise _bad(422, str(exc)) from exc
    text = dump_preset(result.preset)
    error: str | None = None
    try:
        preset = parse_preset(result.preset, preset_id=pid, source=f"导入的预设 {pid}")
        missing = _missing_fragments(workspace_root, preset)
        if missing:
            error = f"引用的片段不存在：{', '.join(missing)}"
    except PresetError as exc:
        error = str(exc)
    exists = preset_source(workspace_root, pid).kind != "missing"
    if payload.dry_run:
        return {"ok": error is None and not exists, "preset": result.preset, "raw": text, "report": result.report(),
                "error": error, "exists": exists}
    if exists:
        raise _bad(409, f"预设 {pid} 已存在，请换一个 id")
    if error is not None:
        raise _bad(422, error, report=result.report())
    if payload.bind is not None:  # 先检查换绑能否成功，避免预设写了、绑定却失败
        _check_bindable(workspace_root, payload.bind, target)
    atomic_write_text(preset_path(workspace_root, pid), text)
    row: dict[str, Any] = {"ok": True, "id": pid, "source": "private", "revision": revision_of(text), "bound": None}
    if payload.bind is not None:
        row["bound"] = _bind_node(workspace_root, payload.bind.node_id, pid, payload.bind.revision)
    return row


def _check_bindable(workspace_root: Path, bind: ImportBind, target: str) -> None:
    path, declared = _node_file(workspace_root, bind.node_id)
    if declared:
        raise _bad(400, "插件声明的节点不能在这里换绑，请修改所属插件")
    if not path.is_file():
        raise _bad(404, f"节点 {bind.node_id} 不存在")
    _check_revision(revision_of(path.read_text(encoding="utf-8")), bind.revision)
    if node_target(bind.node_id) != target:
        raise _bad(422, f"节点 {bind.node_id} 需要 target {node_target(bind.node_id)} 的预设，导入的是 {target}")


@router.get("/prompts/{preset_id}")
def get_preset(preset_id: str, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    pid = _valid_preset_id(preset_id)
    src = preset_source(workspace_root, pid)
    if src.kind == "missing":
        raise _bad(404, f"预设 {pid} 不存在")
    try:
        data = yaml.safe_load(src.text or "")
    except yaml.YAMLError:
        data = None
    row: dict[str, Any] = {"id": pid, **_source_fields(src), "raw": src.text,
                           "preset": data if isinstance(data, dict) else None,
                           "bound_nodes": _bound_nodes(_bindings(workspace_root), pid)}
    try:
        preset = load_preset(workspace_root, pid)
        row.update(name=preset.name, target=preset.target, error=None, merge_adjacent_roles=preset.merge_adjacent_roles,
                   missing_fragments=_missing_fragments(workspace_root, preset),
                   warnings=_section_warnings(preset) + _placeholder_problems(workspace_root, preset))
    except PresetError as exc:
        row.update(name=pid, target="", error=str(exc), missing_fragments=[], warnings=[])
    return row


@router.put("/prompts/{preset_id}")
def put_preset(preset_id: str, payload: PresetWrite, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    """写私有文件（结构化 preset 或原文 raw 二选一，同一套校验）；模板与插件文件不动。"""
    pid = _valid_preset_id(preset_id)
    src = preset_source(workspace_root, pid)
    if src.kind == "plugin":
        raise _bad(400, f"预设 {pid} 由插件 {src.owner} 声明，只读；请复制为自定义后修改")
    _check_revision(src.revision, payload.revision)
    data, preset, raw = _parse_draft(payload.preset, payload.raw, pid)
    missing = _missing_fragments(workspace_root, preset)
    if missing:
        raise _bad(422, f"引用的片段不存在：{', '.join(missing)}（先创建片段）", missing_fragments=missing)
    problems = _placeholder_problems(workspace_root, preset)
    if problems:
        raise _bad(422, "；".join(problems), placeholders=problems)
    text = raw if raw is not None else dump_preset({"id": pid, **{k: v for k, v in data.items() if k != "id"}})
    atomic_write_text(preset_path(workspace_root, pid), text)
    return {"ok": True, "id": pid, "source": "private", "revision": revision_of(text),
            "warnings": _section_warnings(preset)}


@router.delete("/prompts/{preset_id}")
def delete_preset(
    preset_id: str,
    revision: str = Query(...),
    workspace_root: Path = Depends(get_workspace_root),
) -> dict[str, Any]:
    """删私有文件：有模板即「恢复默认」；没有模板时等于删除，被节点绑定则拒绝并列出节点。"""
    pid = _valid_preset_id(preset_id)
    src = preset_source(workspace_root, pid)
    if src.kind == "plugin":
        raise _bad(400, f"预设 {pid} 由插件 {src.owner} 声明，只读")
    if not src.has_private:
        raise _bad(404, f"预设 {pid} 没有私有文件")
    _check_revision(src.revision, revision)
    bound = _bound_nodes(_bindings(workspace_root), pid)
    if not src.has_template and bound:
        raise _bad(409, f"预设 {pid} 仍被节点绑定，请先换绑", bound_nodes=bound)
    remove_file(preset_path(workspace_root, pid))
    after = preset_source(workspace_root, pid)
    return {"ok": True, "id": pid, "source": after.kind, "revision": after.revision}


@router.post("/prompts/{preset_id}/copy")
def copy_preset(preset_id: str, payload: PresetCopy, workspace_root: Path = Depends(get_workspace_root)) -> dict[str, Any]:
    """复制为新 id 的私有预设（插件预设也可复制，即「复制为自定义」）。"""
    pid = _valid_preset_id(preset_id)
    new_id = _valid_preset_id(payload.new_id)
    if preset_source(workspace_root, new_id).kind != "missing":
        raise _bad(409, f"预设 {new_id} 已存在")
    try:
        source = load_preset(workspace_root, pid)
    except PresetError as exc:
        raise _bad(404 if preset_source(workspace_root, pid).kind == "missing" else 422, str(exc)) from exc
    data = yaml.safe_load(preset_source(workspace_root, pid).text or "") or {}
    data = {"id": new_id, "name": (payload.name or "").strip() or f"{source.name}（副本）",
            **{k: v for k, v in data.items() if k not in ("id", "name")}}
    _data, _preset, _raw = _parse_draft(data, None, new_id)
    text = dump_preset(data)
    atomic_write_text(preset_path(workspace_root, new_id), text)
    return {"ok": True, "id": new_id, "source": "private", "revision": revision_of(text)}
