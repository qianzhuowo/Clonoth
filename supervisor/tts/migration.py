"""One-time move of the old voice settings into the ``audio`` block of data/config.yaml.

Old sources: ``mimo_audio`` in data/config.yaml, and ``tts_backend`` / ``local_onnx_tts_*``
under ``supervisor.process_manager`` in config/runtime.local.yaml (plus the package path
env var). After the move no code reads those keys; a config that already has ``audio``
is left alone.
"""
from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Any, Mapping

from clonoth_fs import atomic_write_text

from .ryza_onnx import DEFAULT_PACKAGE_DIR

OLD_RUNTIME_KEYS = (
    "tts_backend", "local_onnx_tts_path", "local_onnx_tts_provider", "local_onnx_tts_validate_hashes",
    "local_onnx_tts_default_preset", "local_onnx_tts_seed", "local_onnx_tts_idle_unload_seconds",
)
_OLD_RUNTIME_LINE = re.compile(
    r"^[ \t]*(?:" + "|".join(OLD_RUNTIME_KEYS) + r")[ \t]*:.*(?:\r?\n|$)", re.M,
)
_RYZA_ALIASES = {"ryza", "ryza_onnx", "local", "local_onnx"}


def _old_ryza_block(pm: Mapping[str, Any], root: Path, environ: Mapping[str, str]) -> dict[str, Any] | None:
    """The old effective local ONNX settings, only when that package is actually installed."""
    package = str(pm.get("local_onnx_tts_path") or environ.get("CLONOTH_LOCAL_ONNX_TTS_PATH", "")).strip()
    package = package or DEFAULT_PACKAGE_DIR
    path = Path(package).expanduser()
    if not path.is_absolute():
        path = root / path
    if not (path / "runtime" / "engine.py").is_file():
        return None
    block: dict[str, Any] = {
        "package_dir": package,
        "device": str(pm.get("local_onnx_tts_provider") or "hybrid").strip().lower(),
        "default_voice": str(pm.get("local_onnx_tts_default_preset") or "normal_cn").strip().lower(),
        "seed": int(pm.get("local_onnx_tts_seed", 1234)),
        "idle_unload_sec": float(pm.get("local_onnx_tts_idle_unload_seconds", 30)),
    }
    if str(pm.get("local_onnx_tts_validate_hashes", False)).lower() in {"1", "true", "yes", "on"}:
        block["validate_hashes"] = True
    return block


def migrate_config(
    data: Mapping[str, Any],
    *,
    root: Path | None = None,
    runtime_cfg: Mapping[str, Any] | None = None,
    environ: Mapping[str, str] | None = None,
) -> tuple[dict[str, Any], bool]:
    """Return (data, changed). Without ``root`` only ``mimo_audio`` is moved (in-memory checks)."""
    data = dict(data)
    if "audio" in data:
        return data, False
    backends: dict[str, Any] = {}
    mimo = data.pop("mimo_audio", None)
    if isinstance(mimo, Mapping):
        backends["mimo"] = dict(mimo)
    old_default = "ryza_onnx"
    if root is not None:
        sup = (runtime_cfg or {}).get("supervisor") if isinstance(runtime_cfg, Mapping) else None
        pm = sup.get("process_manager") if isinstance(sup, Mapping) else None
        pm = pm if isinstance(pm, Mapping) else {}
        ryza = _old_ryza_block(pm, Path(root), os.environ if environ is None else environ)
        if ryza is not None:
            backends["ryza_onnx"] = ryza
        old_default = str(pm.get("tts_backend") or old_default).strip().lower()
    if old_default in _RYZA_ALIASES:
        old_default = "ryza_onnx"
    audio: dict[str, Any] = {}
    if backends:
        audio["tts"] = {"default": old_default if old_default in backends else next(iter(backends))}
    audio.update(backends)
    data["audio"] = audio
    return data, True


def strip_old_runtime_keys(root: Path) -> bool:
    """Delete the old TTS lines from config/runtime.local.yaml (comments kept).

    The tracked config/runtime.yaml no longer carries them.
    """
    path = Path(root) / "config" / "runtime.local.yaml"
    try:
        text = path.read_text(encoding="utf-8")
    except OSError:
        return False
    new = _OLD_RUNTIME_LINE.sub("", text)
    if new == text:
        return False
    atomic_write_text(path, new)
    return True
