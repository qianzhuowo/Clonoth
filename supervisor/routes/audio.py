"""/v1/audio/*: Mimo speech recognition (with ffmpeg input conversion) and the TTS endpoints.

Synthesis goes through ``app.state.tts`` (supervisor/tts); this module only parses the
request. ASR uses the same ``audio.mimo`` settings.
"""
from __future__ import annotations

import asyncio
import base64
import shutil
import tempfile
from pathlib import Path
from typing import Any

import httpx
from fastapi import APIRouter, Body, Depends, File, HTTPException, Query, UploadFile

from ..config_store import ConfigStore
from ..tts import SpeechRequest, TtsError, TtsService
from ..tts.mimo import MimoSettings
from ._deps import get_config_store, get_tts

router = APIRouter()


def _mimo_settings(cs: ConfigStore) -> MimoSettings:
    cfg = cs.get_mimo_settings()
    if cfg is None:
        raise HTTPException(status_code=503, detail="audio.mimo is not configured in data/config.yaml")
    return cfg


def _extract_transcript(payload: dict[str, Any]) -> str:
    # Chat completions ASR and the standard transcription response.
    if payload.get("choices"):
        return (payload["choices"][0]["message"].get("content") or "").strip()
    return (payload.get("text") or "").strip()


def _mimo_audio_format(filename: str, mime_type: str) -> tuple[str, str] | None:
    name = (filename or "").lower()
    mime = (mime_type or "").lower()
    if name.endswith(".wav") or "wav" in mime or "wave" in mime:
        return "wav", "audio/wav"
    if name.endswith(".mp3") or "mpeg" in mime or "mp3" in mime:
        return "mp3", "audio/mpeg"
    return None


def _audio_input_suffix(filename: str, mime_type: str) -> str:
    name = (filename or "").lower()
    for suffix in (".wav", ".mp3", ".webm", ".ogg", ".opus", ".m4a", ".aac", ".amr", ".silk"):
        if name.endswith(suffix):
            return suffix
    mime = (mime_type or "").lower()
    if "webm" in mime:
        return ".webm"
    if "ogg" in mime or "opus" in mime:
        return ".ogg"
    if "wav" in mime or "wave" in mime:
        return ".wav"
    if "mpeg" in mime or "mp3" in mime:
        return ".mp3"
    return ".audio"


def _resolve_ffmpeg_executable(cfg: MimoSettings) -> str:
    configured = cfg.ffmpeg_path.strip().strip('"')
    found = shutil.which(configured or "ffmpeg")
    if found:
        return found
    raise HTTPException(
        status_code=415,
        detail="Audio conversion requires ffmpeg. Configure audio.mimo.ffmpeg_path or add ffmpeg to PATH.",
    )


async def _convert_audio_to_wav(cfg: MimoSettings, content: bytes, filename: str, mime_type: str) -> bytes:
    ffmpeg_exe = _resolve_ffmpeg_executable(cfg)
    with tempfile.TemporaryDirectory(prefix="mimo-asr-") as tmp_dir:
        input_path = Path(tmp_dir) / f"input{_audio_input_suffix(filename, mime_type)}"
        output_path = Path(tmp_dir) / "output.wav"
        input_path.write_bytes(content)
        proc = await asyncio.create_subprocess_exec(
            ffmpeg_exe, "-nostdin", "-hide_banner", "-loglevel", "error", "-y",
            "-i", str(input_path), "-ac", "1", "-ar", "16000", str(output_path),
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        _, stderr = await proc.communicate()
        if proc.returncode != 0 or not output_path.exists():
            detail = stderr.decode("utf-8", errors="replace")[:1000]
            raise HTTPException(status_code=415, detail=f"failed to convert audio to wav: {detail}")
        return output_path.read_bytes()


async def _prepare_mimo_input_audio(
    cfg: MimoSettings, content: bytes, filename: str, mime_type: str,
) -> tuple[bytes, str, str]:
    fmt = _mimo_audio_format(filename, mime_type)
    if fmt:
        audio_format, data_mime = fmt
        return content, audio_format, data_mime
    return await _convert_audio_to_wav(cfg, content, filename, mime_type), "wav", "audio/wav"


@router.post("/v1/audio/transcribe")
async def transcribe_audio(
    file: UploadFile = File(...),
    language: str = Query(""),
    model: str = Query(""),
    cs: ConfigStore = Depends(get_config_store),
) -> dict[str, Any]:
    """调用 Mimo 语音识别，把音频文件转为文本。"""
    cfg = _mimo_settings(cs)
    if not cfg.api_key:
        raise HTTPException(status_code=503, detail="audio.mimo.api_key is not configured")
    content = await file.read()
    if not content:
        raise HTTPException(status_code=400, detail="empty audio file")
    if len(content) > 50 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Audio file too large (max 50MB)")
    prepared_audio, _audio_format, data_mime = await _prepare_mimo_input_audio(
        cfg, content, file.filename or "audio.webm", file.content_type or "application/octet-stream",
    )
    audio_base64 = base64.b64encode(prepared_audio).decode("ascii")
    if len(audio_base64.encode("utf-8")) > 10 * 1024 * 1024:
        raise HTTPException(status_code=413, detail="Base64 encoded audio is too large (max 10MB)")
    payload: dict[str, Any] = {
        "model": model or cfg.asr_model,
        "messages": [{
            "role": "user",
            "content": [{"type": "input_audio", "input_audio": {"data": f"data:{data_mime};base64,{audio_base64}"}}],
        }],
        "asr_options": {"language": language or cfg.asr_language or "auto"},
    }
    try:
        async with httpx.AsyncClient(timeout=cfg.timeout_seconds, follow_redirects=True) as client:
            resp = await client.post(cfg.url(cfg.asr_path), headers=cfg.headers(), json=payload)
    except httpx.HTTPError as exc:
        raise HTTPException(status_code=502, detail=f"Mimo speech recognition request failed: {exc}")
    if resp.status_code >= 400:
        raise HTTPException(status_code=502, detail=f"Mimo speech recognition failed: {resp.status_code} {resp.text[:500]}")
    try:
        payload = resp.json()
    except ValueError as exc:
        raise HTTPException(status_code=502, detail="Mimo ASR returned non-JSON response") from exc
    return {"text": _extract_transcript(payload), "raw": payload}


@router.get("/v1/audio/tts/backends")
async def list_tts_backends(tts: TtsService = Depends(get_tts)) -> dict[str, Any]:
    """已配置的 TTS 后端、默认后端与各自限制（字数、格式、音色、演绎指导长度）。"""
    return tts.describe()


@router.post("/v1/audio/synthesize")
async def synthesize_audio(
    body: dict[str, Any] = Body(...),
    tts: TtsService = Depends(get_tts),
) -> dict[str, Any]:
    """把文本合成为音频附件：{text, backend?, voice?, instruction?, format?, conversation_key?}。"""
    req = SpeechRequest(
        text=str(body.get("text") or ""),
        voice=str(body.get("voice") or ""),
        instruction=str(body.get("instruction") or ""),
        format=str(body.get("format") or ""),
    )
    try:
        return await tts.synthesize(req, backend=str(body.get("backend") or ""),
                                    conversation_key=str(body.get("conversation_key") or "web_audio"))
    except TtsError as exc:
        raise HTTPException(status_code=exc.status, detail=exc.message) from exc
