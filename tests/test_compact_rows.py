"""Compaction write-back rewrites rows by id atomically and keeps rows appended meanwhile."""
from __future__ import annotations

import pytest

import clonoth_fs
from engine.conversation_store import ConversationStore, Message


def _msg(mid: str, task: str = "") -> Message:
    return Message(id=mid, role="user", content=mid, source_task_id=task or mid)


def _ids(store: ConversationStore, sid: str) -> list[str]:
    store.invalidate_cache(sid)
    return [m.id for m in store.load(sid)]


def test_summary_takes_first_removed_slot_and_late_rows_survive(tmp_path):
    store = ConversationStore(tmp_path)
    store.append_batch("s", [_msg("a"), _msg("b"), _msg("c"), _msg("d")])
    store.load("s")
    # Appended by another process after the compactor's read.
    store.append_batch("s", [_msg("late-1"), _msg("late-2")])
    summary = Message(id="summary", role="user", content="sum", message_type="summary")
    assert store.compact_rows("s", {"a", "b"}, [summary]) == 2
    assert _ids(store, "s") == ["summary", "c", "d", "late-1", "late-2"]
    assert [p.name for p in tmp_path.iterdir()] == ["s.jsonl"]


def test_oversized_file_drops_unloaded_head(tmp_path, monkeypatch):
    # load() reads only the tail of a file over _MAX_LOAD_FILE_BYTES; the head the
    # compactor never saw must not survive in front of the summary.
    monkeypatch.setattr(ConversationStore, "_MAX_LOAD_FILE_BYTES", 2000)
    store = ConversationStore(tmp_path)
    store.append_batch("s", [_msg(f"m{i:03d}") for i in range(100)])
    loaded = [m.id for m in store.load("s")]
    assert loaded[0] != "m000" and loaded[-1] == "m099"
    summary = Message(id="summary", role="user", content="sum", message_type="summary")
    assert store.compact_rows("s", set(loaded[:-2]), [summary]) == len(loaded) - 2
    monkeypatch.setattr(ConversationStore, "_MAX_LOAD_FILE_BYTES", 10 * 1024 * 1024)
    assert _ids(store, "s") == ["summary", "m098", "m099"]
    # No removed id present: nothing is rewritten, the head is not touched.
    assert store.compact_rows("s", {"gone"}, [summary]) == 0
    assert _ids(store, "s") == ["summary", "m098", "m099"]


def test_failed_replace_keeps_original_file(tmp_path, monkeypatch):
    store = ConversationStore(tmp_path)
    store.append_batch("s", [_msg("a"), _msg("b")])
    before = (tmp_path / "s.jsonl").read_bytes()

    def boom(src, dst):
        raise OSError("disk gone")

    monkeypatch.setattr(clonoth_fs.os, "replace", boom)
    with pytest.raises(OSError):
        store.compact_rows("s", {"a"}, [_msg("summary")])
    assert (tmp_path / "s.jsonl").read_bytes() == before
    assert [p.name for p in tmp_path.iterdir()] == ["s.jsonl"]


def test_router_compact_keeps_rows_appended_between_read_and_write(tmp_path, monkeypatch):
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    state = SupervisorState(
        workspace_root=tmp_path,
        eventlog=EventLog(tmp_path / "events.jsonl", run_id="compact-rows"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    sid = state.get_or_create_session(channel="test", conversation_key="test:compact-rows")
    store = ConversationStore(tmp_path / "data" / "conversations")
    store.append_batch(sid, [_msg(f"h{i}", f"task-{i}") for i in range(5)])

    real = ConversationStore.compact_rows

    def append_then_compact(self, session_id, removed_ids, inserted):
        # The engine appends the next turn while the supervisor holds the read.
        ConversationStore(self._data_dir).append(session_id, _msg("late", "task-late"))
        return real(self, session_id, removed_ids, inserted)

    monkeypatch.setattr(ConversationStore, "compact_rows", append_then_compact)
    result = state._apply_compact_via_conv_store_locked(sid, "summary text", keep_recent=1, threshold_tokens=0)
    assert result["after"] < result["before"]
    rows = ConversationStore(tmp_path / "data" / "conversations").load(sid)
    assert [m.id for m in rows][1:] == ["h4", "late"]
    assert rows[0].message_type == "summary"
