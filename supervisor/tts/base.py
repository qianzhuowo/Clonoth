"""TTS backend contract shared by every backend module and TtsService."""
from __future__ import annotations

from dataclasses import dataclass, field
from typing import Any, Protocol


@dataclass(frozen=True)
class TtsLimits:
    max_chars: int
    formats: tuple[str, ...]
    voices: tuple[str, ...] = ()        # empty = any voice name (mimo)
    instruction_max: int = 0            # 0 = no performance instruction
    default_voice: str = ""
    default_format: str = ""


@dataclass(frozen=True)
class SpeechRequest:
    text: str
    voice: str = ""
    instruction: str = ""
    format: str = ""


@dataclass(frozen=True)
class Speech:
    audio: bytes
    mime_type: str
    ext: str
    metadata: dict[str, Any] = field(default_factory=dict)


class TtsError(Exception):
    """A synthesis failure with the HTTP status the route should answer with."""

    def __init__(self, status: int, message: str):
        super().__init__(message)
        self.status = status
        self.message = message


class TtsBackend(Protocol):
    name: str
    limits: TtsLimits

    async def synthesize(self, req: SpeechRequest) -> Speech: ...

    async def aclose(self) -> None: ...
