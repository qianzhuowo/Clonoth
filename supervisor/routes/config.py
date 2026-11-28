"""/v1/config*：公开配置、重载、Mimo 语音配置。"""
from __future__ import annotations

from fastapi import APIRouter, Depends

from .._helpers import _now
from ..config_store import ConfigStore
from ..state import SupervisorState
from ..types import (
    AppConfigPublic,
    ConfigReloadOut,
    MimoAudioConfigPublic,
    MimoAudioConfigSecret,
    MimoAudioConfigUpdateIn,
)
from ._deps import get_config_store, get_state

router = APIRouter()


@router.get("/v1/config", response_model=AppConfigPublic)
async def get_config(cs: ConfigStore = Depends(get_config_store)) -> AppConfigPublic:
    return cs.get_public()


@router.get("/v1/config/mimo-audio", response_model=MimoAudioConfigPublic)
async def get_mimo_audio_config(
    cs: ConfigStore = Depends(get_config_store),
) -> MimoAudioConfigPublic:
    return cs.get_mimo_audio_public()


@router.get("/v1/config/mimo-audio/secret", response_model=MimoAudioConfigSecret)
async def get_mimo_audio_config_secret(
    cs: ConfigStore = Depends(get_config_store),
) -> MimoAudioConfigSecret:
    return cs.get_mimo_audio_secret()


@router.post("/v1/config/mimo-audio", response_model=MimoAudioConfigPublic)
async def update_mimo_audio_config(
    body: MimoAudioConfigUpdateIn,
    st: SupervisorState = Depends(get_state),
    cs: ConfigStore = Depends(get_config_store),
) -> MimoAudioConfigPublic:
    out = cs.update_mimo_audio(body)
    st.eventlog.append(session_id="__system__", component="supervisor", type_="config_updated",
                       payload={"mimo_audio": out.model_dump(mode="json"), "ts": _now().isoformat()})
    return out


@router.post("/v1/config/reload", response_model=ConfigReloadOut)
async def reload_config(
    st: SupervisorState = Depends(get_state),
    cs: ConfigStore = Depends(get_config_store),
) -> ConfigReloadOut:
    cs.reload()
    st.eventlog.append(session_id="__system__", component="supervisor", type_="config_reloaded",
                       payload={"ts": _now().isoformat()})
    return ConfigReloadOut(ok=True, config=cs.get_public())
