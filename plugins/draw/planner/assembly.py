"""绘图规划请求的唯一拼装入口：预设（target draw.planner）+ 插件生成的阶段文本 → 消息链。

顺序由预设条目决定，四个阶段槽位的相对顺序由预设校验固定（planner/preset.py）：
- ``draw.stage.setup``：一条 system = 开场 + 材料说明与输出去向 + 工具说明；
- ``draw.stage.materials``：user REQUIRED ACTION → assistant read_scene_materials / tool 返回(内容)；
- ``draw.stage.guide``：assistant read_drawing_guide / tool 返回(TAG 指南 + 场景规则 + 数量约束)；
- ``draw.approval``：assistant request_draw_approval / tool APPROVED。
槽位之间的文本条目是自定义消息，按预设 merge_adjacent_roles 合并（engine.prompt.merge_entry_texts，
与引擎节点同一处实现）；槽位打断合并，所以自定义消息不会并进阶段消息。

工具说明块只放 TOOL_PROTOCOL_MARKER：原生协议时整段删掉；文本协议时由协议层替换成工具说明。
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

from engine.prompt import EntryText, entry_texts, merge_entry_texts
from engine.prompt_presets import Preset, PresetEntry
from engine.prompt_segments import SEGMENTS_KEY, SegmentedText, whole

from .handoff import SCENE_PLANNER_ACTION, build_exchange, render_message
from .preset import SLOT_APPROVAL, SLOT_GUIDE, SLOT_MATERIALS, SLOT_SETUP

SEPARATOR = "\n\n"
TOOL_PROTOCOL_MARKER = "\u2063CLONOTH_DRAW_TOOL_PROTOCOL\u2063"


@dataclass(frozen=True)
class Block:
    """阶段里的一块文本（未去空白）及其来源段信息。"""

    text: str
    kind: str = "slot_section"
    label: str = ""
    ref: Mapping[str, Any] = field(default_factory=dict)


# 各阶段由哪些块组成（块名 → planner_texts 的键），顺序即发送顺序。
STAGE_BLOCKS: dict[str, tuple[str, ...]] = {
    SLOT_SETUP: ("opening", "frame", "tools"),
    SLOT_MATERIALS: ("content",),
    SLOT_GUIDE: ("guide", "rules", "limits"),
}
_EXCHANGE_KIND = {SLOT_MATERIALS: "materials", SLOT_GUIDE: "guide", SLOT_APPROVAL: "approval"}


def _stage_pieces(slot: str, blocks: Mapping[str, Block]) -> SegmentedText:
    pieces = SegmentedText()
    for key in STAGE_BLOCKS[slot]:
        if key == "tools":
            block = Block(TOOL_PROTOCOL_MARKER, label="可用工具", ref={"section": "draw.tool_protocol"})
        else:
            block = blocks.get(key)
            if block is None or not block.text.strip():
                continue
        if pieces.pieces:
            pieces.add("separator", SEPARATOR)
        pieces.add(block.kind, block.text.strip(), label=block.label, owner="draw", ref=dict(block.ref))
    return pieces


def plan_messages(root: Path, preset: Preset, blocks: Mapping[str, Block], *,
                  fragments: dict[str, str] | None = None) -> list[dict[str, Any]]:
    """返回模板项列表：{role, template, blockIds, pieces?, tool_calls?, tool_call_id?, approved?, stageId?}。"""
    templates: list[dict[str, Any]] = []
    for item in merge_entry_texts(entry_texts(root, preset, fragments), merge=preset.merge_adjacent_roles):
        if isinstance(item, EntryText):
            templates.append({"role": item.role, "template": item.text.text, "blockIds": [], "pieces": item.text})
            continue
        assert isinstance(item, PresetEntry)
        slot = item.slot
        if slot == SLOT_SETUP:
            pieces = _stage_pieces(slot, blocks)
            templates.append({"role": "system", "template": pieces.text, "blockIds": list(STAGE_BLOCKS[slot]),
                              "pieces": pieces, "stageId": "setup"})
            continue
        if slot == SLOT_MATERIALS:
            templates.append({"role": "user", "template": SCENE_PLANNER_ACTION, "blockIds": []})
        kind = _EXCHANGE_KIND[slot]
        document = _stage_pieces(slot, blocks).text if slot in STAGE_BLOCKS else ""
        for exchange in build_exchange(kind, document, list(STAGE_BLOCKS.get(slot, ()))):
            exchange["stageId"] = kind
            templates.append(exchange)
    return templates


def _resolve_protocol(pieces: SegmentedText, tool_protocol_text: str | None) -> SegmentedText:
    """tools 标记：文本协议时替换成工具说明；原生协议时连同它与相邻块之间的分隔一起删掉。"""
    kept: list[Any] = []
    for p in pieces.pieces:
        if p.text == TOOL_PROTOCOL_MARKER:
            if tool_protocol_text:
                kept.append((p.kind, tool_protocol_text, p.label, p.owner, p.ref))
            continue
        if p.kind == "separator" and (not kept or kept[-1][0] == "separator"):
            continue
        kept.append((p.kind, p.text, p.label, p.owner, p.ref))
    while kept and kept[-1][0] == "separator":
        kept.pop()
    out = SegmentedText()
    for kind, text, label, owner, ref in kept:
        out.add(kind, text, label=label, owner=owner, ref=ref)
    return out


def render_messages(templates: list[dict[str, Any]], *, tool_protocol_text: str | None = None) -> list[dict[str, Any]]:
    """模板 → 实际消息（带 _segments）。非 tool 角色且内容为空的消息被丢弃。"""
    messages: list[dict[str, Any]] = []
    for item in templates:
        pieces = item.get("pieces")
        body = _resolve_protocol(pieces, tool_protocol_text) if pieces is not None else None
        content = body.text if body is not None else str(item.get("template") or "")
        if item["role"] != "tool" and not content.strip() and not item.get("tool_calls"):
            continue
        message = render_message(item, content)
        if body is not None and message["content"] == content:
            message[SEGMENTS_KEY] = body.segments(item["role"])
        else:
            # 预置交换（调用 + JSON 包装的返回）与 REQUIRED ACTION 是协议文本，按阶段整条登记。
            stage = item.get("stageId") or "action"
            whole(message, "slot_section", label=f"阶段 {stage}", owner="draw",
                  ref={"section": f"draw.stage.{stage}", "blocks": list(item.get("blockIds") or [])}, scope="static")
        messages.append(message)
    return messages


def build_planner_messages(root: Path, preset: Preset, blocks: Mapping[str, Block], *,
                           fragments: dict[str, str] | None = None,
                           tool_protocol_text: str | None = None) -> list[dict[str, Any]]:
    return render_messages(plan_messages(root, preset, blocks, fragments=fragments),
                           tool_protocol_text=tool_protocol_text)
