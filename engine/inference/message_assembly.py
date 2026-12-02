from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from .dynamic_context import _load_dynamic_context_vars
from ..conversation_store import MessageType, is_dynamic_context
from ..compact import INHERITABLE_INJECTED_HASH_PREFIXES
from engine.faces.prompt_sections import PromptSectionContext, content_sha1, prompt_section_registry
from ..attachments import build_multimodal_content
from ..node import Node
from ..prompt import PROMPT_DYNAMIC_KEY, assemble_prompt, node_preset_id
from ..prompt_presets import SLOT_HISTORY, TARGET_NODE, Preset, load_preset
from ..prompt_segments import SEGMENTS_KEY, PromptSegment, SegmentedText, flatten, make_segment, whole
from ..context_window.meter import context_policy

_VOLATILE_PROMPT_DYNAMIC_LINE_RE = re.compile(
    r"^\s*(?:当前时间|Current\s+time|上下文使用率|Context\s+utilization|上下文占用|Context\s+usage)\s*[：:].*$",
    re.IGNORECASE | re.MULTILINE,
)


def _normalize_prompt_dynamic_for_hash(text: str) -> str:
    return "\n".join(line.rstrip() for line in _VOLATILE_PROMPT_DYNAMIC_LINE_RE.sub("", text).splitlines() if line.strip()).strip()


def collect_active_injected_hashes(messages: list[dict[str, Any]] | None) -> dict[str, str]:
    """Read live injected units from history, the sole source of deduplication state."""
    active: dict[str, str] = {}
    for message in messages or []:
        if is_dynamic_context(message):
            meta = message.get("_meta") or message.get("meta") or {}
            active.update(meta.get("injected_hashes", {}))
    return active


def collect_summarized_injected_hashes(messages: list[dict[str, Any]] | None) -> dict[str, str]:
    """Read skill/memory units inherited by compact summaries, not live bodies."""
    active: dict[str, str] = {}
    for message in messages or []:
        meta = message.get("_meta") or message.get("meta") or {}
        if message.get("message_type") == MessageType.SUMMARY or meta.get("message_type") == MessageType.SUMMARY or meta.get("source_task_id") == "compact_summary":
            active.update({key: value for key, value in meta.get("injected_hashes", {}).items() if key.startswith(INHERITABLE_INJECTED_HASH_PREFIXES)})
    return active


def has_current_task_anchor(messages: list[dict[str, Any]] | None, task_id: str) -> bool:
    """A surviving task segment already contains its dynamic context."""
    if not task_id:
        return False
    for message in messages or []:
        meta = message.get("_meta") or message.get("meta") or {}
        if (meta.get("source_task_id") or message.get("source_task_id")) == task_id:
            if message.get("role") in ("user", "assistant", "tool") or is_dynamic_context(message):
                return True
    return False


_DYNAMIC_PREFIX = (
    "Below is this turn's dynamic context information; it may change between turns. "
    "If it is irrelevant to the current task, ignore it and continue with your previous work.\n\n"
)


def _build_dynamic_message(parts: list[SegmentedText], injected_hashes: dict[str, str]) -> dict[str, Any]:
    prefix = _DYNAMIC_PREFIX
    body = SegmentedText(scope="dynamic")
    body.add("runtime", prefix, label="动态上下文前缀", owner="message_assembly", ref={"owner": "message_assembly"})
    for index, part in enumerate(parts):
        if index:
            body.add("separator", "\n\n")
        body.extend(part)
    meta: dict[str, Any] = {"_dynamic": True, "message_type": MessageType.DYNAMIC_CONTEXT, "injected_hashes": injected_hashes}
    return body.message("user", _dynamic=True, message_type=MessageType.DYNAMIC_CONTEXT, _meta=meta)


def _dynamic_unit(text: str, section: str, item: str) -> SegmentedText:
    unit = SegmentedText(scope="dynamic")
    unit.add("dynamic_section", text, label=section, owner=section, ref={"section": section, "item": item})
    return unit


def _collect_incremental_dynamic_parts(
    *, system_prompt: list[dict[str, Any]],
    skill_dynamic: list[dict[str, Any]], memory_dynamic: list[dict[str, Any]],
    section_entries: list[tuple[str, str, dict[str, str]]], active_injected: dict[str, str],
) -> tuple[list[SegmentedText], dict[str, str], list[dict[str, Any]]]:
    """返回 (要发的动态单元, 新 hash, 因去重未发的段)。"""
    parts: list[SegmentedText] = []
    new_hashes: dict[str, str] = {}
    skipped: list[dict[str, Any]] = []

    def skip(unit: SegmentedText) -> None:
        for seg in unit.segments("user"):
            skipped.append(make_segment(seg["kind"], unit.text, label=seg["label"], owner=seg["owner"], ref=seg["ref"],
                                        role="user", scope="dynamic", skipped="dedup"))

    for item in system_prompt:
        entry_id = item.get(PROMPT_DYNAMIC_KEY)
        if not entry_id:
            continue
        unit = SegmentedText.from_message(item, scope="dynamic")
        normalized = _normalize_prompt_dynamic_for_hash(unit.text)
        key = f"preset:{entry_id}"
        if normalized and active_injected.get(key) != content_sha1(normalized):
            parts.append(unit)
            new_hashes[key] = content_sha1(normalized)
        elif normalized:
            skip(unit)
    for scope, units in (("skill_block", skill_dynamic), ("memory_block", memory_dynamic)):
        for idx, raw in enumerate(units):
            text = str(raw.get("content") or "").strip()
            if text:
                hashes = raw.get("_injected_hashes") or {f"{scope}:{idx}": content_sha1(text)}
                unit = _dynamic_unit(text, scope, next(iter(hashes)))
                if any(active_injected.get(key) != value for key, value in hashes.items()):
                    parts.append(unit)
                    new_hashes.update(hashes)
                else:
                    skip(unit)
    for name, text, hashes in section_entries:
        changed = {key: value for key, value in hashes.items() if active_injected.get(key) != value}
        unit = _dynamic_unit(text, name, next(iter(hashes)))
        if text and changed:
            parts.append(unit)
            new_hashes.update(changed)
        elif text:
            skip(unit)
    return parts, new_hashes, skipped


def conversational_history(history: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """Exclude injected content, tools and rejection scaffolding from keyword scans."""
    result: list[dict[str, Any]] = []
    for message in history:
        if is_dynamic_context(message):
            continue
        meta = message.get("_meta") or message.get("meta") or {}
        if (message.get("message_type") or meta.get("message_type")) in ("tool_result", "retry_hint", "output_rejected") or meta.get("rejected_draft") or meta.get("is_rejection"):
            continue
        if message.get("role") not in ("user", "assistant"):
            continue
        content = message.get("content", "")
        if isinstance(content, str) and content.strip():
            result.append(message)
        elif isinstance(content, list) and any(part.get("type") == "text" and part.get("text", "").strip() for part in content):
            result.append(message)
    return result


@dataclass
class PromptAssembly:
    """一次拼装的结果。segments = flatten(messages) + 因去重未发送的段（段本身挂在各消息的 _segments 上）。

    system_prompt 是 engine.prompt.assemble_prompt 的版式列表（条目消息与槽位），恢复/抢占时
    rebuild_dynamic_context 用它重算动态条目。"""

    messages: list[dict[str, Any]]
    system_prompt: list[dict[str, Any]]
    segments: list[PromptSegment]


def _history_message(message: dict[str, Any]) -> dict[str, Any]:
    ref = {"message_id": str(message["id"])} if message.get("id") else {}
    return whole(dict(message), "history", label="会话历史", owner="history", ref=ref)


def assemble_messages_with_injections(
    *, workspace_root: Path, system_prompt: list[dict[str, Any]], history: list[dict[str, Any]], instruction: str,
    attachments: list[dict[str, Any]] | None = None, skill_static: list[dict[str, Any]] | None = None,
    skill_dynamic: list[dict[str, Any]] | None = None, memory_static: list[dict[str, Any]] | None = None,
    memory_dynamic: list[dict[str, Any]] | None = None, section_context: PromptSectionContext | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """按预设版式拼装：history 前的条目与 section 槽位 → 未放置的 static section → 历史 → User_N →
    Dynamic_N → history 后的条目 → 带 depth 的条目倒插。

    返回 (messages, 因去重未发送的段)；每条消息都带 _segments。"""
    section_static = prompt_section_registry.render_static_named(section_context) if section_context is not None else []
    section_entries = prompt_section_registry.render_dynamic_entries(section_context) if section_context is not None else []
    parts, hashes, skipped = _collect_incremental_dynamic_parts(
        system_prompt=system_prompt, skill_dynamic=skill_dynamic or [],
        memory_dynamic=memory_dynamic or [], section_entries=section_entries,
        active_injected=collect_active_injected_hashes(history),
    )
    placed = {item["slot"][len("section:"):] for item in system_prompt if str(item.get("slot") or "").startswith("section:")}
    messages: list[dict[str, Any]] = []
    post_blocks: list[dict[str, Any]] = []
    depth_blocks: list[dict[str, Any]] = []
    found_history = False
    for item in system_prompt:
        slot = str(item.get("slot") or "")
        if slot == "history":
            found_history = True
        elif slot.startswith("section:"):
            name = slot[len("section:"):]
            messages.extend(msg for sec, msg in section_static if sec == name)
        elif item.get(PROMPT_DYNAMIC_KEY):
            continue
        elif not found_history:
            messages.append(item)
        elif "depth" in item:
            depth_blocks.append(item)
        else:
            post_blocks.append(item)
    for unit in [*(skill_static or []), *(memory_static or [])]:
        messages.append(unit if SEGMENTS_KEY in unit else whole(dict(unit), "slot_section", label="knowledge",
                                                               owner="knowledge", ref={"section": "knowledge"}, scope="static"))
    messages.extend(msg for sec, msg in section_static if sec not in placed)
    messages.extend(_history_message(message) for message in history)
    last = history[-1] if history else None
    if last is not None and last.get("role") == "user" and not is_dynamic_context(last) and isinstance(last.get("content"), str) and last["content"].strip() == instruction.strip():
        messages.pop()
    if attachments:
        messages.append(whole({"role": "user", "content": build_multimodal_content(instruction, attachments, workspace_root=workspace_root)},
                              "turn_input", label="本轮输入", owner="turn", ref={"attachment": True}))
    elif instruction:
        messages.append(whole({"role": "user", "content": instruction}, "turn_input", label="本轮输入", owner="turn"))
    if parts:
        messages.append(_build_dynamic_message(parts, hashes))
    messages.extend(post_blocks)
    for block in sorted(depth_blocks, key=lambda item: item["depth"], reverse=True):
        messages.insert(max(0, len(messages) - int(block["depth"])), {key: value for key, value in block.items() if key != "depth"})
    return messages, skipped


def _estimate_history_prompt_tokens(history: list[dict[str, Any]]) -> int:
    from engine.builtin.compact import _seed_prompt_tokens
    from engine.context_window.meter import estimate
    seeded = _seed_prompt_tokens(history)
    return max(0, int(seeded)) if seeded is not None else estimate(history)


def assemble_initial_messages(
    *, workspace_root: Path, runtime_cfg: dict[str, Any], node: Node, instruction: str,
    history: list[dict[str, Any]], task_context: dict[str, Any] | None = None, session_id: str = "",
    attachments: list[dict[str, Any]] | None = None, workspace_name: str = "", workspace: Path | None = None,
    preset: Preset | None = None, fragments: dict[str, str] | None = None, preview: bool = False,
) -> PromptAssembly:
    """节点一次请求的初始消息：唯一拼装入口（推理与提示词预览共用）。

    preset / fragments 是预览用的未保存草稿（不读对应文件）；preview=True 告诉 section provider
    这是预览，不得产生副作用（如记忆命中记录）。

    节点绑定的是插件 target 的预设时（如 draw.planner），请求由该插件在 before_prompt_build 接管并自行
    拼装，这里只给出会话历史与本轮输入；预设仍按其 target 校验（插件未加载时报未知 target）。"""
    prompt_vars = {"node_id": node.id, "node_name": node.name, "instruction": instruction}
    prompt_vars.update(_load_dynamic_context_vars(
        workspace_root, task_context=task_context, session_id=session_id, node_id=node.id,
        prompt_tokens=_estimate_history_prompt_tokens(history),
        compact_threshold=context_policy(runtime_cfg).compact_threshold,
    ))
    preset = preset or load_preset(workspace_root, node_preset_id(node))
    if preset.target == TARGET_NODE:
        system_prompt = assemble_prompt(workspace_root, node, variables=prompt_vars, preset=preset, fragments=fragments)
    else:
        system_prompt = [{"slot": SLOT_HISTORY}]
    section_context = PromptSectionContext(
        workspace_root=workspace_root, node=node, session_id=session_id, history=history, instruction=instruction,
        task_context=task_context or {}, runtime_cfg=runtime_cfg, workspace_name=workspace_name, workspace=workspace,
        preview=preview,
    )
    messages, skipped = assemble_messages_with_injections(
        workspace_root=workspace_root, system_prompt=system_prompt, history=history,
        instruction=instruction, attachments=attachments, section_context=section_context,
    )
    return PromptAssembly(messages, system_prompt, flatten(messages, skipped=skipped))


def rebuild_dynamic_context(
    messages: list[dict[str, Any]], *, workspace_root: Path, node: Node, runtime_cfg: dict[str, Any],
    instruction: str, system_prompt: list[dict[str, Any]],
    session_id: str = "", workspace_name: str = "", task_context: dict[str, Any] | None = None,
    workspace: Path | None = None,
) -> dict[str, Any] | None:
    """Append only new units after resume/preempt, leaving the live prefix intact."""
    section_context = PromptSectionContext(
        workspace_root=workspace_root, node=node, session_id=session_id, history=messages, instruction=instruction,
        task_context=task_context or {}, runtime_cfg=runtime_cfg, workspace_name=workspace_name, workspace=workspace,
    )
    parts, hashes, _skipped = _collect_incremental_dynamic_parts(
        system_prompt=system_prompt, skill_dynamic=[], memory_dynamic=[],
        section_entries=prompt_section_registry.render_dynamic_entries(section_context),
        active_injected=collect_active_injected_hashes(messages),
    )
    if not parts:
        return None
    message = _build_dynamic_message(parts, hashes)
    messages.append(message)
    return message
