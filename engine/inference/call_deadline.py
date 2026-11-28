"""Time limits of one provider call attempt.

Streaming calls end when the model produces no output for ``first_output_sec``
after the request, or stops producing for ``stall_sec`` after it started
(keep-alive bytes and heartbeats are not output: only text / thinking / tool-call
deltas reported by the provider touch the deadline). Non-streaming calls end
after ``whole_sec``. 0 switches a limit off.

The expired attempt becomes ``ok=False`` with ``provider_meta.failure_kind =
"deadline"``; providers.failure classifies it as DEADLINE (retry on the same
channel, then the fallback chain).
"""
from __future__ import annotations

import time
from dataclasses import dataclass, field
from typing import Callable

from providers.base import ProviderResponse
from providers.failure import DEADLINE

FIRST_OUTPUT = "first_output"
STALL = "stall"
TOTAL = "total"


@dataclass
class CallDeadline:
    first_output_sec: float
    stall_sec: float
    whole_sec: float
    clock: Callable[[], float] = time.monotonic
    started: float = field(default=0.0)
    first_output: float | None = None
    last_output: float | None = None

    def __post_init__(self) -> None:
        self.started = self.clock()

    def touch(self) -> None:
        """Model output arrived (any text / thinking / tool-call delta)."""
        self.last_output = self.clock()
        if self.first_output is None:
            self.first_output = self.last_output

    def expired(self) -> str | None:
        now = self.clock()
        if self.whole_sec > 0 and now - self.started >= self.whole_sec:
            return TOTAL
        if self.last_output is None:
            if self.first_output_sec > 0 and now - self.started >= self.first_output_sec:
                return FIRST_OUTPUT
        elif self.stall_sec > 0 and now - self.last_output >= self.stall_sec:
            return STALL
        return None

    def first_output_ms(self) -> float | None:
        if self.first_output is None:
            return None
        return round((self.first_output - self.started) * 1000, 1)

    def limit(self, kind: str) -> float:
        return {FIRST_OUTPUT: self.first_output_sec, STALL: self.stall_sec, TOTAL: self.whole_sec}[kind]

    def failure_response(self, kind: str) -> ProviderResponse:
        sec = self.limit(kind)
        what = {FIRST_OUTPUT: "no model output", STALL: "model output stalled", TOTAL: "no response"}[kind]
        return ProviderResponse(
            ok=False,
            status_code=0,
            error=f"{what} for {sec:g}s ({kind} deadline)",
            inline_data=[],
            provider_meta={"failure_kind": DEADLINE, "deadline_kind": kind, "deadline_sec": sec},
        )
