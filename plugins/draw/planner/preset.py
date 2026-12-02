"""绘图规划的提示词预设 target ``draw.planner``：槽位词表与校验约束，经 prompts face 注册。

规划请求的结构由本插件固定：四个阶段槽位都必须出现、按下面的顺序、不能停用；阶段内部的块
顺序也由插件决定（planner/assembly.py）。用户写的静态文本是片段，挂在阶段槽位的片段位
（``fragments: {part: 片段名 | null}``）上，可编辑、可切换引用的片段，可选的片段位写 null 即停用。
自定义消息是普通文本条目，放在槽位之间；位于 ``draw.approval`` 之后的就是“提交确认之后”的消息。

预设本身是 config/prompts/draw.novelai_planner(.example).yaml，解析与校验只在
engine/prompt_presets.parse_preset（按这里的 spec）；内容模板片段的两个必需占位符由同一处
（missing_placeholders）在保存预设 / 保存片段时检查。
"""
from __future__ import annotations

from typing import Any

from .frame import CONTENT_PLACEHOLDERS

TARGET = "draw.planner"
NODE_ID = "draw.novelai_planner"

SLOT_SETUP = "draw.stage.setup"
SLOT_MATERIALS = "draw.stage.materials"
SLOT_GUIDE = "draw.stage.guide"
SLOT_APPROVAL = "draw.approval"
STAGE_SLOTS = (SLOT_SETUP, SLOT_MATERIALS, SLOT_GUIDE, SLOT_APPROVAL)

PART_OPENING = "opening"
PART_CONTENT = "content"
PART_GUIDE = "guide"
PART_GUIDE_V5 = "guide_v5"
PART_RULES = "rules"


def _part(key: str, label: str, default: str, *, optional: bool = True, **extra: Any) -> dict[str, Any]:
    return {"key": key, "label": label, "default": default, "optional": optional, **extra}


def _block(key: str, label: str, role: str, *parts: str) -> dict[str, Any]:
    """阶段里的一块：parts 是它的文本来自哪个片段位（多个 = 按画风模型选其一）；没有 parts 的由插件生成。"""
    return {"key": key, "label": label, "role": role, "parts": list(parts)}


TARGET_SPEC: dict[str, Any] = {
    "label": "绘图规划",
    "nodes": [NODE_ID],
    "roles": ["system", "user", "assistant"],
    "scopes": ["static"],
    "ordered_slots": True,
    "slots": [
        {"slot": SLOT_SETUP, "label": "角色与工具", "required": True, "max": 1, "can_disable": False,
         "note": "一条 system：开场 + 材料说明与输出去向（按画风模型生成）+ 工具说明（文本工具协议时）",
         "parts": [_part(PART_OPENING, "开场与视角", "novelai/top-system")],
         "blocks": [_block("opening", "开场与视角", "system", PART_OPENING),
                    _block("frame", "材料说明与输出去向", "system"),
                    _block("tools", "可用工具", "system")]},
        {"slot": SLOT_MATERIALS, "label": "知识材料", "required": True, "max": 1, "can_disable": False,
         "note": "本轮动作提示 + 预建 read_scene_materials 调用；返回内容 = 内容模板（已录入角色 + 绘图请求）",
         "parts": [_part(PART_CONTENT, "内容模板", "novelai/content", optional=False,
                         placeholders=list(CONTENT_PLACEHOLDERS))],
         "blocks": [_block("content", "角色与绘图请求", "tool", PART_CONTENT)]},
        {"slot": SLOT_GUIDE, "label": "绘图规范", "required": True, "max": 1, "can_disable": False,
         "note": "预建 read_drawing_guide 调用；返回内容 = TAG 指南（按当前默认画风预设的模型选 V4.5 / V5）"
                 " + 场景规则 + 数量约束",
         "parts": [_part(PART_GUIDE, "TAG 指南（V4.5）", "novelai/tag-guide"),
                   _part(PART_GUIDE_V5, "TAG 指南（V5）", "novelai/tag-guide-v5"),
                   _part(PART_RULES, "场景规则", "novelai/scene-rules")],
         "blocks": [_block("guide", "TAG指南", "tool", PART_GUIDE, PART_GUIDE_V5),
                    _block("rules", "场景规则", "tool", PART_RULES),
                    _block("limits", "数量约束", "tool")]},
        {"slot": SLOT_APPROVAL, "label": "提交确认", "required": True, "max": 1, "can_disable": False,
         "note": "预建 request_draw_approval → APPROVED；之后的条目排在提交确认之后", "parts": [], "blocks": []},
    ],
    # 这个 target 的预设在绘图面板「提示词模板」页编辑（主设置「提示词」页只列出并跳转过去）。
    "editor": {"plugin": "draw", "panel": "manager", "view": "prompts", "label": "绘图面板「提示词模板」"},
    "implicit": [],
    "preset_fields": [
        {"key": "merge_adjacent_roles", "label": "合并相邻同角色条目", "type": "bool", "default": True,
         "note": "相邻（中间没有槽位）、同角色的自定义条目合并为一条消息，原文以一个换行连接；槽位打断合并"},
    ],
    "entry": {
        "id_pattern": "^[A-Za-z0-9_-]{1,64}$",
        "fields": ["id", "name", "role", "enabled", "content|fragment"],
        "rules": ["content 与 fragment 二选一", "只支持静态条目（没有会话历史，不能设 depth / scope: dynamic）",
                  "四个阶段槽位各出现一次、顺序固定、不能停用"],
    },
}


# 各阶段由哪些块组成、发送顺序与标签（planner/assembly.py 拼装、agent/texts.py 生成文本、面板编辑器显示都用这一份）。
STAGE_BLOCKS: dict[str, tuple[str, ...]] = {
    s["slot"]: tuple(b["key"] for b in s["blocks"]) for s in TARGET_SPEC["slots"] if s["blocks"]
}
BLOCK_LABELS: dict[str, str] = {b["key"]: b["label"] for s in TARGET_SPEC["slots"] for b in s["blocks"]}


def register_target(face: Any) -> None:
    """两个进程都注册（supervisor 用于校验与预览，engine 用于加载）。"""
    from ..agent.texts import preview_messages

    face.register_target(TARGET, TARGET_SPEC, preview=preview_messages)
