"""私聊尾随防抖：同一私聊在窗口内的连续消息合并成一次提交（移植 B 的 PrivateMessageMerge）。

收到消息先 ``begin`` 占位（附件处理之前），组装完成后 ``finish``；批次里所有占位都就绪且
静默满窗口才整组提交。``tails`` 保证同一私聊的批次按收到顺序提交，不同私聊互不影响。
所有状态变化都在同一个 asyncio 事件循环里发生，没有线程。

与 B 的差别：窗口为 0 时 ``begin`` 返回 None（调用方直接提交）；``drop`` 供清除上下文丢弃未提交
批次；批次达到 ``MAX_ITEMS`` 条或 ``MAX_CHARS`` 字立即封口，防止无界增长。
"""
from __future__ import annotations

import asyncio
from dataclasses import dataclass, field
from typing import Awaitable, Callable, Generic, TypeVar

T = TypeVar("T")

MAX_ITEMS = 20
MAX_CHARS = 20_000


@dataclass
class Slot(Generic[T]):
    batch: "Batch[T]"
    deadline: float
    item: T | None = None
    ready: bool = False


@dataclass
class Batch(Generic[T]):
    key: str
    deadline: float
    slots: list[Slot[T]] = field(default_factory=list)
    changed: asyncio.Event = field(default_factory=asyncio.Event)
    chars: int = 0
    dropped: bool = False


class InboundMerge(Generic[T]):
    def __init__(
        self,
        submit: Callable[[list[T]], Awaitable[None]],
        size: Callable[[T], int] = lambda item: 0,
    ) -> None:
        self.submit = submit
        self.size = size
        self.batches: dict[str, Batch[T]] = {}
        self.tasks: set[asyncio.Task] = set()
        self.tails: dict[str, asyncio.Task] = {}

    def begin(self, key: str, wait_seconds: float) -> Slot[T] | None:
        if wait_seconds <= 0:
            return None
        now = asyncio.get_running_loop().time()
        deadline = now + wait_seconds
        batch = self.batches.get(key)
        # 窗口已过（或已封口）的批次不再接收新消息，即使里面还有附件没准备好。
        if batch is not None and (batch.deadline <= now or len(batch.slots) >= MAX_ITEMS):
            self.batches.pop(key, None)
            batch = None
        if batch is None:
            batch = Batch(key=key, deadline=deadline)
            self.batches[key] = batch
            previous = self.tails.get(key)
            task = asyncio.create_task(self._run(batch, previous))
            self.tails[key] = task
            self.tasks.add(task)

            def done(finished: asyncio.Task) -> None:
                self.tasks.discard(finished)
                if self.tails.get(key) is finished:
                    self.tails.pop(key, None)

            task.add_done_callback(done)
        batch.deadline = deadline
        slot = Slot(batch=batch, deadline=deadline)
        batch.slots.append(slot)
        batch.changed.set()
        return slot

    def finish(self, slot: Slot[T] | None, item: T | None) -> None:
        if slot is None or slot.ready:
            return
        batch = slot.batch
        slot.item = item
        slot.ready = True
        if item is None:
            # 命令、重复通知等不是聊天消息，不进批次。
            batch.slots.remove(slot)
            batch.deadline = max((entry.deadline for entry in batch.slots), default=0.0)
        else:
            batch.chars += self.size(item)
            if batch.chars >= MAX_CHARS or len(batch.slots) >= MAX_ITEMS:
                self._seal(batch)
        batch.changed.set()

    def drop(self, key: str) -> bool:
        """丢弃该会话尚未提交的批次（清除上下文用）；返回是否丢弃了消息。"""
        batch = self.batches.pop(key, None)
        if batch is None:
            return False
        batch.dropped = True
        batch.changed.set()
        return any(slot.item is not None or not slot.ready for slot in batch.slots)

    def _seal(self, batch: Batch[T]) -> None:
        if self.batches.get(batch.key) is batch:
            self.batches.pop(batch.key, None)
        batch.deadline = 0.0

    async def _run(self, batch: Batch[T], previous: asyncio.Task | None) -> None:
        try:
            while not batch.dropped:
                batch.changed.clear()
                if all(slot.ready for slot in batch.slots):
                    remaining = batch.deadline - asyncio.get_running_loop().time()
                    if remaining <= 0:
                        break
                    try:
                        await asyncio.wait_for(batch.changed.wait(), timeout=remaining)
                    except asyncio.TimeoutError:
                        pass
                else:
                    await batch.changed.wait()
            # 就绪检查与摘下批次之间没有 await，新消息不会改动正在提交的批次。
            if self.batches.get(batch.key) is batch:
                self.batches.pop(batch.key, None)
            items = [slot.item for slot in batch.slots if slot.item is not None]
            if items and not batch.dropped:
                if previous is not None:
                    await asyncio.shield(previous)
                if not batch.dropped:
                    await self.submit(items)
        finally:
            if self.batches.get(batch.key) is batch:
                self.batches.pop(batch.key, None)

    async def close(self) -> None:
        tasks = list(self.tasks)
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        self.tasks.clear()
        self.tails.clear()
        self.batches.clear()
