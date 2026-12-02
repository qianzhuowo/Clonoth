"""规划请求的阶段文本、材料匹配与提交工具：实际规划（entry._plan）与提示词预览（preview_messages）共用这一处。"""
from __future__ import annotations

import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from engine.prompt import fragment_text
from engine.prompt_presets import Preset

from ..planner.assembly import Block, build_planner_messages
from ..planner.frame import build_character_info, build_content_block, build_frame_text, build_guide_section, build_limits_line, build_rules_section
from ..planner.preset import BLOCK_LABELS, PART_CONTENT, PART_OPENING, PART_RULES, SLOT_GUIDE, SLOT_MATERIALS, SLOT_SETUP
from ..planner.tool import create_submit_scene_plan_tool
from ..presets import effective_max_characters
from .config import PlannerConfig, guide_key_for_preset, iter_presets

MAX_PRESENT_CHARACTERS = 8
# 匹配角色时回看的历史条数（覆盖“再画一张她”这类指代）
_SCAN_HISTORY_DEPTH = 4


def planner_limits(cfg: PlannerConfig) -> dict[str, int]:
    return {
        "max_images": cfg.preset.get("max_images", 0),
        "max_plan_images": cfg.planner.get("max_plan_images", 0),
        # V5 有硬上限 10，预设填 0 时就是 10；其它模型按预设。
        "max_characters_per_image": effective_max_characters(cfg.preset),
    }


# ---- 材料：本次涉及的已录入角色 ----

def _text_of(content: Any) -> str:
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict) and c.get("type", "text") == "text")
    return str(content or "")


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _character_keywords(ch: Mapping[str, Any]) -> list[str]:
    keys: list[str] = []
    for key in ("name", "danbooru"):
        value = str(ch.get(key) or "").strip()
        if value:
            keys.append(value)
            keys.append(value.replace("_", " "))
    aliases = ch.get("aliases") if isinstance(ch.get("aliases"), list) else []
    keys.extend(str(a).strip() for a in aliases if str(a).strip())
    return list(dict.fromkeys(keys))


def _matches(query_norm: str, ch: Mapping[str, Any]) -> bool:
    return any(k and k in query_norm for k in (_norm(key) for key in _character_keywords(ch)))


def _build_scan_text(instruction: str, history: Any) -> str:
    parts: list[str] = [str(instruction or "")]
    if isinstance(history, list):
        for msg in history[-_SCAN_HISTORY_DEPTH:]:
            if isinstance(msg, dict):
                parts.append(_text_of(msg.get("content")))
    return " ".join(parts)


def match_present_characters(characters: list[dict[str, Any]], instruction: str, history: Any) -> list[dict[str, Any]]:
    scan = _norm(_build_scan_text(instruction, history))
    if not scan:
        return []
    matched = [c for c in characters if _matches(scan, c)]
    return matched[:MAX_PRESENT_CHARACTERS]


# ---- 阶段文本 ----

def _part_text(root: Path, preset: Preset, slot: str, part: str,
               fragments: dict[str, str] | None) -> tuple[str, dict[str, Any]] | None:
    entry = next((e for e in preset.entries if e.slot == slot), None)
    name = entry.part(part) if entry is not None else None
    if not name:
        return None
    return fragment_text(root, preset, name, fragments)


def planner_texts(cfg: PlannerConfig, preset: Preset, *, root: Path, present: Sequence[Mapping[str, Any]],
                  draw_request: str, fragments: dict[str, str] | None = None) -> dict[str, Block]:
    """阶段块名 → Block。用户写的文本来自预设阶段槽位引用的片段（fragments 是未保存草稿）；
    材料说明、数量约束、角色清单由配置生成。TAG 指南按当前默认画风预设的模型选 guide / guide_v5。"""
    blocks: dict[str, Block] = {"frame": Block(build_frame_text(cfg.profile), label=BLOCK_LABELS["frame"],
                                               ref={"section": "draw.frame"})}
    opening = _part_text(root, preset, SLOT_SETUP, PART_OPENING, fragments)
    if opening is not None:
        blocks["opening"] = Block(opening[0], "fragment", BLOCK_LABELS["opening"], opening[1])
    content = _part_text(root, preset, SLOT_MATERIALS, PART_CONTENT, fragments)
    template, ref = content if content is not None else ("", {})
    blocks["content"] = Block(build_content_block(template, character_info=build_character_info(present),
                                                  draw_request=draw_request), "fragment", BLOCK_LABELS["content"], ref)
    guide = _part_text(root, preset, SLOT_GUIDE, guide_key_for_preset(cfg.preset), fragments)
    if guide is not None:
        blocks["guide"] = Block(build_guide_section(guide[0], cfg.profile), "fragment", BLOCK_LABELS["guide"], guide[1])
    rules = _part_text(root, preset, SLOT_GUIDE, PART_RULES, fragments)
    if rules is not None:
        blocks["rules"] = Block(build_rules_section(rules[0]), "fragment", BLOCK_LABELS["rules"], rules[1])
    limits = planner_limits(cfg)
    blocks["limits"] = Block(build_limits_line(limits["max_images"], limits["max_characters_per_image"],
                                               limits["max_plan_images"]), label=BLOCK_LABELS["limits"], ref={"section": "draw.limits"})
    return blocks


def submit_tool(cfg: PlannerConfig) -> dict[str, Any]:
    return create_submit_scene_plan_tool(
        profile=cfg.profile, descriptions=cfg.planner.get("field_descriptions") or None,
        presets=iter_presets(cfg.settings), **planner_limits(cfg),
    )


def preview_messages(root: Path, *, node: Any, preset: Preset, fragments: dict[str, str] | None,
                     sample_input: str) -> list[dict[str, Any]]:
    """提示词页预览（target draw.planner）：示例输入当作绘图请求，按同一套规则匹配已录入角色，
    与实际规划同一个拼装入口；按原生工具协议组装（工具定义不在 messages 里）。"""
    from .config import load_planner_config

    cfg = load_planner_config(Path(root))
    present = match_present_characters(cfg.characters, sample_input, [])
    blocks = planner_texts(cfg, preset, root=Path(root), present=present, draw_request=sample_input, fragments=fragments)
    return build_planner_messages(Path(root), preset, blocks, fragments=fragments)
