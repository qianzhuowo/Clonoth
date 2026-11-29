"""Session-level conversation store.

Phase 0 + Phase 1 of the Session Conversation Store design.
Provides a typed Message model and a JSONL-backed ConversationStore
that serves as the session-level single source of truth for conversation history.

See: data/session_conversation_store_design.md
"""
from __future__ import annotations

import json
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from clonoth_fs import atomic_write_text, commit_temp, discard_temp, open_temp


# ---------------------------------------------------------------------------
#  MessageType: 消息细分类型常量
#  与 LLM API 的 role 分离，用于去重、剥离、格式转换等内部逻辑。
#  例如 role=user + message_type=tool_result 表示工具结果而非真实用户输入。
# ---------------------------------------------------------------------------

class MessageType:
    USER_INPUT = "user_input"
    ASSISTANT = "assistant"
    TOOL_RESULT = "tool_result"
    SYSTEM = "system"
    SUMMARY = "summary"
    DYNAMIC_CONTEXT = "dynamic_context"


def is_dynamic_context(message: Any) -> bool:
    """Recognise runtime dictionaries and persisted dynamic-context messages."""
    if isinstance(message, Message):
        return message.message_type == MessageType.DYNAMIC_CONTEXT or bool(message.meta.get("_dynamic"))
    if isinstance(message, dict):
        meta = message.get("_meta") or message.get("meta") or {}
        return bool(
            message.get("_dynamic")
            or message.get("message_type") == MessageType.DYNAMIC_CONTEXT
            or meta.get("message_type") == MessageType.DYNAMIC_CONTEXT
            or meta.get("_dynamic")
        )
    return False


# ---------------------------------------------------------------------------
#  Message: 标准化消息对象，替代裸 dict
#  所有消息（user/assistant/system/tool_result）统一用此类表示。
#  to_dict / from_dict 实现 JSONL 序列化/反序列化。
# ---------------------------------------------------------------------------

@dataclass
class Message:
    id: str                          # UUID，全局唯一
    # [2026-05-01] role 增加 tool。
    # 原因：真 native formatter 会生成 role=tool 消息；存储层必须原样保存，
    # 目的：下一轮恢复历史时仍能满足原生工具调用的 tool_call_id 配对要求。
    role: str                        # user / assistant / system / tool
    # [AutoC 2026-06-01] Why: task-local image retention requires persisted
    # user messages to keep provider-style multimodal blocks. How: allow either
    # plain text or a list of content-part dictionaries. Purpose: JSONL history
    # can round-trip images for the active task while runner strips them for
    # cross-task reloads.
    content: str | list[dict[str, Any]]  # 消息文本内容或多模态内容块
    message_type: str = ""           # MessageType 常量，细分类型
    created_at: str = ""             # ISO 8601 时间戳
    meta: dict[str, Any] = field(default_factory=dict)  # 元数据（provider, tool_mode 等），用 dict 存储不依赖 MessageMeta 类
    source_node_id: str = ""         # 产生该消息的节点 ID
    source_task_id: str = ""         # 产生该消息的 task ID
    ephemeral: bool = False          # 临时消息（dynamic context 等），不持久化到 store
    tool_calls: list = field(default_factory=list)  # assistant 消息的工具调用列表
    # [2026-05-01] 新增 role=tool 的原生工具结果字段。
    # 怎么改：把 tool_call_id 与 name 作为 Message 的一等字段参与 JSONL 序列化。
    # 目的：ConversationStore 读取后可以还原 OpenAI/Responses 等原生工具历史。
    tool_call_id: str = ""           # role=tool 消息关联的 assistant.tool_calls[].id
    name: str = ""                   # role=tool 消息关联的工具名
    # Host-only history: deliberately separate from content and replayable meta.
    response_info: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """序列化为存储格式。仅包含非空字段以减小 JSONL 体积。"""
        # [AutoC 2026-06-01] Why: list content is already JSON-serializable and
        # must not be coerced to text before storage. How: assign self.content
        # unchanged to the dict. Purpose: from_dict can restore multimodal user
        # input for same-task history reconstruction.
        d: dict[str, Any] = {"id": self.id, "role": self.role, "content": self.content}
        if self.message_type:
            d["message_type"] = self.message_type
        if self.created_at:
            d["created_at"] = self.created_at
        if self.meta:
            d["meta"] = self.meta
        if self.source_node_id:
            d["source_node_id"] = self.source_node_id
        if self.source_task_id:
            d["source_task_id"] = self.source_task_id
        if self.ephemeral:
            d["ephemeral"] = True
        if self.tool_calls:
            d["tool_calls"] = self.tool_calls
        # [2026-05-01] 持久化原生 role=tool 结果的配对字段。
        # 原因：只保存 role/content 会丢失 tool_call_id，下一轮发送给 LLM 时无法配对。
        if self.tool_call_id:
            d["tool_call_id"] = self.tool_call_id
        if self.name:
            d["name"] = self.name
        if self.response_info:
            d["response_info"] = self.response_info
        return d

    @classmethod
    def from_dict(cls, data: dict) -> "Message":
        """从 JSONL 行反序列化。对缺失字段提供安全默认值。"""
        return cls(
            id=data.get("id", ""),
            role=data.get("role", "user"),
            # [AutoC 2026-06-01] Why: stored multimodal content must survive a
            # JSONL reload. How: pass through str or list content unchanged;
            # invalid/missing content still falls back to an empty string via
            # data.get. Purpose: Message remains compatible with legacy text
            # records and new attachment records.
            content=data.get("content", ""),
            message_type=data.get("message_type", ""),
            created_at=data.get("created_at", ""),
            meta=data.get("meta", {}),
            source_node_id=data.get("source_node_id", ""),
            source_task_id=data.get("source_task_id", ""),
            ephemeral=data.get("ephemeral", False),
            tool_calls=data.get("tool_calls", []),
            # [2026-05-01] 反序列化 role=tool 的配对字段。
            # 目的：从 JSONL 恢复的历史与运行时内存消息保持同一结构。
            tool_call_id=str(data.get("tool_call_id") or ""),
            name=str(data.get("name") or ""),
            response_info=dict(data.get("response_info") or {}),
        )


# ---------------------------------------------------------------------------
#  ConversationStore: Session 级别的 JSONL 对话存储
#  每个 session 一个 .jsonl 文件，追加写入，不覆盖。
#  带内存缓存，cache miss 时从文件加载。
# ---------------------------------------------------------------------------

class ConversationStore:
    """Session-level conversation store backed by JSONL files.

    Storage layout:  {data_dir}/{session_id}.jsonl
    Each line is one Message serialized as JSON.
    """

    _MAX_CACHED_SESSIONS = 16
    _MAX_CACHEABLE_FILE_BYTES = 5 * 1024 * 1024
    _MAX_LOAD_FILE_BYTES = 10 * 1024 * 1024

    def __init__(self, data_dir: str | Path):
        self._data_dir = Path(data_dir)
        # 确保存储目录存在
        self._data_dir.mkdir(parents=True, exist_ok=True)
        # session_id -> list[Message] 的 LRU 内存缓存（按访问顺序维护）
        self._cache: dict[str, list[Message]] = {}

    def _put_cache(self, session_id: str, messages: list[Message]) -> None:
        self._cache.pop(session_id, None)
        while len(self._cache) >= self._MAX_CACHED_SESSIONS:
            self._cache.pop(next(iter(self._cache)), None)
        self._cache[session_id] = messages

    # ── 写入 ──

    def append(self, session_id: str, message: Message) -> None:
        """追加一条消息到 session 的 JSONL 文件。

        ephemeral 消息跳过写入（不持久化）。
        写入后同步更新内存缓存（如果已加载）。
        """
        if message.ephemeral:
            return
        path = self._data_dir / f"{session_id}.jsonl"
        with open(path, "a", encoding="utf-8") as f:
            f.write(json.dumps(message.to_dict(), ensure_ascii=False) + "\n")
        # 如果缓存中有该 session，同步追加并刷新 LRU 位置
        if session_id in self._cache:
            msgs = self._cache.pop(session_id)
            msgs.append(message)
            self._cache[session_id] = msgs

    def append_batch(self, session_id: str, messages: list[Message]) -> None:
        """批量追加（一次文件 I/O）。写入后使缓存失效以保证一致性。"""
        path = self._data_dir / f"{session_id}.jsonl"
        with open(path, "a", encoding="utf-8") as f:
            for msg in messages:
                if not msg.ephemeral:
                    f.write(json.dumps(msg.to_dict(), ensure_ascii=False) + "\n")
        # 批量写入后使缓存失效，下次 load 时重新从文件读取
        self._cache.pop(session_id, None)

    # ── 读取 ──

    def load(self, session_id: str) -> list[Message]:
        """加载 session 的全部消息。优先从内存缓存读取，cache miss 时从文件加载。"""
        if session_id in self._cache:
            msgs = self._cache.pop(session_id)
            self._cache[session_id] = msgs
            return msgs
        path = self._data_dir / f"{session_id}.jsonl"
        messages: list[Message] = []
        file_size = 0
        if path.exists():
            try:
                file_size = path.stat().st_size
            except OSError:
                file_size = 0
            if file_size > self._MAX_LOAD_FILE_BYTES:
                # 超大会话文件（>10MB）：只从文件尾部截取最近 _MAX_LOAD_FILE_BYTES 字节，防止单次加载撑爆 Worker 内存
                with open(path, "rb") as bf:
                    bf.seek(max(0, file_size - self._MAX_LOAD_FILE_BYTES))
                    raw_tail = bf.read().decode("utf-8", errors="ignore")
                if "\n" in raw_tail:
                    raw_tail = raw_tail.split("\n", 1)[1]
                for line in raw_tail.splitlines():
                    line = line.strip()
                    if line:
                        try:
                            messages.append(Message.from_dict(json.loads(line)))
                        except Exception:
                            pass
            else:
                with open(path, "r", encoding="utf-8") as f:
                    for line in f:
                        line = line.strip()
                        if line:
                            try:
                                messages.append(Message.from_dict(json.loads(line)))
                            except Exception:
                                pass  # 跳过损坏行，不中断加载
        if file_size <= self._MAX_CACHEABLE_FILE_BYTES:
            self._put_cache(session_id, messages)
        return messages

    # ── 清理 ──

    def delete(self, session_id: str) -> None:
        """删除 session 的对话存储文件和缓存。用于 context_reset reason=clear。"""
        path = self._data_dir / f"{session_id}.jsonl"
        if path.exists():
            path.unlink()
        self._cache.pop(session_id, None)

    def replace_all(self, session_id: str, messages: list[Message]) -> None:
        """Replace the whole session file with ``messages`` in one atomic write.

        For full rewrites (retry truncation, update_message). Rows appended by
        another process after the caller loaded are lost; compaction uses
        compact_rows, which keeps them.
        """
        path = self._data_dir / f"{session_id}.jsonl"
        atomic_write_text(path, "".join(
            json.dumps(m.to_dict(), ensure_ascii=False) + "\n" for m in messages if not m.ephemeral
        ))
        self._cache.pop(session_id, None)

    def _rewrite_rows(self, session_id: str, make_transform) -> int:
        """Atomically rewrite a session file row by row; the one in-place edit path.

        ``make_transform()`` returns a fresh ``transform(row) -> (new_row, changes)``
        for every pass: ``None`` drops the row, a list writes several rows in its
        place, returning ``row`` itself copies it byte for byte. Only counted
        changes make the rewrite happen; an uncounted edit (``changes == 0``)
        is written only alongside counted ones. The file goes through a
        clonoth_fs temp file and replace. Other writers only append (another
        process may add a line meanwhile), so the rewrite is redone when the
        file grew while it was being copied, and given up (returns 0) after five
        tries. Returns the number of changes.
        """
        path = self._data_dir / f"{session_id}.jsonl"
        if not path.is_file():
            return 0
        for _ in range(5):
            size = path.stat().st_size
            changes = 0
            transform = make_transform()
            dst, tmp = open_temp(path)
            committed = False
            try:
                with open(path, "rb") as src:
                    for raw in src:
                        line = raw.decode("utf-8", errors="replace")
                        if line.strip():
                            try:
                                row = json.loads(line)
                            except json.JSONDecodeError:
                                row = None
                            if isinstance(row, dict):
                                new_row, n = transform(row)
                                changes += n
                                if new_row is not row:
                                    rows = [] if new_row is None else new_row if isinstance(new_row, list) else [new_row]
                                    raw = "".join(
                                        json.dumps(r, ensure_ascii=False) + "\n" for r in rows
                                    ).encode("utf-8")
                        dst.write(raw)
                if not changes:
                    return 0
                if path.stat().st_size == size:
                    commit_temp(dst, tmp, path)
                    committed = True
            finally:
                if not committed:
                    discard_temp(dst, tmp)
            if committed:
                break
        else:
            return 0
        self.invalidate_cache(session_id)
        return changes

    def remove_messages(self, session_id: str, message_ids: set[str] | list[str]) -> int:
        """Atomically remove targeted rows without truncating a large session's head."""
        ids = set(message_ids)
        if not ids:
            return 0

        def drop(row: dict) -> tuple[Any, int]:
            return (None, 1) if row.get("id") in ids else (row, 0)

        return self._rewrite_rows(session_id, lambda: drop)

    def compact_rows(self, session_id: str, removed_ids: set[str], inserted: list[Message]) -> int:
        """Replace the compacted head of the file with ``inserted``.

        Compaction write-back. ``removed_ids`` is a prefix of what the caller
        loaded; ``inserted`` takes the slot of the first of them. Rows before
        that slot are dropped too: they exist only when the file was larger
        than ``_MAX_LOAD_FILE_BYTES``, so ``load`` never returned them and the
        summary already stands in for everything older. Rows appended after
        the caller loaded the history are not in ``removed_ids`` and stay.
        With no ``removed_ids`` (an empty branch prefix) ``inserted`` goes
        before the first row. The file is streamed row by row, never read
        whole. Returns the number of changed rows; 0 means nothing was written
        (no row matched, or the file kept growing during the rewrite).
        """
        ids = set(removed_ids)
        new_rows = [m.to_dict() for m in inserted if not m.ephemeral]
        if not ids and not new_rows:
            return 0

        def make_transform():
            placed = False

            def transform(row: dict) -> tuple[Any, int]:
                nonlocal placed
                if not ids and not placed:
                    placed = True
                    return [*new_rows, row], 1
                if row.get("id") not in ids:
                    # Unloaded head of an oversized file: older than the summary.
                    # Uncounted, so no matching row means no rewrite at all.
                    return (row, 0) if placed or not ids else (None, 0)
                if placed:
                    return None, 1
                placed = True
                return new_rows, 1

            return transform

        return self._rewrite_rows(session_id, make_transform)

    def strip_thought_signatures(self, session_id: str) -> int:
        """Remove thought signatures from the stored history (text and tool calls stay).

        Used after a provider rejected a signature, so later turns do not replay it.
        Returns the number of signatures removed.
        """
        from engine.inference.thought_signatures import strip_message

        return self._rewrite_rows(session_id, lambda: strip_message)

    def update_message(self, session_id: str, msg_id: str, new_data: dict) -> bool:
        """按 id 替换 session 中的一条消息。

        [AutoC 2026-06-18] Why: output chain reject 需要把原 finish "ok" result
        更新为 reject reason。How: load → 找到 msg_id → 替换 → replace_all 写回。
        Purpose: JSONL 中的 finish result 能正确反映 reject 状态。
        返回 True 表示替换成功，False 表示未找到。
        """
        stored = self.load(session_id)
        for i, m in enumerate(stored):
            if m.id == msg_id:
                if isinstance(new_data, dict):
                    # Merge old message's durable fields into new_data so
                    # the replacement doesn't lose id/timestamps/source info.
                    merged = dict(new_data)
                    merged.setdefault("id", m.id)
                    merged.setdefault("created_at", m.created_at)
                    merged.setdefault("source_node_id", m.source_node_id)
                    merged.setdefault("source_task_id", m.source_task_id)
                    merged.setdefault("message_type", m.message_type)
                    merged.setdefault("response_info", m.response_info)
                    # Runtime _meta → storage meta
                    if "_meta" in merged and "meta" not in merged:
                        merged["meta"] = merged.pop("_meta")
                    stored[i] = Message.from_dict(merged)
                else:
                    stored[i] = new_data
                self.replace_all(session_id, stored)
                return True
        return False

    # ── 查询 ──

    def message_count(self, session_id: str) -> int:
        """返回 session 中的消息总数。"""
        return len(self.load(session_id))

    def fork(self, source_session_id: str, target_session_id: str) -> int:
        """将 source session 的非 system 消息复制到 target session。

        用于 context_mode=fork 场景：子节点从父 session 复制历史后独立演化。
        target session 必须是空的（新创建的），已有内容则跳过，防止重复复制。
        返回实际复制的消息数量。
        """
        if self.message_count(target_session_id) > 0:
            return 0  # target 已有内容，不重复复制
        source_msgs = self.load(source_session_id)
        if not source_msgs:
            return 0
        # 过滤 system 消息——子节点有自己的 system prompt，不需要父节点的
        non_system = [m for m in source_msgs if m.role != "system" and not is_dynamic_context(m)]
        if non_system:
            self.append_batch(target_session_id, non_system)
        return len(non_system)

    def invalidate_cache(self, session_id: str) -> None:
        """手动使缓存失效，下次 load 时强制从文件重新读取。"""
        self._cache.pop(session_id, None)
