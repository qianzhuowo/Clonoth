"""draw.image_gen 生图渠道可用性说明（静态 prompt section）。

按“实际已配置的生图渠道”给 draw.image_gen 加一条 system 消息，说明哪个生图工具可用 /
哪个未配置不可用。渠道判定与门控共用 channels.image_channel_availability。
（未配置渠道的工具本身已被门控从工具列表移除，这里负责让提示词与之保持一致。）
"""
from __future__ import annotations

from typing import Any

from .channels import IMAGE_GEN_NODE_ID, image_channel_availability

SECTION_NAME = "draw.image_tools"


def build_availability_text(gpt_ok: bool, gemini_ok: bool) -> str:
    lines = ["【当前可用的生图渠道】"]
    if gpt_ok:
        lines.append("- gpt_image_2：【可用】写实/照片/图片编辑/精确分辨率生图。")
    else:
        lines.append("- gpt_image_2：【未配置·不可用】禁止调用，也不要向用户提及。")
    if gemini_ok:
        lines.append("- gemini_image：【可用】二次元/插画/风格化/按宽高比生图。")
    else:
        lines.append("- gemini_image：【未配置·不可用】禁止调用，也不要向用户提及。")
    if not gpt_ok and not gemini_ok:
        lines.append(
            "\n当前**没有任何生图渠道被配置**。不要调用任何生图工具，直接用 finish "
            "如实告诉用户：生图功能尚未配置，需要在 设置 → 模型 中配置并开启 Gemini 生图或 GPT 生图。"
        )
    return "\n".join(lines)


def render_image_tools(sctx: Any) -> dict[str, Any] | None:
    if str(getattr(sctx.node, "id", "") or "") != IMAGE_GEN_NODE_ID:
        return None
    availability = image_channel_availability(sctx.workspace_root)
    return {"role": "system",
            "content": build_availability_text(bool(availability.get("gpt")), bool(availability.get("gemini")))}
