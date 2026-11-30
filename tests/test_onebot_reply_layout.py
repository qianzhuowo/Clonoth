"""reply_layout: unit planning, deterministic lossless chunking, pacing clamp, forward thresholds."""
from __future__ import annotations

import importlib.util
import sys

import pytest

import clonoth_qq_behavior as qqb
from _onebot_runtime import ROOT

_SPEC = importlib.util.spec_from_file_location("_onebot_reply_layout", ROOT / "adapters" / "onebot" / "reply_layout.py")
assert _SPEC is not None and _SPEC.loader is not None
rl = importlib.util.module_from_spec(_SPEC)
sys.modules[_SPEC.name] = rl
_SPEC.loader.exec_module(rl)


def _cfg(**raw):
    return qqb.parse(raw, strict=True)


def test_split_signal_always_applies_and_model_mode_keeps_paragraphs() -> None:
    assert rl.plan_units("a[SPLIT] b \n\nc", _cfg()) == ["a", "b \n\nc"]
    assert rl.plan_units("a[SPLIT]b\n\nc", _cfg(split="paragraph")) == ["a", "b", "c"]
    assert rl.plan_units("[SPLIT]  [SPLIT]", _cfg()) == []


def test_paragraph_mode_does_not_split_inside_fence() -> None:
    text = "intro\n\n```\nx = 1\n\ny = 2\n```\n\nend"
    assert rl.plan_units(text, _cfg(split="paragraph")) == ["intro", "```\nx = 1\n\ny = 2\n```", "end"]


def test_sentence_mode_only_for_unformatted_text() -> None:
    long = "这是第一句话，内容比较长一些用于测试分句功能是否正常。" * 6
    units = rl.plan_units(long, _cfg(split="sentence"))
    assert len(units) > 1 and "".join(units) == long
    assert rl.plan_units("行一\n" + long, _cfg(split="sentence")) == ["行一\n" + long]


def test_long_unit_chunked_losslessly_and_deterministically() -> None:
    text = ("段落内容。" * 200 + "\n\n") * 10
    text = text.strip()
    cfg = _cfg(chunk_chars=4300)
    first = rl.plan_units(text, cfg)
    assert len(first) == 3 and all(len(u) <= 4300 for u in first)
    assert "".join(rl.chunk_text(text, 4300)) == text
    assert rl.plan_units(text, cfg) == first
    assert rl.chunk_text("x" * 1001, 500) == ["x" * 500, "x" * 500, "x"]


def test_gap_seconds_clamps_and_subtracts_elapsed() -> None:
    fixed = qqb.Pacing()
    assert rl.gap_seconds(1000, fixed, elapsed=0) == 0.5
    typing = qqb.Pacing(chars_per_second=10, min_gap_seconds=0.5, max_gap_seconds=4)
    assert rl.gap_seconds(2, typing, elapsed=0) == 0.5
    assert rl.gap_seconds(20, typing, elapsed=0.5) == pytest.approx(1.5)
    assert rl.gap_seconds(1000, typing, elapsed=0) == 4
    assert rl.gap_seconds(20, typing, elapsed=10) == 0


def test_use_forward_thresholds() -> None:
    fwd = qqb.Forward(char_threshold=10, segment_threshold=2)
    assert not rl.use_forward(["x" * 10], fwd, target_type="group")
    assert rl.use_forward(["x" * 11], fwd, target_type="private")
    assert rl.use_forward(["a", "b", "c"], fwd, target_type="group")
    assert not rl.use_forward(["[表情:哈哈]" * 5], fwd, target_type="group")
    assert not rl.use_forward(["x" * 11], qqb.Forward(enabled=False, char_threshold=10), target_type="group")
    assert not rl.use_forward(["x" * 11], fwd, target_type="guild")
