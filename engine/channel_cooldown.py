"""Channel cooldown after daily-quota / billing failures, shared by all workers.

A channel that reported its quota or balance exhausted is not asked again until
the cooldown ends. Scope is ``"<channel_id>/<model>"`` (a configured channel,
never key material); an empty scope (a session override that replaced the
address or key) never cools down.

Storage is a small SQLite table under ``<workspace>/data``; every operation is
one short transaction, so several engine workers can share it.
"""
from __future__ import annotations

import logging
import math
import sqlite3
import time
from contextlib import closing
from pathlib import Path
from typing import Any, Callable

log = logging.getLogger(__name__)

DB_NAME = "channel_cooldowns.sqlite3"


def cooldown_scope(channel_id: str, model: str) -> str:
    channel_id = str(channel_id or "").strip()
    return f"{channel_id}/{str(model or '').strip()}" if channel_id else ""


class ChannelCooldowns:
    def __init__(self, path: Path | str, *, default_sec: float = 900.0, min_sec: float = 60.0,
                 max_sec: float = 86400.0, clock: Callable[[], float] = time.time) -> None:
        self.path = Path(path)
        self.default_sec = float(default_sec)
        self.min_sec = float(min_sec)
        self.max_sec = max(float(max_sec), self.min_sec)
        self._clock = clock

    @classmethod
    def from_config(cls, workspace_root: Path | str, runtime_cfg: dict[str, Any], *,
                    clock: Callable[[], float] = time.time) -> "ChannelCooldowns | None":
        """The store configured by ``engine.cooldown``; None when disabled."""
        from clonoth_runtime import get_bool, get_float
        if not get_bool(runtime_cfg, "engine.cooldown.enabled", True):
            return None
        return cls(
            Path(workspace_root).resolve() / "data" / DB_NAME,
            default_sec=get_float(runtime_cfg, "engine.cooldown.default_sec", 900.0, min_value=1.0),
            min_sec=get_float(runtime_cfg, "engine.cooldown.min_sec", 60.0, min_value=0.0),
            max_sec=get_float(runtime_cfg, "engine.cooldown.max_sec", 86400.0, min_value=1.0),
            clock=clock,
        )

    def _connect(self) -> sqlite3.Connection:
        self.path.parent.mkdir(parents=True, exist_ok=True)
        db = sqlite3.connect(str(self.path), timeout=5.0)
        db.execute("PRAGMA journal_mode=WAL")
        db.execute("CREATE TABLE IF NOT EXISTS cooldowns (scope TEXT PRIMARY KEY, until REAL NOT NULL, kind TEXT)")
        return db

    def remaining(self, scope: str) -> float:
        """Seconds left in the scope's cooldown; 0 when not cooling down."""
        if not scope or not self.path.exists():
            return 0.0
        try:
            with closing(self._connect()) as db:
                row = db.execute("SELECT until FROM cooldowns WHERE scope=?", (scope,)).fetchone()
        except sqlite3.Error as exc:
            log.warning("channel cooldown read failed: %s", exc)
            return 0.0
        return max(0.0, row[0] - self._clock()) if row else 0.0

    def record(self, scope: str, kind: str, retry_after: float | None = None) -> float:
        """Start a cooldown; returns its length in seconds (0 when nothing was written)."""
        if not scope:
            return 0.0
        seconds = retry_after if retry_after is not None and math.isfinite(retry_after) else self.default_sec
        seconds = min(self.max_sec, max(self.min_sec, seconds))
        now = self._clock()
        try:
            with closing(self._connect()) as db, db:
                db.execute("INSERT OR REPLACE INTO cooldowns (scope, until, kind) VALUES (?, ?, ?)",
                           (scope, now + seconds, kind))
                db.execute("DELETE FROM cooldowns WHERE until < ?", (now,))
        except sqlite3.Error as exc:
            log.warning("channel cooldown write failed: %s", exc)
            return 0.0
        return seconds

    def clear(self, scope: str) -> None:
        """End the scope's cooldown after a successful call (writes only if a row exists)."""
        if not scope or not self.path.exists():
            return
        try:
            with closing(self._connect()) as db, db:
                if db.execute("SELECT 1 FROM cooldowns WHERE scope=?", (scope,)).fetchone():
                    db.execute("DELETE FROM cooldowns WHERE scope=?", (scope,))
        except sqlite3.Error as exc:
            log.warning("channel cooldown clear failed: %s", exc)
