"""inbound_merge: trailing debounce order, waits for slow slots, command slots drop out, drop(), caps."""
from __future__ import annotations

import asyncio
import importlib.util
import sys

from _onebot_runtime import ROOT

_SPEC = importlib.util.spec_from_file_location("_onebot_inbound_merge", ROOT / "adapters" / "onebot" / "inbound_merge.py")
assert _SPEC is not None and _SPEC.loader is not None
im = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = im
_SPEC.loader.exec_module(im)


def _merge(batches: list[list[str]]) -> "im.InboundMerge[str]":
    async def submit(items: list[str]) -> None:
        batches.append(items)
    return im.InboundMerge(submit, size=len)


def test_zero_window_returns_no_slot() -> None:
    async def run() -> None:
        merge = _merge([])
        assert merge.begin("k", 0) is None
        merge.finish(None, "x")  # no-op
    asyncio.run(run())


def test_window_merges_in_order_and_waits_for_slow_slot() -> None:
    batches: list[list[str]] = []

    async def run() -> None:
        merge = _merge(batches)
        slow = merge.begin("k", 0.05)
        fast = merge.begin("k", 0.05)
        cmd = merge.begin("k", 0.05)
        merge.finish(fast, "b")
        merge.finish(cmd, None)  # command: not part of the batch
        await asyncio.sleep(0.15)
        assert batches == []  # first slot still preparing
        merge.finish(slow, "a")
        await asyncio.sleep(0.01)
        assert batches == [["a", "b"]]
        late = merge.begin("k", 0.02)  # window elapsed -> new batch
        merge.finish(late, "c")
        await asyncio.sleep(0.06)
        await merge.close()

    asyncio.run(run())
    assert batches == [["a", "b"], ["c"]]


def test_drop_discards_pending_batch() -> None:
    batches: list[list[str]] = []

    async def run() -> None:
        merge = _merge(batches)
        merge.finish(merge.begin("k", 0.03), "old")
        assert merge.drop("k") is True
        assert merge.drop("k") is False
        merge.finish(merge.begin("k", 0.03), "new")
        await asyncio.sleep(0.08)

    asyncio.run(run())
    assert batches == [["new"]]


def test_caps_seal_batch() -> None:
    batches: list[list[str]] = []

    async def run() -> None:
        merge = _merge(batches)
        for i in range(im.MAX_ITEMS + 1):
            merge.finish(merge.begin("k", 0.03), str(i))
        merge.finish(merge.begin("big", 5), "x" * im.MAX_CHARS)
        await asyncio.sleep(0.08)
        await merge.close()

    asyncio.run(run())
    assert [len(b) for b in batches if b[0] != "x" * im.MAX_CHARS] == [im.MAX_ITEMS, 1]
    assert ["x" * im.MAX_CHARS] in batches
