"""Final reply marks the receipt after sending (regression: local [REACT:] list shadowed the reactions module)."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from _onebot_runtime import connect_bot, load_runtime
from clonoth_sdk.state import TriggerInfo


@pytest.mark.parametrize("text", ["好的", "好的[REACT:76]"])
def test_send_reply_marks_done_after_sending(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, text: str) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    sent: list[str] = []
    marks: list[str] = []
    added: list[list[str]] = []

    async def fake_send(bot, target, final_text, *args: Any, **kwargs: Any) -> None:
        sent.append(final_text)

    async def fake_mark(bot, event, platform_data, stage, cfg) -> None:
        marks.append(stage)

    async def fake_add(self, trigger, emoji_ids) -> None:
        added.append(emoji_ids)

    monkeypatch.setattr(runtime.send, "_send_text_and_attachments", fake_send)
    monkeypatch.setattr(runtime.reactions, "mark", fake_mark)
    monkeypatch.setattr(runtime.callbacks.TangQiuCallbacks, "add_reactions", fake_add)
    trigger = TriggerInfo(
        inbound_seq=9, conversation_key="qq_private:5", session_id="s", is_dm=True,
        platform_data={"bot": connect_bot(), "type": "private", "user_id": 5, "event": SimpleNamespace(message_id=1)},
    )
    asyncio.run(runtime.callbacks.TangQiuCallbacks().send_reply(trigger, text, []))
    assert sent == ["好的"]
    assert marks == ["done"]
    assert added == ([["76"]] if "REACT" in text else [])


def test_update_progress_without_stored_target_resolves_from_conversation_key(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path,
) -> None:
    # 同类遮蔽：参数名 state 曾盖住 state 模块，state.ANON 在没有已存 target 时抛 AttributeError。
    runtime = load_runtime(monkeypatch, tmp_path)
    from clonoth_sdk.state import MainTaskState

    trigger = TriggerInfo(
        inbound_seq=9, conversation_key="qq_private:5", session_id="s", is_dm=True,
        platform_data={"bot": connect_bot(), "event": SimpleNamespace(message_id=1)},
    )
    asyncio.run(runtime.callbacks.TangQiuCallbacks().update_progress(trigger, MainTaskState()))
