from __future__ import annotations

import asyncio
import json
import re
import threading
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from itertools import islice
from pathlib import Path
from typing import Any, Callable, Iterator


SYSTEM_SESSION_ID = "__system__"
_MAX_MEMORY_EVENTS = 1000
_MAX_MEMORY_EVENT_BYTES = 16 * 1024 * 1024
_TAIL_READ_BLOCK_BYTES = 1024 * 1024
# 事件历史文件回退扫描上限（从尾部反向定位），控制重连补发时的 IO/内存尖峰。
HISTORY_SCAN_MAX_BYTES = 16 * 1024 * 1024
# 每个订阅者队列上限；超出即清空并只留一个 stream_gap。
SUBSCRIBER_MAX_EVENTS = 2000
SUBSCRIBER_MAX_BYTES = 8 * 1024 * 1024
_SEQ_RE = re.compile(rb'"seq":\s*(\d+)')


def _now() -> datetime:
    return datetime.now(timezone.utc)


def _line_seq(line: bytes) -> int | None:
    m = _SEQ_RE.search(line, 0, 200)
    return int(m.group(1)) if m else None


class EventHistoryGap(Exception):
    """请求的 after_seq 之后的事件已不在内存环与可扫描的日志尾部中。"""

    def __init__(self, *, earliest_seq: int, latest_seq: int):
        super().__init__(f"event history gap: earliest={earliest_seq} latest={latest_seq}")
        self.earliest_seq = earliest_seq
        self.latest_seq = latest_seq


class EventSubscription:
    """一个实时订阅者的有界队列。

    append() 可能来自 scheduler、僵尸回收、后置完成线程或同步路由的线程池，
    所以非事件循环线程一律经 call_soon_threadsafe 入队。超过事件数或字节限额时
    清空队列，只留一个 ``stream_gap{subscriber_overflow}``，此后不再入队；
    消费方发出它后关闭连接。
    """

    def __init__(self, *, max_events: int = SUBSCRIBER_MAX_EVENTS, max_bytes: int = SUBSCRIBER_MAX_BYTES):
        self._loop = asyncio.get_running_loop()
        self._queue: asyncio.Queue = asyncio.Queue()
        self._bytes = 0
        self._max_events = max_events
        self._max_bytes = max_bytes
        self._overflowed = False

    def _offer(self, evt: dict[str, Any], size: int) -> None:
        if self._overflowed:
            return
        if self._queue.qsize() >= self._max_events or self._bytes + size > self._max_bytes:
            self._overflowed = True
            while not self._queue.empty():
                self._queue.get_nowait()
            self._bytes = 0
            gap = {"type": "stream_gap", "reason": "subscriber_overflow", "latest_seq": int(evt.get("seq") or 0)}
            self._queue.put_nowait((gap, 0))
            return
        self._bytes += size
        self._queue.put_nowait((evt, size))

    def publish(self, evt: dict[str, Any], size: int) -> None:
        try:
            running = asyncio.get_running_loop()
        except RuntimeError:
            running = None
        if running is self._loop:
            self._offer(evt, size)
            return
        try:
            self._loop.call_soon_threadsafe(self._offer, evt, size)
        except RuntimeError:
            pass  # 订阅者的事件循环已关闭

    async def get(self) -> dict[str, Any]:
        evt, size = await self._queue.get()
        self._bytes -= size
        return evt


@dataclass(frozen=True)
class EventAppendResult:
    event: dict[str, Any]


class EventLog:
    """Append-only JSONL event log.

    - 一行一个 JSON（UTF-8）
    - 维护 seq 单调递增（用于轮询 after_seq）；轮转为 ``.1`` 后重启也从其尾部续号
    - 进程内缓存最近事件；历史读取只走 iter_after / iter_before / iter_from（共用按 seq 定位）
    """

    def __init__(self, path: Path, run_id: str):
        self._path = path
        self._run_id = run_id
        self._lock = threading.Lock()
        self._events: list[dict[str, Any]] = []
        self._seq: int = 0
        self._subscribers: list[EventSubscription] = []

        self._path.parent.mkdir(parents=True, exist_ok=True)
        self._load_existing()

    @property
    def run_id(self) -> str:
        return self._run_id

    @property
    def path(self) -> Path:
        return self._path

    @property
    def latest_seq(self) -> int:
        return self._seq

    def _load_existing(self) -> None:
        # data_cleanup 可能刚把 events.jsonl 改名为 .1：此时从 .1 尾部取 max seq，
        # 否则重启后 seq 从 1 重新计数，客户端游标全部失效。
        source = next((p for p in self._history_files() if p.exists() and p.stat().st_size > 0), None)
        if source is None:
            return

        max_seq = 0
        recent_events: list[dict[str, Any]] = []
        # Why: ClonothZX can have hundreds of megabytes of historical events,
        # including old windows with very large task snapshots. How: read only a
        # bounded tail of the JSONL file, then parse that tail. Purpose: avoid the
        # startup RSS spike caused by parsing every old line or by sliding a
        # 5000-event window across historical large snapshots.
        for line in self._read_recent_lines(source):
            line = line.strip()
            if not line:
                continue
            try:
                evt = json.loads(line)
            except json.JSONDecodeError:
                continue
            recent_events.append(evt)
            seq = evt.get("seq")
            if isinstance(seq, int) and seq > max_seq:
                max_seq = seq

        self._seq = max_seq
        self._events = recent_events[-_MAX_MEMORY_EVENTS:]

    @staticmethod
    def _read_recent_lines(path: Path) -> list[str]:
        """Return raw JSONL lines from the bounded file tail."""
        chunks: list[bytes] = []
        total_read = 0
        newline_count = 0
        with path.open("rb") as f:
            f.seek(0, 2)
            pos = f.tell()
            while pos > 0 and newline_count <= _MAX_MEMORY_EVENTS and total_read < _MAX_MEMORY_EVENT_BYTES:
                read_size = min(_TAIL_READ_BLOCK_BYTES, pos, _MAX_MEMORY_EVENT_BYTES - total_read)
                if read_size <= 0:
                    break
                pos -= read_size
                f.seek(pos)
                chunk = f.read(read_size)
                chunks.append(chunk)
                total_read += len(chunk)
                newline_count += chunk.count(b"\n")

            # Why: if the bounded tail starts in the middle of a line, parsing it
            # would create a spurious JSON error and could displace a real event.
            # How: check the byte just before the buffer; if it is not a newline,
            # drop the first split line. Purpose: keep only complete JSONL rows.
            starts_with_complete_line = pos == 0
            if pos > 0:
                f.seek(pos - 1)
                starts_with_complete_line = f.read(1) == b"\n"

        data = b"".join(reversed(chunks))
        raw_lines = data.splitlines()
        if not starts_with_complete_line and raw_lines:
            raw_lines = raw_lines[1:]
        raw_lines = raw_lines[-_MAX_MEMORY_EVENTS:]
        return [line.decode("utf-8", errors="replace") for line in raw_lines]

    def append(
        self,
        *,
        session_id: str,
        component: str,
        type_: str,
        payload: dict[str, Any] | None = None,
        transient: bool = False,
    ) -> dict[str, Any]:
        payload = payload or {}

        with self._lock:
            self._seq += 1
            seq = self._seq

            evt = {
                "schema_version": 1,
                "seq": seq,
                "event_id": str(uuid.uuid4()),
                "ts": _now().isoformat(),
                "run_id": self._run_id,
                "session_id": session_id,
                "component": component,
                "type": type_,
                "payload": payload,
            }

            line: str | None = None
            if not transient:
                line = json.dumps(evt, ensure_ascii=False)
                with self._path.open("a", encoding="utf-8") as f:
                    f.write(line + "\n")

            self._events.append(evt)
            # Trim with hysteresis to prevent unbounded memory growth
            if len(self._events) > _MAX_MEMORY_EVENTS + 100:
                self._events = self._events[-_MAX_MEMORY_EVENTS:]
            # 在锁内入队：publish 只做 put_nowait / call_soon_threadsafe，不阻塞；
            # 这样多线程 append 时各订阅者收到的 seq 严格递增，WS 按 seq 去重不会误丢。
            subscribers = list(self._subscribers)
            if subscribers:
                if line is None:
                    line = json.dumps(evt, ensure_ascii=False, default=str)
                size = len(line.encode("utf-8"))
                for sub in subscribers:
                    sub.publish(evt, size)
        return evt

    def subscribe(self) -> EventSubscription:
        """Subscribe to all new events across all sessions (must be called on the event loop)."""
        sub = EventSubscription()
        with self._lock:
            self._subscribers.append(sub)
        return sub

    def unsubscribe(self, sub: EventSubscription) -> None:
        """Remove a subscription previously returned by subscribe()."""
        with self._lock:
            try:
                self._subscribers.remove(sub)
            except ValueError:
                pass

    # ------------------------------------------------------------------ #
    #  历史读取：iter_after（补发）/ iter_before（倒序分页）/ iter_from（有界正序）
    #  三者共用同一组按 seq 定位轮转文件的函数：_history_files 列出文件，
    #  _first_seq 判断 seq 落在哪个文件，_seek_seq 在文件内二分出字节偏移。
    # ------------------------------------------------------------------ #

    def _history_files(self) -> list[Path]:
        """events.jsonl 与全部轮转文件 events.jsonl.N（data_cleanup 轮转产生），新→旧。"""
        prefix = self._path.name + "."
        rotated = sorted(
            (int(p.name[len(prefix):]), p)
            for p in self._path.parent.glob(prefix + "*")
            if p.name[len(prefix):].isdigit()
        )
        return [self._path, *(p for _, p in rotated)]

    def _open_history(self) -> list[tuple[Any, int]]:
        """在锁内打开历史文件并记下当时的大小（新→旧）；调用方负责关闭。"""
        files: list[tuple[Any, int]] = []
        for p in self._history_files():
            try:
                f = p.open("rb")
            except FileNotFoundError:
                continue
            f.seek(0, 2)
            files.append((f, f.tell()))
        return files

    def iter_after(self, after_seq: int, *, max_bytes: int = HISTORY_SCAN_MAX_BYTES) -> Iterator[dict[str, Any]]:
        """按 seq 升序产出 seq > after_seq 的事件（WS 补发用）。

        内存环覆盖时取内存（含 transient）；否则按 seq 定位到所在的轮转文件与偏移，
        再顺序流式读到最新（只含落盘事件）。要补发的字节超过 max_bytes、历史覆盖
        不到或 after_seq 大于当前 seq 时，在首次迭代抛 EventHistoryGap（earliest_seq 为
        max_bytes 内可得的最早 seq）。只覆盖调用时已有的事件，之后的事件由实时订阅
        补齐（先订阅再调用）。
        """
        after = max(0, int(after_seq or 0))
        files: list[tuple[Any, int]] = []
        with self._lock:
            latest = self._seq
            memory = list(self._events)
            in_memory = bool(memory) and int(memory[0].get("seq") or 0) <= after + 1
            if after < latest and not in_memory:
                files = self._open_history()
        try:
            if after > latest:
                raise EventHistoryGap(earliest_seq=latest + 1, latest_seq=latest)
            if after == latest:
                return
            if in_memory:
                for e in memory:
                    if int(e.get("seq") or 0) > after:
                        yield e
                return
            for f, start, end in _locate_after(files, after, max_bytes, latest):
                for _off, raw in _forward_lines(f, start, end):
                    try:
                        evt = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if int(evt.get("seq") or 0) > after:
                        yield evt
        finally:
            for f, _ in files:
                f.close()

    def iter_before(
        self, before_seq: int | None = None, *, max_bytes: int = HISTORY_SCAN_MAX_BYTES,
    ) -> Iterator[dict[str, Any]]:
        """按 seq 降序产出 seq < before_seq 的事件（None 表示从最新一条开始）。

        iter_after 的反向对偶（监控与配置变更列表用）：先内存环（含 transient），再在
        历史文件中按 seq 定位到 before_seq 所在文件与偏移，从那里反向逐行读（只含落盘
        事件）；整段都更新的文件直接跳过，max_bytes 只计实际读取的字节。读到上限仍未
        到最旧文件头时抛 EventHistoryGap（earliest_seq 为最后产出的 seq，可作续读游标）；
        读完全部历史则正常结束。
        """
        with self._lock:
            latest = self._seq
            memory = list(self._events)
            files = self._open_history()
        cursor = latest + 1 if before_seq is None else int(before_seq)
        try:
            for e in reversed(memory):
                seq = int(e.get("seq") or 0)
                if seq < cursor:
                    cursor = seq
                    yield e
            if memory:
                cursor = min(cursor, int(memory[0].get("seq") or 0))
            budget = max_bytes
            for f, size in files:
                first = _first_seq(f)
                if first is None or first >= cursor:
                    continue
                end = _seek_seq(f, size, cursor)
                try:
                    for _off, line in _reverse_lines(f, end, budget):
                        seq = _line_seq(line)
                        if seq is None or seq >= cursor:
                            continue
                        try:
                            evt = json.loads(line)
                        except json.JSONDecodeError:
                            continue
                        cursor = seq
                        yield evt
                except _ScanLimit:
                    raise EventHistoryGap(earliest_seq=cursor, latest_seq=latest) from None
                budget -= end
        finally:
            for f, _ in files:
                f.close()

    def iter_from(self, seq: int, *, max_bytes: int = HISTORY_SCAN_MAX_BYTES) -> Iterator[dict[str, Any]]:
        """按 seq 升序产出 seq >= seq 的落盘事件，直到最新（监控列表补读与详情用）。

        与 iter_after 不同：边读边产出，读满 max_bytes 仍未到最新时才抛 EventHistoryGap
        （earliest_seq 为第一条没读到的 seq），调用方据此知道结果不完整；seq 早于最旧文件时从
        最旧文件头开始。
        """
        target = max(0, int(seq or 0))
        with self._lock:
            latest = self._seq
            files = self._open_history()
        try:
            budget = max_bytes
            for f, start, end in _locate_from(files, target):
                for off, raw in _forward_lines(f, start, end):
                    budget -= len(raw) + 1
                    if budget < 0:
                        raise EventHistoryGap(earliest_seq=_line_seq(raw) or latest + 1, latest_seq=latest)
                    try:
                        evt = json.loads(raw)
                    except json.JSONDecodeError:
                        continue
                    if int(evt.get("seq") or 0) >= target:
                        yield evt
        finally:
            for f, _ in files:
                f.close()

    def _read_after(
        self, after_seq: int, keep: Callable[[dict[str, Any]], bool], limit: int | None,
    ) -> list[dict[str, Any]]:
        # 轮询接口语义：请求范围已过期时返回内存中最近的窗口（调用方据此拿到当前 seq）。
        try:
            return list(islice(filter(keep, self.iter_after(after_seq)), limit))
        except EventHistoryGap:
            with self._lock:
                memory = list(self._events)
            recent = (e for e in memory if int(e.get("seq") or 0) > after_seq and keep(e))
            return list(islice(recent, limit))

    def list_events(self, *, session_id: str, after_seq: int = 0, limit: int | None = None) -> list[dict[str, Any]]:
        return self._read_after(after_seq, lambda e: e.get("session_id") == session_id, limit)

    def list_all_events(
        self, *, after_seq: int = 0, types: set[str] | None = None, limit: int | None = None,
    ) -> list[dict[str, Any]]:
        """返回所有 session 中 seq > after_seq 的事件（可按类型过滤、限条数）。"""
        return self._read_after(after_seq, lambda e: not types or str(e.get("type")) in types, limit)

    def last_boot_run_id(self) -> str | None:
        # 从尾部倒序找到最近一次 boot 事件
        for e in reversed(self._events):
            if e.get("type") == "boot":
                return e.get("run_id")
        return None


class _ScanLimit(Exception):
    pass


# 文件内二分定位收敛到这个范围后改为顺序扫描。
_SEEK_LINEAR_BYTES = 64 * 1024


def _first_seq(f: Any) -> int | None:
    """文件第一行的 seq（空文件或首行无法识别为 None）。"""
    f.seek(0)
    return _line_seq(f.read(256))


def _line_start_at(f: Any, pos: int, end: int) -> int:
    """pos 处或之后的第一个行首偏移（没有则为 end）。"""
    if pos <= 0:
        return 0
    f.seek(pos - 1)
    while f.tell() < end:
        block = f.read(_SEEK_LINEAR_BYTES)
        if not block:
            break
        i = block.find(b"\n")
        if i >= 0:
            return min(end, f.tell() - len(block) + i + 1)
    return end


def _seek_seq(f: Any, size: int, seq: int) -> int:
    """第一条 seq >= seq 的行的起始偏移（没有则为 size）。

    同一文件内各行按 seq 递增追加，所以按字节二分：每步只读中点之后的一个行首，
    O(log n) 次小读；收敛到 _SEEK_LINEAR_BYTES 内或遇到无法识别的行时顺序扫描。
    """
    lo, hi = 0, size  # lo 是行首且之前各行 seq < 目标；答案在 [lo, hi]
    while hi - lo > _SEEK_LINEAR_BYTES:
        off = _line_start_at(f, (lo + hi) // 2, hi)
        if off >= hi:
            break
        f.seek(off)
        found = _line_seq(f.read(256))
        if found is None:
            break
        if found >= seq:
            hi = off
        else:
            lo = off
    for off, line in _forward_lines(f, lo, hi):
        found = _line_seq(line)
        if found is not None and found >= seq:
            return off
    return hi


def _forward_lines(f: Any, start: int, end: int) -> Iterator[tuple[int, bytes]]:
    """从行首 start 起顺序产出 [start, end) 内的完整非空行 (偏移, 去空白内容)。"""
    f.seek(start)
    pos = start
    while pos < end:
        raw = f.readline()
        if not raw or pos + len(raw) > end:
            break
        off, pos = pos, pos + len(raw)
        line = raw.strip()
        if line:
            yield off, line


def _reverse_lines(f: Any, end: int, limit: int) -> Iterator[tuple[int, bytes]]:
    """从 end 往前逐行产出 (行起始偏移, 行内容)；读取超过 limit 字节抛 _ScanLimit。"""
    pos = end
    head = b""
    while pos > 0:
        if end - pos >= limit:
            raise _ScanLimit
        size = min(_TAIL_READ_BLOCK_BYTES, pos)
        pos -= size
        f.seek(pos)
        parts = (f.read(size) + head).split(b"\n")
        head = parts[0]
        off = pos + len(head) + 1
        lines: list[tuple[int, bytes]] = []
        for part in parts[1:]:
            lines.append((off, part))
            off += len(part) + 1
        for item in reversed(lines):
            if item[1].strip():
                if end - item[0] > limit:
                    raise _ScanLimit
                yield item
    if head.strip():
        if end > limit:
            raise _ScanLimit
        yield 0, head


def _locate_after(
    files: list[tuple[Any, int]], after: int, max_bytes: int, latest: int,
) -> list[tuple[Any, int, int]]:
    """按 seq 定位 after+1 所在文件与偏移，返回（旧→新）读取段；总量超过 max_bytes 抛 gap。"""
    newer: list[tuple[Any, int, int]] = []  # 新→旧
    oldest_first = latest + 1
    for f, size in files:
        first = _first_seq(f) if size else None
        if first is None:
            continue
        oldest_first = first
        if first <= after + 1:
            segments = [(f, _seek_seq(f, size, after + 1), size), *reversed(newer)]
            if sum(end - start for _, start, end in segments) > max_bytes:
                raise EventHistoryGap(earliest_seq=_earliest_within(segments, max_bytes, latest), latest_seq=latest)
            return segments
        newer.append((f, 0, size))
        if sum(size for _, _, size in newer) > max_bytes:
            segments = newer[::-1]
            raise EventHistoryGap(earliest_seq=_earliest_within(segments, max_bytes, latest), latest_seq=latest)
    raise EventHistoryGap(earliest_seq=oldest_first, latest_seq=latest)


def _earliest_within(segments: list[tuple[Any, int, int]], max_bytes: int, latest: int) -> int:
    """（旧→新）读取段里最后 max_bytes 字节内第一行的 seq。"""
    remaining = max_bytes
    for f, start, end in reversed(segments):
        if end - start >= remaining:
            off = _line_start_at(f, end - remaining, end)
            if off < end:
                f.seek(off)
                seq = _line_seq(f.read(256))
                if seq is not None:
                    return seq
            return latest + 1
        remaining -= end - start
    return latest + 1


def _locate_from(files: list[tuple[Any, int]], seq: int) -> list[tuple[Any, int, int]]:
    """seq 所在文件与偏移起到最新的（旧→新）读取段；seq 早于全部历史时从最旧文件头开始。"""
    newer: list[tuple[Any, int, int]] = []  # 新→旧
    for f, size in files:
        first = _first_seq(f) if size else None
        if first is None:
            continue
        if first <= seq:
            return [(f, _seek_seq(f, size, seq), size), *reversed(newer)]
        newer.append((f, 0, size))
    return newer[::-1]
