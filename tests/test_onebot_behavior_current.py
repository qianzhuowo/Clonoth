"""adapters.onebot.behavior.current(): re-parse only on change, keep last good value, obsolete env warning."""
from __future__ import annotations

import logging
from pathlib import Path

import pytest

from _onebot_runtime import load_runtime


def test_current_caches_reloads_and_survives_broken_yaml(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog: pytest.LogCaptureFixture,
) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    behavior = runtime.behavior
    path = behavior.CONFIG_PATH
    path.parent.mkdir(parents=True, exist_ok=True)
    assert behavior.current().debounce.private_seconds == 0.0  # no file -> defaults

    path.write_text("qq:\n  debounce: {private_seconds: 3}\n", encoding="utf-8")
    parses: list[object] = []
    real_parse = behavior.parse
    monkeypatch.setattr(behavior, "parse", lambda raw, **kw: parses.append(raw) or real_parse(raw, **kw))
    assert behavior.current().debounce.private_seconds == 3.0
    assert behavior.current() is behavior.current()
    assert len(parses) == 1

    path.write_text("qq:\n  debounce: {private_seconds: 5}\n  chunk_chars: 2000\n", encoding="utf-8")
    assert behavior.current().chunk_chars == 2000

    caplog.set_level(logging.WARNING)
    path.write_text("qq: [unclosed\n", encoding="utf-8")
    assert behavior.current().chunk_chars == 2000
    assert behavior.current().chunk_chars == 2000
    assert sum("unreadable" in r.getMessage() for r in caplog.records) == 1


def test_obsolete_env_warns(monkeypatch: pytest.MonkeyPatch, tmp_path: Path, caplog) -> None:
    runtime = load_runtime(monkeypatch, tmp_path)
    caplog.set_level(logging.WARNING)
    assert runtime.behavior.warn_obsolete_env({"ONEBOT_ENABLE_REACTIONS": "0", "ONEBOT_HOST": "x"}) == ["ONEBOT_ENABLE_REACTIONS"]
    assert any("ONEBOT_ENABLE_REACTIONS" in r.getMessage() for r in caplog.records)
    assert runtime.behavior.warn_obsolete_env({}) == []
