"""TtsService: the one place that knows which TTS backends exist and enforces their limits."""
from __future__ import annotations

import logging
import mimetypes
import os
import time
from pathlib import Path
from typing import Any, Mapping

from .base import SpeechRequest, TtsBackend, TtsError
from .mimo import MimoTts
from .ryza_onnx import RyzaOnnxTts

logger = logging.getLogger(__name__)

# A new backend: one module with check_config / from_config, plus one line here.
BACKEND_TYPES: dict[str, Any] = {"mimo": MimoTts, "ryza_onnx": RyzaOnnxTts}


def configured_names(audio_cfg: Mapping[str, Any] | None) -> list[str]:
    cfg = audio_cfg if isinstance(audio_cfg, Mapping) else {}
    return [name for name in BACKEND_TYPES if isinstance(cfg.get(name), Mapping)]


def check_config(audio_cfg: Mapping[str, Any] | None) -> str:
    """Validate an ``audio`` block; returns the default backend name ("" when none is configured).

    Raises ValueError naming the key when ``audio.tts.default`` points at a backend that is
    not configured or a backend block is invalid.
    """
    cfg = audio_cfg if isinstance(audio_cfg, Mapping) else {}
    names = configured_names(cfg)
    for name in names:
        BACKEND_TYPES[name].check_config(cfg[name])
    tts = cfg.get("tts") if isinstance(cfg.get("tts"), Mapping) else {}
    default = str(tts.get("default") or "").strip().lower()
    if default and default not in names:
        known = ", ".join(BACKEND_TYPES)
        if default not in BACKEND_TYPES:
            raise ValueError(f"audio.tts.default={default!r} is not a TTS backend (known: {known})")
        raise ValueError(f"audio.tts.default={default!r} but audio.{default} is not configured")
    return default or (names[0] if names else "")


def _safe_key(conversation_key: str) -> str:
    return (conversation_key or "default").replace(":", "_").replace("/", "_").replace("\\", "_").replace("..", "_")


class TtsService:
    def __init__(self, workspace_root: Path, backends: dict[str, TtsBackend], default: str):
        self.workspace_root = Path(workspace_root)
        self.backends = backends
        self.default = default

    @classmethod
    def from_config(cls, audio_cfg: Mapping[str, Any] | None, workspace_root: Path) -> "TtsService":
        default = check_config(audio_cfg)
        cfg = audio_cfg or {}
        backends = {name: BACKEND_TYPES[name].from_config(cfg[name], Path(workspace_root))
                    for name in configured_names(cfg)}
        return cls(workspace_root, backends, default)

    async def reconfigure(self, audio_cfg: Mapping[str, Any] | None) -> None:
        """Swap in backends built from a new ``audio`` block (after a config write or reload)."""
        fresh = TtsService.from_config(audio_cfg, self.workspace_root)
        old = self.backends
        self.backends, self.default = fresh.backends, fresh.default
        for backend in old.values():
            await backend.aclose()

    def describe(self) -> dict[str, Any]:
        return {
            "default": self.default,
            "backends": [
                {
                    "name": name,
                    "max_chars": b.limits.max_chars,
                    "formats": list(b.limits.formats),
                    "voices": list(b.limits.voices),
                    "default_voice": b.limits.default_voice,
                    "default_format": b.limits.default_format,
                    "instruction_max": b.limits.instruction_max,
                }
                for name, b in self.backends.items()
            ],
        }

    def _validated(self, req: SpeechRequest, backend: str) -> tuple[TtsBackend, SpeechRequest]:
        if not self.backends:
            raise TtsError(503, "no TTS backend is configured (audio.mimo / audio.ryza_onnx in data/config.yaml)")
        name = (backend or self.default).strip().lower()
        impl = self.backends.get(name)
        if impl is None:
            raise TtsError(400, f"TTS backend {name!r} is not configured; available: {', '.join(self.backends)}")
        limits = impl.limits
        text = (req.text or "").strip()
        if not text:
            raise TtsError(400, "text is required")
        if len(text) > limits.max_chars:
            raise TtsError(400, f"text too long for {name} (max {limits.max_chars} chars)")
        voice = (req.voice or "").strip()
        if voice and limits.voices and voice.lower() not in limits.voices:
            raise TtsError(400, f"unknown {name} voice {voice!r}; available: {', '.join(limits.voices)}")
        fmt = (req.format or limits.default_format or limits.formats[0]).strip().lower().lstrip(".")
        if fmt not in limits.formats:
            raise TtsError(400, f"{name} does not support format {fmt!r}; supported: {', '.join(limits.formats)}")
        instruction = (req.instruction or "").strip()
        if instruction and limits.instruction_max <= 0:
            raise TtsError(400, f"{name} does not support instruction")
        if len(instruction) > limits.instruction_max > 0:
            raise TtsError(400, f"instruction too long for {name} (max {limits.instruction_max} chars)")
        if limits.voices:
            voice = voice.lower()
        elif not voice:
            voice = limits.default_voice
        return impl, SpeechRequest(text=text, voice=voice, instruction=instruction, format=fmt)

    async def synthesize(self, req: SpeechRequest, *, backend: str = "", conversation_key: str = "") -> dict[str, Any]:
        """Validate against the backend's limits, synthesize, save under data/attachments, describe it."""
        impl, checked = self._validated(req, backend)
        speech = await impl.synthesize(checked)
        att_dir = self.workspace_root / "data" / "attachments" / _safe_key(conversation_key)
        att_dir.mkdir(parents=True, exist_ok=True)
        filename = f"tts_{impl.name}_{int(time.time())}_{os.urandom(6).hex()}{speech.ext}"
        path = att_dir / filename
        path.write_bytes(speech.audio)  # unique-name attachment, not a state file
        attachment = {
            "path": path.relative_to(self.workspace_root).as_posix(),
            "name": filename,
            "size": len(speech.audio),
            "mime_type": speech.mime_type or mimetypes.guess_type(filename)[0] or "audio/wav",
            "type": "file",
        }
        return {"ok": True, "backend": impl.name, "metadata": speech.metadata,
                "attachment": attachment, "attachments": [attachment]}

    async def aclose(self) -> None:
        for backend in self.backends.values():
            await backend.aclose()
