"""qq: block schema (clonoth_qq_behavior): defaults, read clamping vs write errors, round trip."""
from __future__ import annotations

import pytest

import clonoth_qq_behavior as qqb


def test_defaults_match_previous_behaviour() -> None:
    cfg = qqb.parse(None)
    assert cfg.group_trigger == "mention_only" and cfg.quote_trigger is True and cfg.preempt is False
    assert cfg.debounce.private_seconds == 0.0
    assert cfg.split == "model" and cfg.chunk_chars == 4300
    assert cfg.pacing.chars_per_second == 0.0 and cfg.pacing.min_gap_seconds == 0.5
    assert cfg.forward.image_threshold == 0
    assert (cfg.receipt.processing_emoji, cfg.receipt.done_emoji, cfg.receipt.failed_emoji) == ("281", "", "")
    assert cfg.auto_like_times == 0


def test_dump_parse_round_trip() -> None:
    cfg = qqb.parse({"debounce": {"private_seconds": 3}, "trigger_prefixes": ["#"], "receipt": {"failed_emoji": "10"}})
    assert qqb.parse(qqb.dump(cfg), strict=True) == cfg
    assert qqb.parse(qqb.dump(qqb.QQBehavior()), strict=True) == qqb.QQBehavior()


def test_read_clamps_and_reports_write_rejects() -> None:
    raw = {"debounce": {"private_seconds": 99}, "chunk_chars": 10, "bogus": 1, "forward": {"char_threshold": 0}}
    issues: list[str] = []
    cfg = qqb.parse(raw, issues=issues)
    assert cfg.debounce.private_seconds == 30.0 and cfg.chunk_chars == 500 and cfg.forward.char_threshold == 1
    assert any("bogus" in i for i in issues)
    with pytest.raises(qqb.QQBehaviorError) as err:
        qqb.parse(raw, strict=True)
    assert len(err.value.issues) == 4


@pytest.mark.parametrize("raw", [
    {"group_trigger": "sometimes"},
    {"split": "word"},
    {"receipt": {"processing_emoji": "smile"}},
    {"pacing": {"min_gap_seconds": 3, "max_gap_seconds": 1}},
    {"forward": {"image_threshold": 1}},
    {"notices": {"task_failed": ""}},
    {"preempt": "yes"},
    {"chunk_chars": 1000.5},
])
def test_invalid_values_rejected_on_write(raw) -> None:
    with pytest.raises(qqb.QQBehaviorError):
        qqb.parse(raw, strict=True)
    qqb.parse(raw)  # reading never raises


def test_merge_is_deep_and_lists_replace() -> None:
    base = qqb.dump(qqb.QQBehavior())
    merged = qqb.merge(base, {"pacing": {"min_gap_seconds": 1}, "trigger_prefixes": ["#"]})
    cfg = qqb.parse(merged, strict=True)
    assert cfg.pacing.min_gap_seconds == 1 and cfg.pacing.max_gap_seconds == 4.0
    assert cfg.trigger_prefixes == ("#",)
