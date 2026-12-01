"""规划请求的内置块原文与提交工具：实际规划（entry._plan）与面板预览（admin.preview_chain）共用这一处。"""
from __future__ import annotations

from typing import Any, Mapping

from ..planner.frame import build_content_block, build_frame_text, build_guide_section, build_limits_line, build_rules_section
from ..planner.tool import create_submit_scene_plan_tool
from ..presets import effective_max_characters
from .config import PlannerConfig, guide_key_for_preset, iter_presets


def planner_limits(cfg: PlannerConfig) -> dict[str, int]:
    return {
        "max_images": cfg.preset.get("max_images", 0),
        "max_plan_images": cfg.planner.get("max_plan_images", 0),
        # V5 有硬上限 10，预设填 0 时就是 10；其它模型按预设。
        "max_characters_per_image": effective_max_characters(cfg.preset),
    }


def builtin_texts(cfg: PlannerConfig, *, character_info: str, draw_request: str,
                  drafts: Mapping[str, str] | None = None) -> dict[str, str]:
    """布局内置块 id → 原文。drafts 是面板未保存的模板草稿（opening / guide / rules / content）；
    面板的指南草稿统一用 guide 键传，指当前默认预设生效的那份。"""
    draft = dict(drafts or {})
    guide = draft.get("guide", draft.get(guide_key_for_preset(cfg.preset), cfg.texts.get("guide", "")))
    limits = planner_limits(cfg)
    return {
        "opening": draft.get("opening", cfg.texts.get("opening", "")),
        "frame": build_frame_text(cfg.profile),
        "content": build_content_block(draft.get("content", cfg.planner.get("content_template")),
                                       character_info=character_info, draw_request=draw_request),
        "guide": build_guide_section(guide, cfg.profile),
        "rules": build_rules_section(draft.get("rules", cfg.texts.get("rules", ""))),
        "limits": build_limits_line(limits["max_images"], limits["max_characters_per_image"], limits["max_plan_images"]),
    }


def submit_tool(cfg: PlannerConfig) -> dict[str, Any]:
    return create_submit_scene_plan_tool(
        profile=cfg.profile, descriptions=cfg.planner.get("field_descriptions") or None,
        presets=iter_presets(cfg.settings), **planner_limits(cfg),
    )
