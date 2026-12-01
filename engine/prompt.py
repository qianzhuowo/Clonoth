from __future__ import annotations

import locale
import logging
# 2026-05-14: adapters/ is now a project directory, so this module aliases the
# standard-library platform import explicitly. This keeps OS metadata collection
# using the stdlib API while avoiding confusion with project-local modules.
import platform as _stdlib_platform
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .node import Node
from .prompt_presets import Preset, load_preset, read_fragment
from .prompt_segments import SegmentedText

logger = logging.getLogger(__name__)

INSTRUCTION_VAR = "{{instruction}}"
# 渲染后条目消息上的内部键：scope: dynamic 的条目不放在前缀里，而是进本轮 Dynamic_N（message_assembly）。
PROMPT_DYNAMIC_KEY = "_prompt_dynamic"


def node_preset_id(node: Node) -> str:
    """节点绑定的预设：``preset`` 字段，缺省为与节点同 id 的预设。"""
    return node.preset or node.id


def _render_pieces(src: SegmentedText, variables: dict[str, str], *, scope: str) -> SegmentedText:
    """逐片替换变量；``{{instruction}}`` 把所在片切成「前文 / turn_input / 后文」三段（变量存在时）。"""
    out = SegmentedText(scope=scope)
    instruction = variables.get("instruction")
    for p in src.pieces:
        chunks = p.text.split(INSTRUCTION_VAR) if instruction is not None else [p.text]
        for i, chunk in enumerate(chunks):
            if i:
                out.add("turn_input", instruction, label="本轮输入", owner=p.owner, ref={})
            out.add(p.kind, _render_variables(chunk, variables), label=p.label, owner=p.owner, ref=p.ref)
    return out


def _render_variables(text: str, variables: dict[str, str]) -> str:
    """替换 {{key}} 占位符。未匹配的保留原样。"""
    def _repl(m: re.Match) -> str:
        key = m.group(1).strip()
        return variables.get(key, m.group(0))
    return re.sub(r'\{\{(\w+)\}\}', _repl, text)


def _build_variables(
    workspace_root: Path,
    node: Node,
    variables: dict[str, str] | None = None,
) -> dict[str, str]:
    """Build merged template variable dict for prompt rendering."""
    merged: dict[str, str] = {}
    if variables:
        merged.update(variables)
    merged.setdefault("node_id", node.id)
    merged.setdefault("node_name", node.name)
    merged.setdefault("now", datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M UTC"))
    merged.setdefault("default_language", "zh-CN")
    merged.setdefault("workspace_root", str(workspace_root.resolve()))
    merged.setdefault("os_name", _stdlib_platform.system())
    merged.setdefault("os_version", _stdlib_platform.version())
    merged.setdefault("timezone", str(datetime.now().astimezone().tzinfo or "UTC"))
    merged.setdefault("user_language", locale.getdefaultlocale()[0] or "en_US")
    return merged


def assemble_prompt(
    workspace_root: Path,
    node: Node,
    *,
    variables: dict[str, str] | None = None,
    preset: Preset | None = None,
    fragments: dict[str, str] | None = None,
) -> list[dict[str, Any]]:
    """渲染节点绑定的预设，返回按条目顺序的版式列表（message_assembly 消费）。

    - 每个启用的文本条目各自成一条消息（相邻同角色不合并），带 ``_segments``，
      ref = {preset, entry_id}；片段条目另带 fragment/file/private；可带 ``depth``。
    - ``scope: dynamic`` 的条目带 PROMPT_DYNAMIC_KEY=<entry_id>，由拼装放进本轮 Dynamic_N。
    - 槽位原样输出为 ``{"slot": "history"}`` / ``{"slot": "section:<name>"}``。

    preset / fragments 供预览与迁移自检传入草稿（不读盘）；缺省读 node 绑定的预设与片段文件。
    预设或片段缺失、校验失败时抛 PresetError。
    """
    preset = preset or load_preset(workspace_root, node_preset_id(node))
    merged = _build_variables(workspace_root, node, variables)
    out: list[dict[str, Any]] = []
    for entry in preset.entries:
        if entry.is_slot:
            out.append({"slot": entry.slot})
            continue
        if not entry.enabled:
            continue
        ref: dict[str, Any] = {"preset": preset.id, "entry_id": entry.id}
        if entry.fragment is not None:
            kind = "fragment"
            if fragments is not None and entry.fragment in fragments:
                text = fragments[entry.fragment]
                ref.update(fragment=entry.fragment, draft=True)
            else:
                res, text = read_fragment(workspace_root, entry.fragment)
                ref.update(fragment=entry.fragment, file=str(res.path), private=not res.from_template)
        else:
            kind, text = "preset_entry", entry.content or ""
        raw = SegmentedText()
        raw.add(kind, text.strip(), label=entry.name, owner=preset.id, ref=ref)
        rendered = _render_pieces(raw, merged, scope=entry.scope)
        if not rendered.text.strip():
            continue
        message = rendered.message(entry.role)
        if entry.scope == "dynamic":
            message[PROMPT_DYNAMIC_KEY] = entry.id
        if entry.depth is not None:
            message["depth"] = entry.depth
        out.append(message)
    return out
