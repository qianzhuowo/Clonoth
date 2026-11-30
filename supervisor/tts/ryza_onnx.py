"""Local Ryza v2ProPlus ONNX TTS backend (``audio.ryza_onnx``).

Configured only on machines that have the deployment package; the 2G production
host leaves the block out. The engine is imported lazily on the first request,
requests are serialized, and the engine is dropped again after
``idle_unload_sec`` without traffic (ONNX sessions hold several GiB). The idle
release is an event-loop timer, not a thread.
"""
from __future__ import annotations

import asyncio
import gc
import importlib
import os
import sys
import time
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable, Mapping

from .base import Speech, SpeechRequest, TtsError, TtsLimits

VOICES = ("normal_cn", "normal_ja", "whisper_cn", "whisper_ja")
DEVICES = ("cpu", "cuda", "hybrid")
DEFAULT_PACKAGE_DIR = "../BotTTS/ryza_v2proplus_onnx_deploy"
_MAX_CHARS = 510
_G2PW_MODULES = ("frontend.chinese2", "hf_space_v2proplus_onnx.frontend.chinese2")


@dataclass(frozen=True)
class RyzaSettings:
    package_dir: str = DEFAULT_PACKAGE_DIR
    device: str = "cpu"
    default_voice: str = "normal_cn"
    seed: int = 1234
    idle_unload_sec: float = 30.0       # <= 0 keeps the engine loaded
    validate_hashes: bool = False

    @classmethod
    def from_mapping(cls, raw: Mapping[str, Any] | None) -> "RyzaSettings":
        """Parse ``audio.ryza_onnx``; ValueError names the offending key."""
        raw = raw if isinstance(raw, Mapping) else {}
        d = cls()
        device = str(raw.get("device") or d.device).strip().lower()
        if device not in DEVICES:
            raise ValueError(f"audio.ryza_onnx.device must be one of {', '.join(DEVICES)}, got {device!r}")
        voice = str(raw.get("default_voice") or d.default_voice).strip().lower()
        if voice not in VOICES:
            raise ValueError(f"audio.ryza_onnx.default_voice must be one of {', '.join(VOICES)}, got {voice!r}")
        try:
            seed = int(raw.get("seed", d.seed))
            idle = float(raw.get("idle_unload_sec", d.idle_unload_sec))
        except (TypeError, ValueError) as exc:
            raise ValueError(f"audio.ryza_onnx.seed / idle_unload_sec must be numbers: {exc}") from exc
        return cls(package_dir=str(raw.get("package_dir") or d.package_dir).strip(), device=device,
                   default_voice=voice, seed=seed, idle_unload_sec=idle,
                   validate_hashes=raw.get("validate_hashes") is True)

    def resolved_package_dir(self, workspace_root: Path) -> Path:
        path = Path(self.package_dir).expanduser()
        return (path if path.is_absolute() else Path(workspace_root) / path).resolve()

    def providers(self) -> tuple[tuple[str, ...], tuple[str, ...]]:
        if self.device == "cpu":
            return ("CPUExecutionProvider",), ("CPUExecutionProvider",)
        if self.device == "cuda":
            return ("CUDAExecutionProvider",), ("CUDAExecutionProvider",)
        return ("CUDAExecutionProvider",), ("CPUExecutionProvider",)


def resolve_voice(text: str, requested: str, default: str) -> tuple[str, str]:
    """(voice, language). Without an explicit voice, kana in the text selects Japanese."""
    voice = (requested or default or "normal_cn").strip().lower()
    language = "ja" if voice.endswith("_ja") else "zh"
    if not requested and any("\u3040" <= ch <= "\u30ff" for ch in text):
        voice = "whisper_ja" if voice.startswith("whisper_") else "normal_ja"
        language = "ja"
    return voice, language


def load_engine(package_dir: Path, settings: RyzaSettings, output_dir: Path) -> Any:
    """Import the deployment package's ``runtime.OnnxSynthesisEngine`` (runs in a worker thread)."""
    if not (package_dir / "runtime" / "engine.py").is_file():
        raise FileNotFoundError(f"Ryza ONNX package is incomplete or missing: {package_dir}")
    if str(package_dir) not in sys.path:
        sys.path.insert(0, str(package_dir))
    runtime_module = importlib.import_module("runtime")
    for mod_name in _G2PW_MODULES:
        ch2 = sys.modules.get(mod_name)
        if ch2 is not None and getattr(ch2, "is_g2pw", False) and getattr(ch2, "g2pw", None) is None:
            ch_dir = os.path.dirname(ch2.__file__)
            ch2.g2pw = getattr(ch2, "G2PWPinyin")(
                model_dir=os.path.join(ch_dir, "G2PWModel"),
                model_source=os.path.join(ch_dir, "bert_tokenizer"),
                v_to_u=False,
                neutral_tone_with_five=True,
            )
    model_providers, decoder_providers = settings.providers()
    output_dir.mkdir(parents=True, exist_ok=True)
    return getattr(runtime_module, "OnnxSynthesisEngine")(
        package_dir=package_dir,
        providers=model_providers,
        decoder_providers=decoder_providers,
        validate_hashes=settings.validate_hashes,
        output_dir=output_dir,
    )


def _release_g2pw() -> None:
    for mod_name in _G2PW_MODULES:
        ch2 = sys.modules.get(mod_name)
        if ch2 is not None and getattr(ch2, "g2pw", None) is not None:
            ch2.g2pw = None


EngineFactory = Callable[[Path, RyzaSettings, Path], Any]


class RyzaOnnxTts:
    name = "ryza_onnx"

    def __init__(self, settings: RyzaSettings, *, package_dir: Path, output_dir: Path,
                 engine_factory: EngineFactory = load_engine):
        self.settings = settings
        self.package_dir = package_dir
        self.output_dir = output_dir
        self.limits = TtsLimits(max_chars=_MAX_CHARS, formats=("wav",), voices=VOICES,
                                default_voice=settings.default_voice, default_format="wav")
        self._engine_factory = engine_factory
        self._engine: Any | None = None
        self._lock = asyncio.Lock()
        self._last_used = 0.0
        self._idle_handle: asyncio.TimerHandle | None = None

    @staticmethod
    def check_config(raw: Mapping[str, Any]) -> None:
        RyzaSettings.from_mapping(raw)

    @classmethod
    def from_config(cls, raw: Mapping[str, Any], workspace_root: Path) -> "RyzaOnnxTts":
        settings = RyzaSettings.from_mapping(raw)
        root = Path(workspace_root)
        return cls(settings, package_dir=settings.resolved_package_dir(root),
                   output_dir=root / "data" / "tts" / "ryza_onnx")

    @property
    def loaded(self) -> bool:
        return self._engine is not None

    def _run(self, text: str, voice: str, language: str) -> Any:
        if self._engine is None:
            self._engine = self._engine_factory(self.package_dir, self.settings, self.output_dir)
        return self._engine.synthesize(
            text=text, language=language, preset=voice, seed=self.settings.seed,
            top_k=15, top_p=1.0, temperature=1.0, repetition_penalty=1.35, noise_scale=0.5,
            fragment_strategy="sentence", rng_strategy="per_fragment", whisper_sampling="default",
        )

    def _arm_idle(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        seconds = float(self.settings.idle_unload_sec)
        if seconds > 0 and self._engine is not None:
            self._idle_handle = asyncio.get_running_loop().call_later(seconds, self._release_if_idle)

    def _release_if_idle(self) -> None:
        self._idle_handle = None
        if self._engine is None:
            return
        if self._lock.locked() or time.monotonic() - self._last_used < float(self.settings.idle_unload_sec):
            self._arm_idle()
            return
        self._engine = None
        _release_g2pw()
        gc.collect()  # reclaim the ORT sessions (and CUDA arenas) now, not at some later GC

    async def synthesize(self, req: SpeechRequest) -> Speech:
        voice, language = resolve_voice(req.text, req.voice, self.settings.default_voice)
        async with self._lock:
            try:
                result = await asyncio.to_thread(self._run, req.text, voice, language)
            except FileNotFoundError as exc:
                raise TtsError(503, str(exc)) from exc
            except Exception as exc:
                raise TtsError(502, f"Ryza ONNX speech synthesis failed: {exc}") from exc
            finally:
                self._last_used = time.monotonic()
                self._arm_idle()
        path = Path(result.path)
        try:
            audio = path.read_bytes()
        finally:
            path.unlink(missing_ok=True)
        metadata = dict(getattr(result, "metadata", None) or {})
        metadata.update({"voice": voice, "language": language})
        return Speech(audio=audio, mime_type="audio/wav", ext=".wav", metadata=metadata)

    async def aclose(self) -> None:
        if self._idle_handle is not None:
            self._idle_handle.cancel()
            self._idle_handle = None
        self._engine = None
        _release_g2pw()
