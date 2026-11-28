"""engine.channel_cooldown: write, hit, clear on success, expiry, empty scope."""
from __future__ import annotations

from engine.channel_cooldown import DB_NAME, ChannelCooldowns, cooldown_scope


class Clock:
    def __init__(self, t: float = 1_000_000.0) -> None:
        self.t = t

    def __call__(self) -> float:
        return self.t


def _store(tmp_path, clock, **kw):
    return ChannelCooldowns(tmp_path / "data" / DB_NAME, clock=clock, **kw)


def test_scope_is_channel_and_model():
    assert cooldown_scope("relay", "gpt-x") == "relay/gpt-x"
    assert cooldown_scope("", "gpt-x") == ""


def test_record_hit_and_expire(tmp_path):
    clock = Clock()
    store = _store(tmp_path, clock)
    assert store.remaining("a/m") == 0
    assert store.record("a/m", "daily_quota") == 900
    assert store.remaining("a/m") == 900
    assert store.remaining("b/m") == 0
    clock.t += 899
    assert store.remaining("a/m") == 1
    clock.t += 2
    assert store.remaining("a/m") == 0


def test_retry_after_is_bounded(tmp_path):
    store = _store(tmp_path, Clock(), min_sec=60, max_sec=3600)
    assert store.record("a/m", "billing", 5) == 60
    assert store.record("a/m", "billing", 999_999) == 3600
    assert store.record("a/m", "billing", 120) == 120


def test_success_clears(tmp_path):
    store = _store(tmp_path, Clock())
    store.record("a/m", "daily_quota")
    store.clear("a/m")
    assert store.remaining("a/m") == 0


def test_shared_between_instances(tmp_path):
    clock = Clock()
    _store(tmp_path, clock).record("a/m", "daily_quota", 300)
    assert _store(tmp_path, clock).remaining("a/m") == 300


def test_empty_scope_never_written(tmp_path):
    store = _store(tmp_path, Clock())
    assert store.record("", "daily_quota") == 0
    assert store.remaining("") == 0
    assert not store.path.exists()


def test_reads_do_not_create_the_database(tmp_path):
    store = _store(tmp_path, Clock())
    store.remaining("a/m")
    store.clear("a/m")
    assert not store.path.exists()


def test_from_config(tmp_path):
    cfg = {"engine": {"cooldown": {"enabled": True, "default_sec": 120}}}
    store = ChannelCooldowns.from_config(tmp_path, cfg)
    assert store.path == (tmp_path.resolve() / "data" / DB_NAME) and store.default_sec == 120
    assert ChannelCooldowns.from_config(tmp_path, {"engine": {"cooldown": {"enabled": False}}}) is None


def test_resolve_provider_scope_and_session_override(tmp_path):
    from types import SimpleNamespace
    from engine.model import resolve_provider

    cfg = {"channels": [{"id": "main", "type": "openai", "base_url": "http://gw/v1", "api_key": "k", "model": "m1"}]}
    node = SimpleNamespace(id="qq.orchestrator")
    assert resolve_provider(tmp_path, node, cfg=cfg).cooldown_scope == "main/m1"
    assert resolve_provider(tmp_path, node, {"model": "m2"}, cfg=cfg).cooldown_scope == "main/m2"
    assert resolve_provider(tmp_path, node, {"api_key": "other"}, cfg=cfg).cooldown_scope == ""
    assert resolve_provider(tmp_path, node, {"base_url": "http://elsewhere/v1"}, cfg=cfg).cooldown_scope == ""
