"""Private merge assembles the envelope once; direct-draw items stay separate and ordered."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace

import pytest

from _onebot_runtime import load_runtime
from clonoth_qq_behavior import QQBehavior


def _item(runtime, block: str, *, entry: str = "", modality: str = "text", atts=None):
    event = SimpleNamespace(user_id=5, sender=SimpleNamespace(nickname="u", card=""), message_id=len(block))
    return runtime.state.InboundItem(
        bot=object(), event=event, channel="qq_private", real_conversation_key="qq_private:5",
        stable_conversation_key="k", text=f"draw:{block}" if entry else "", attachments=list(atts or []),
        is_dm=True, platform_updates={"event": event, "_qq_input_modality": modality},
        user_text=block, behavior=QQBehavior(), entry_node_id=entry, block=f"BLOCK[{block}]",
    )


def test_merged_items_share_one_envelope(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    submitted: list = []

    async def fake_submit(item):
        submitted.append(item)
        return True

    monkeypatch.setattr(runtime.routing, "submit_inbound_item", fake_submit)
    items = [
        _item(runtime, "a", atts=[{"path": "1.png", "type": "image"}]),
        _item(runtime, "b", modality="voice"),
        _item(runtime, "draw", entry="draw_node"),
        _item(runtime, "c"),
    ]
    assert asyncio.run(runtime.routing.submit_private_items(items))
    merged, draw, tail = submitted
    assert merged.text.count("【当前用户身份】") == 1
    assert merged.text.index("BLOCK[a]") < merged.text.index("BLOCK[b]")
    assert merged.platform_updates["_qq_input_modality"] == "voice"
    assert merged.platform_updates["event"] is items[1].event
    assert [a["path"] for a in merged.attachments] == ["1.png"]
    assert merged.user_text == "a\nb"
    assert draw.text == "draw:draw" and draw.entry_node_id == "draw_node"
    assert "BLOCK[c]" in tail.text and tail.text.count("【当前用户身份】") == 1
