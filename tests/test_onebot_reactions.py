"""reactions.mark: three-state receipt only moves forward and only removes what it placed."""
from __future__ import annotations

import asyncio
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

import clonoth_qq_behavior as qqb
from _onebot_runtime import load_runtime


class _Bot:
    def __init__(self) -> None:
        self.calls: list[tuple[str, bool]] = []

    async def call_api(self, name: str, **kw: Any) -> None:
        self.calls.append((kw["emoji_id"], kw["set"]))


def _run(runtime, bot, pd, *stages, cfg=None):
    cfg = cfg or qqb.Receipt()
    event = SimpleNamespace(message_id=1)
    for stage in stages:
        asyncio.run(runtime.reactions.mark(bot, event, pd, stage, cfg))


def test_processing_then_done_only_removes_own_emoji(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    bot = _Bot()
    _run(runtime, bot, {"type": "group"}, "processing", "processing", "done", "failed")
    assert bot.calls == [("281", True), ("281", False)]


def test_failed_emoji_when_configured_and_private_untouched(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    bot = _Bot()
    _run(runtime, bot, {"type": "group"}, "processing", "failed", cfg=qqb.Receipt(failed_emoji="10"))
    assert bot.calls == [("281", True), ("281", False), ("10", True)]
    private = _Bot()
    _run(runtime, private, {"type": "private"}, "processing", "done")
    off = _Bot()
    _run(runtime, off, {"type": "group"}, "processing", "done", cfg=qqb.Receipt(reactions=False))
    assert private.calls == [] and off.calls == []
