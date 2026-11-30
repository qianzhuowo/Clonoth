"""QQ 触发消息上的表情回执：唯一的 set_msg_emoji_like 封装与三态回执（处理中 / 完成 / 失败）。

三态只用于群聊触发消息，状态只能前进（processing → done | failed）。当前贴着的表情记在
trigger.platform_data["_reaction"]，只撤销自己贴过的那一个。表情 id 来自 qq.receipt，
空字符串表示该状态不贴表情（只撤销上一状态）。
"""
from __future__ import annotations

import logging
from typing import Any, Dict, Literal

from clonoth_qq_behavior import Receipt

logger = logging.getLogger("nonebot.plugin.clonoth_agent")

Stage = Literal["processing", "done", "failed"]
KEY = "_reaction"


async def set_reaction(bot: Any, event: Any, emoji_id: str, on: bool, cfg: Receipt) -> bool:
    """贴上或撤销一个表情；cfg.reactions=False 时什么也不做。失败只记 debug，不影响回复。"""
    if not cfg.reactions or not emoji_id or not bot or event is None or not hasattr(event, "message_id"):
        return False
    try:
        await bot.call_api(
            "set_msg_emoji_like", message_id=int(event.message_id), emoji_id=str(emoji_id), set=on,
        )
        return True
    except Exception:
        logger.debug("set_msg_emoji_like failed emoji=%s on=%s", emoji_id, on, exc_info=True)
        return False


async def mark(bot: Any, event: Any, platform_data: Dict[str, Any], stage: Stage, cfg: Receipt) -> None:
    if platform_data.get("type") != "group":
        return
    current = platform_data.get(KEY) or ("", "")
    current_stage, current_emoji = current
    if current_stage in ("done", "failed") or current_stage == stage:
        return
    if stage == "processing" and current_stage:
        return
    if current_emoji:
        await set_reaction(bot, event, current_emoji, False, cfg)
    emoji = {
        "processing": cfg.processing_emoji, "done": cfg.done_emoji, "failed": cfg.failed_emoji,
    }[stage]
    placed = await set_reaction(bot, event, emoji, True, cfg) if emoji else False
    platform_data[KEY] = (stage, emoji if placed else "")
