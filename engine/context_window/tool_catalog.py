"""tool_catalog: skeleton tool schemas + tool_help.

Decided once when a task builds its tool list (build_node_tool_specs); the
tools stay the same for the whole task and across tasks of the same node with
the same registry. Folded tools remain authorized and callable; the model asks
tool_help for their full definitions.
"""
from __future__ import annotations

import json
import re
from typing import Any

from clonoth_runtime import DEFAULT_RUNTIME_CONFIG

TOOL_NAME = "tool_help"
HELP_MAX_TOOLS = 8
HELP_MAX_CHARS = 24000
_DESC_CHARS = 160
_ENUM_MAX = 8
_HELP_HINT = " (Skeleton schema; full parameters: tool_help.)"
_SENTENCE_END = re.compile(r"(?<=[.!?。！？])\s|\n")


def _defaults() -> dict[str, Any]:
    return DEFAULT_RUNTIME_CONFIG["engine"]["tool_catalog"]


def catalog_mode(node: Any, cfg: Any) -> tuple[str, int]:
    section = ((cfg or {}).get("engine") or {}).get("tool_catalog") if isinstance(cfg, dict) else None
    section = section if isinstance(section, dict) else {}
    mode = str(getattr(node, "tool_catalog", "") or section.get("mode") or _defaults()["mode"]).strip().lower()
    if mode not in {"off", "auto", "on"}:
        mode = _defaults()["mode"]
    try:
        threshold = int(section.get("auto_threshold_chars", _defaults()["auto_threshold_chars"]))
    except (TypeError, ValueError):
        threshold = _defaults()["auto_threshold_chars"]
    return mode, max(0, threshold)


def _first_sentence(text: str) -> str:
    text = str(text or "").strip()
    head = _SENTENCE_END.split(text, 1)[0].strip()
    return head[:_DESC_CHARS]


def _skeleton_property(prop: Any) -> dict[str, Any]:
    if not isinstance(prop, dict):
        return {}
    out: dict[str, Any] = {}
    if "type" in prop:
        out["type"] = prop["type"]
    enum = prop.get("enum")
    if isinstance(enum, list) and len(enum) <= _ENUM_MAX:
        out["enum"] = enum
    return out


def skeleton(tool: dict[str, Any]) -> dict[str, Any]:
    """Top level keeps property names/types, short enums, required; nested schemas keep only type."""
    fn = tool["function"]
    params = fn.get("parameters") if isinstance(fn.get("parameters"), dict) else {}
    props = params.get("properties") if isinstance(params.get("properties"), dict) else {}
    out_params: dict[str, Any] = {"type": params.get("type", "object"),
                                  "properties": {k: _skeleton_property(v) for k, v in props.items()}}
    if isinstance(params.get("required"), list):
        out_params["required"] = list(params["required"])
    return {"type": "function", "function": {
        "name": fn["name"],
        "description": _first_sentence(fn.get("description", "")) + _HELP_HINT,
        "parameters": out_params,
    }}


def _size(tool: dict[str, Any]) -> int:
    return len(json.dumps(tool, ensure_ascii=False))


def apply_catalog(node: Any, cfg: Any, tools: list[dict[str, Any]],
                  sources: dict[str, str] | None = None) -> tuple[list[dict[str, Any]], bool]:
    """(tools, folded): ``tools`` are the node's real tools in OpenAI format, in order."""
    mode, threshold = catalog_mode(node, cfg)
    if mode == "off" or not tools:
        return tools, False
    expand = set(getattr(node, "tool_catalog_expand", None) or [])
    names = [t["function"]["name"] for t in tools]
    sizes = [_size(t) for t in tools]
    candidates = [i for i, name in enumerate(names) if name not in expand]
    if mode == "on":
        fold = set(candidates)
    else:
        total = sum(sizes)
        if total <= threshold:
            return tools, False
        sources = sources or {}
        # MCP first, then the rest; largest first within each group; name breaks ties.
        order = sorted(candidates, key=lambda i: (sources.get(names[i]) != "mcp", -sizes[i], names[i]))
        fold = set()
        for i in order:
            if total <= threshold:
                break
            total -= sizes[i] - _size(skeleton(tools[i]))
            fold.add(i)
    if not fold:
        return tools, False
    return [skeleton(t) if i in fold else t for i, t in enumerate(tools)], True


def tool_spec() -> dict[str, Any]:
    return {
        "type": "function",
        "function": {
            "name": TOOL_NAME,
            "description": (
                "Return the full definitions (description and parameter schema) of tools shown "
                f"with a skeleton schema. Up to {HELP_MAX_TOOLS} names per call."
            ),
            "parameters": {
                "type": "object",
                "properties": {"names": {"type": "array", "items": {"type": "string"}}},
                "required": ["names"],
            },
        },
    }


def tool_help(full_specs: list[dict[str, Any]], names: Any) -> dict[str, Any]:
    """Full specs for ``names`` among ``full_specs`` (the node's authorized, visible tools)."""
    by_name = {t["function"]["name"]: t for t in full_specs}
    requested = [str(n).strip() for n in (names if isinstance(names, list) else [names]) if str(n).strip()]
    tools: list[dict[str, Any]] = []
    unknown: list[str] = []
    skipped: list[str] = []
    used = 0
    for name in dict.fromkeys(requested):
        spec = by_name.get(name)
        if spec is None:
            unknown.append(name)
            continue
        size = _size(spec)
        if len(tools) >= HELP_MAX_TOOLS or used + size > HELP_MAX_CHARS:
            skipped.append(name)
            continue
        tools.append(spec["function"])
        used += size
    result: dict[str, Any] = {"ok": True, "tools": tools}
    if unknown:
        result["unknown_names"] = unknown
    if skipped:
        result["not_returned"] = skipped
        result["note"] = f"At most {HELP_MAX_TOOLS} tools / {HELP_MAX_CHARS} chars per call; ask again for these."
    return result


def handle(ls: Any, args: dict[str, Any]) -> dict[str, Any]:
    from engine.inference.pseudo_tools import node_full_tools

    return tool_help(node_full_tools(ls.registry, ls.node, ls.rctx.workspace_root), args.get("names"))
