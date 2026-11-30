"""/v1/config*：公开配置、重载、语音配置（audio 块）。"""
from __future__ import annotations

from fastapi import APIRouter, Depends, HTTPException, Request

from .._helpers import _now
from ..config_store import ConfigStore
from ..state import SupervisorState
from ..types import (
    AppConfigPublic,
    AudioConfigPublic,
    AudioConfigUpdateIn,
    ConfigReloadOut,
)
from ._deps import get_config_store, get_state

router = APIRouter()


@router.get("/v1/config", response_model=AppConfigPublic)
async def get_config(cs: ConfigStore = Depends(get_config_store)) -> AppConfigPublic:
    return cs.get_public()


@router.get("/v1/config/audio", response_model=AudioConfigPublic)
async def get_audio_config(
    cs: ConfigStore = Depends(get_config_store),
) -> AudioConfigPublic:
    return cs.get_audio_public()


@router.post("/v1/config/audio", response_model=AudioConfigPublic)
async def update_audio_config(
    request: Request,
    body: AudioConfigUpdateIn,
    cs: ConfigStore = Depends(get_config_store),
) -> AudioConfigPublic:
    """合并写入 audio 块并重建 TTS 后端；校验失败 400 且不写文件。"""
    try:
        audio = cs.update_audio(body)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    await request.app.state.tts.reconfigure(audio)
    return cs.get_audio_public()


@router.post("/v1/config/reload", response_model=ConfigReloadOut)
async def reload_config(
    request: Request,
    st: SupervisorState = Depends(get_state),
    cs: ConfigStore = Depends(get_config_store),
) -> ConfigReloadOut:
    cs.reload()
    try:
        await request.app.state.tts.reconfigure(cs.get_audio_raw())
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    st.eventlog.append(session_id="__system__", component="supervisor", type_="config_reloaded",
                       payload={"ts": _now().isoformat()})
    return ConfigReloadOut(ok=True, config=cs.get_public())
