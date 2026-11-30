"""Mimo speech service: settings shared by ASR and TTS, and the Mimo TTS backend.

``audio.mimo`` in data/config.yaml holds one block for both directions; values may
be ``${ENV}`` references. ASR stays in supervisor/routes/audio.py and reads the
same ``MimoSettings``.
"""
from __future__ import annotations

import base64
import binascii
import mimetypes
import os
from dataclasses import dataclass, fields
from pathlib import Path
from typing import Any, Mapping

import httpx

import clonoth_channels as chn

from .base import Speech, SpeechRequest, TtsError, TtsLimits

# Formats Mimo returns; the configured tts_format is always allowed as well.
_FORMATS = ("wav", "mp3", "pcm16")
_MAX_CHARS = 8000
_INSTRUCTION_MAX = 500


@dataclass(frozen=True)
class MimoSettings:
    base_url: str = "https://api.xiaomimimo.com"
    api_key: str = ""
    timeout: str = "60"
    asr_path: str = "/v1/chat/completions"
    asr_model: str = "mimo-v2.5-asr"
    asr_language: str = "auto"
    tts_path: str = "/v1/chat/completions"
    tts_model: str = "mimo-v2.5-tts"
    tts_voice: str = "mimo_default"
    tts_format: str = "wav"
    ffmpeg_path: str = ""

    @classmethod
    def field_names(cls) -> tuple[str, ...]:
        return tuple(f.name for f in fields(cls))

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "MimoSettings":
        """Resolve ``${ENV}`` references; empty values take the defaults."""
        raw = raw if isinstance(raw, Mapping) else {}
        defaults = cls()
        values: dict[str, str] = {}
        for name in cls.field_names():
            values[name] = chn.resolve_ref(raw.get(name)) or getattr(defaults, name)
        values["base_url"] = values["base_url"].rstrip("/")
        if not values["ffmpeg_path"]:
            values["ffmpeg_path"] = os.getenv("FFMPEG_PATH", "").strip()
        return cls(**values)

    @property
    def timeout_seconds(self) -> float:
        try:
            return float(self.timeout)
        except (TypeError, ValueError):
            return 60.0

    def url(self, path: str) -> str:
        path = (path or "").strip()
        if path.startswith(("http://", "https://")):
            return path
        return f"{self.base_url}/{path.lstrip('/')}"

    def headers(self) -> dict[str, str]:
        headers = {"Content-Type": "application/json"}
        if self.api_key:
            headers["api-key"] = self.api_key
        return headers


def _mime_for(fmt: str) -> str:
    if fmt == "mp3":
        return "audio/mpeg"
    if fmt == "wav":
        return "audio/wav"
    if fmt == "pcm16":
        return "application/octet-stream"
    return mimetypes.guess_type(f"x.{fmt}")[0] or "audio/wav"


def _ext_for(fmt: str) -> str:
    return ".pcm" if fmt == "pcm16" else f".{fmt}"


def _audio_base64(payload: Any) -> str:
    if not isinstance(payload, dict) or not payload.get("choices"):
        return ""
    message = payload["choices"][0].get("message") or {}
    audio = message.get("audio") if isinstance(message.get("audio"), dict) else {}
    return str(audio.get("data") or "").strip().split(",", 1)[-1]


class MimoTts:
    name = "mimo"

    def __init__(self, settings: MimoSettings, *, transport: httpx.AsyncBaseTransport | None = None):
        self.settings = settings
        fmt = settings.tts_format.lower()
        formats = _FORMATS if fmt in _FORMATS else (*_FORMATS, fmt)
        self.limits = TtsLimits(max_chars=_MAX_CHARS, formats=formats, instruction_max=_INSTRUCTION_MAX,
                                default_voice=settings.tts_voice, default_format=fmt)
        self._client = httpx.AsyncClient(timeout=settings.timeout_seconds, follow_redirects=True,
                                         transport=transport)

    @staticmethod
    def check_config(raw: Mapping[str, Any]) -> None:
        MimoSettings.from_mapping(raw)

    @classmethod
    def from_config(cls, raw: Mapping[str, Any], workspace_root: Path) -> "MimoTts":
        return cls(MimoSettings.from_mapping(raw))

    async def synthesize(self, req: SpeechRequest) -> Speech:
        cfg = self.settings
        if not cfg.api_key:
            raise TtsError(503, "audio.mimo.api_key is not configured")
        messages: list[dict[str, Any]] = []
        if req.instruction:
            messages.append({"role": "user", "content": req.instruction})
        messages.append({"role": "assistant", "content": req.text})
        payload = {"model": cfg.tts_model, "messages": messages,
                   "audio": {"format": req.format, "voice": req.voice}}
        try:
            resp = await self._client.post(cfg.url(cfg.tts_path), json=payload,
                                           headers={**cfg.headers(), "Accept": "application/json"})
        except httpx.HTTPError as exc:
            raise TtsError(502, f"Mimo speech synthesis request failed: {exc}") from exc
        if resp.status_code >= 400:
            raise TtsError(502, f"Mimo speech synthesis failed: {resp.status_code} {resp.text[:500]}")
        content_type = resp.headers.get("content-type", "").split(";", 1)[0].strip().lower()
        if content_type.startswith("audio/") or content_type in {"application/octet-stream", "binary/octet-stream"}:
            audio = resp.content
            mime = content_type if content_type.startswith("audio/") else _mime_for(req.format)
        else:
            try:
                data = resp.json()
            except ValueError as exc:
                raise TtsError(502, "Mimo TTS returned non-JSON response") from exc
            try:
                audio = base64.b64decode(_audio_base64(data), validate=True)
            except (ValueError, binascii.Error) as exc:
                raise TtsError(502, f"Mimo speech synthesis returned invalid base64: {exc}") from exc
            mime = _mime_for(req.format)
        if not audio:
            raise TtsError(502, "Mimo speech synthesis returned no audio data")
        return Speech(audio=audio, mime_type=mime, ext=_ext_for(req.format),
                      metadata={"voice": req.voice, "model": cfg.tts_model})

    async def aclose(self) -> None:
        await self._client.aclose()
