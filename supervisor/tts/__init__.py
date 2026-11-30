"""Unified TTS: one backend contract, one service, one registry (``BACKEND_TYPES``).

Configuration lives in the ``audio`` block of data/config.yaml (``audio.tts.default``,
``audio.mimo``, ``audio.ryza_onnx``); a backend whose block is absent is not enabled.
"""
from .base import Speech, SpeechRequest, TtsBackend, TtsError, TtsLimits
from .service import BACKEND_TYPES, TtsService, check_config, configured_names

__all__ = [
    "BACKEND_TYPES", "Speech", "SpeechRequest", "TtsBackend", "TtsError", "TtsLimits", "TtsService",
    "check_config", "configured_names",
]
