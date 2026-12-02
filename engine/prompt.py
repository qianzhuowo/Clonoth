from __future__ import annotations

import locale
import logging
# 2026-05-14: adapters/ is now a project directory, so this module aliases the
# standard-library platform import explicitly. This keeps OS metadata collection
# using the stdlib API while avoiding confusion with project-local modules.
import platform as _stdlib_platform
import re
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from .node import Node
from .prompt_presets import SLOT_HISTORY, TARGET_NODE, Preset, PresetEntry, PresetError, load_preset, read_fragment
from .prompt_segments import SegmentedText

logger = logging.getLogger(__name__)

INSTRUCTION_VAR = "{{instruction}}"
# 渲染后条目消息上的内部键：scope: dynamic 的条目不放在前缀里，而是进本轮 Dynamic_N（message_assembly）。
PROMPT_DYNAMIC_KEY = "_prompt_dynamic"
# 合并相邻同角色条目时的连接符（见 merge_entry_texts）。
MERGE_JOINER = "\n"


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

    - 启用的文本条目各自成一条消息；预设 ``merge_adjacent_roles``（缺省 true）时，相邻同角色的
      静态条目合并为一条（见 merge_entry_texts）。消息带 ``_segments``，ref = {preset, entry_id}，
      片段条目另带 fragment/file/private；history 之后的条目可带 ``depth``。
    - ``scope: dynamic`` 的条目带 PROMPT_DYNAMIC_KEY=<entry_id>，由拼装放进本轮 Dynamic_N。
    - 槽位原样输出为 ``{"slot": "history"}`` / ``{"slot": "section:<name>"}``。

    preset / fragments 供预览与迁移自检传入草稿（不读盘）；缺省读 node 绑定的预设与片段文件。
    预设或片段缺失、校验失败时抛 PresetError。
    """
    preset = preset or load_preset(workspace_root, node_preset_id(node))
    if preset.target != TARGET_NODE:
        raise PresetError(f"预设 {preset.id} 的 target 是 {preset.target}，由注册它的插件拼装，不是引擎节点预设")
    merged = _build_variables(workspace_root, node, variables)
    out: list[dict[str, Any]] = []
    for item in merge_entry_texts(entry_texts(workspace_root, preset, fragments), merge=preset.merge_adjacent_roles):
        if isinstance(item, PresetEntry):
            out.append({"slot": item.slot})
            continue
        group = item
        rendered = _render_pieces(group.text, merged, scope=group.scope)
        if not rendered.text.strip():
            continue
        message = rendered.message(group.role)
        if group.dynamic_id:
            message[PROMPT_DYNAMIC_KEY] = group.dynamic_id
        if group.depth is not None:
            message["depth"] = group.depth
        out.append(message)
    return out


@dataclass
class EntryText:
    """一条（或合并后的一组）条目的未渲染文本：已按来源分片，首尾空白已去掉。"""

    role: str
    text: SegmentedText
    scope: str = "static"
    dynamic_id: str = ""
    depth: int | None = None


def fragment_text(root: Path, preset: Preset, name: str, fragments: dict[str, str] | None) -> tuple[str, dict[str, Any]]:
    """一个片段的原文与段 ref：草稿（预览/自检传入）优先，否则读文件（私有优先、模板兜底）。"""
    if fragments is not None and name in fragments:
        return fragments[name], {"preset": preset.id, "fragment": name, "draft": True}
    res, text = read_fragment(root, name)
    return text, {"preset": preset.id, "fragment": name, "file": str(res.path), "private": not res.from_template}


def entry_texts(root: Path, preset: Preset, fragments: dict[str, str] | None) -> list[PresetEntry | tuple[PresetEntry, SegmentedText]]:
    """预设条目 → 槽位或 (条目, 原文分片)；停用与空白条目略去。文本保持文件原样（不去空白）。
    引擎节点与插件 target（如绘图规划）共用，后者自己渲染槽位。"""
    out: list[PresetEntry | tuple[PresetEntry, SegmentedText]] = []
    for entry in preset.entries:
        if entry.is_slot:
            out.append(entry)
            continue
        if not entry.enabled:
            continue
        if entry.fragment is not None:
            kind = "fragment"
            text, ref = fragment_text(root, preset, entry.fragment, fragments)
            ref["entry_id"] = entry.id
        else:
            kind, text = "preset_entry", entry.content or ""
            ref = {"preset": preset.id, "entry_id": entry.id}
        if not text.strip():
            continue
        raw = SegmentedText()
        raw.add(kind, text, label=entry.name, owner=preset.id, ref=ref)
        out.append((entry, raw))
    return out


def merge_entry_texts(
    items: list[PresetEntry | tuple[PresetEntry, SegmentedText]], *, merge: bool,
) -> list[PresetEntry | EntryText]:
    """相邻同角色条目合并（预设 merge_adjacent_roles）。规则只在这里实现一处：

    - 合并的是 history 前、或 history 后不带 depth 的静态条目；相邻 = 中间没有槽位
      （history、section 槽位都打断合并）。dynamic 条目进本轮动态区、history 后带 depth
      的条目被倒插到别处，它们不参与合并、也不打断两侧的合并。
    - 合并文本 = 各条目原文按顺序以一个换行（MERGE_JOINER，分隔符段 separator）连接，再去掉
      整条首尾空白；条目原文不去空白，所以片段文件末尾的换行会留在合并结果里。
      这与旧版单条 system 提示词（{{include}} 内联展开）逐字一致，也与 SillyTavern
      squash_system_messages 的连接符相同。
    - 不合并时每个条目单独成一条，去掉自身首尾空白。
    """
    out: list[PresetEntry | EntryText] = []
    open_group: EntryText | None = None
    after_history = False

    def close() -> None:
        nonlocal open_group
        if open_group is not None:
            open_group.text = open_group.text.strip()
            out.append(open_group)
            open_group = None

    for item in items:
        if isinstance(item, PresetEntry):
            close()
            out.append(item)
            after_history = after_history or item.slot == SLOT_HISTORY
            continue
        entry, raw = item
        if entry.scope == "dynamic":
            out.append(EntryText(entry.role, raw.strip(), scope="dynamic", dynamic_id=entry.id))
            continue
        if after_history and entry.depth is not None:
            out.append(EntryText(entry.role, raw.strip(), depth=entry.depth))
            continue
        if merge and open_group is not None and open_group.role == entry.role:
            open_group.text.add("separator", MERGE_JOINER)
            open_group.text.extend(raw)
            continue
        close()
        open_group = EntryText(entry.role, SegmentedText(pieces=list(raw.pieces)))
    close()
    return out
