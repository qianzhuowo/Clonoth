"""/v1/config/channels*、main-model、fallbacks/{role}、model-vision、node-models：渠道与模型路由配置（data/config.yaml）。"""
from __future__ import annotations

from pathlib import Path
from typing import Any

from fastapi import APIRouter, Depends, HTTPException

from engine.node import load_node

from .._helpers import _now
from ..config_store import ConfigStore
from ..state import SupervisorState
from ..types import (
    MainModelIn,
    ChannelModelsIn,
    ChannelRefUpdateIn,
    ChannelTestIn,
    ChannelUpdateIn,
    FallbacksUpdateIn,
    ModelVisionIn,
)
from ._deps import get_config_store, get_state

router = APIRouter()


def _channels_out(result: dict[str, Any]) -> dict[str, Any]:
    from providers import registry as provider_registry
    result["registered"] = provider_registry.list()
    return result


def _config_call(fn: Any, *args: Any, **kwargs: Any) -> Any:
    try:
        return fn(*args, **kwargs)
    except ValueError as e:
        raise HTTPException(status_code=400, detail=str(e))


def _log_channel_change(st: SupervisorState, what: str) -> None:
    st.eventlog.append(session_id="__system__", component="supervisor", type_="config_updated",
                       payload={"channels": what, "ts": _now().isoformat()})


@router.get("/v1/config/channels")
async def get_channels(cs: ConfigStore = Depends(get_config_store)) -> dict[str, Any]:
    return _channels_out(cs.get_channels_public())


@router.put("/v1/config/channels/{channel_id}")
async def upsert_channel(
    channel_id: str,
    body: ChannelUpdateIn,
    cs: ConfigStore = Depends(get_config_store),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    from providers import registry as provider_registry
    if body.type is not None and body.type.strip().lower() not in provider_registry.list():
        raise HTTPException(status_code=400, detail=f"未知类型 '{body.type}'，可选：{provider_registry.list()}")
    out = _config_call(cs.upsert_channel, channel_id, **body.model_dump())
    _log_channel_change(st, f"upsert {channel_id}")
    return _channels_out(out)


@router.delete("/v1/config/channels/{channel_id}")
async def delete_channel(
    channel_id: str,
    cs: ConfigStore = Depends(get_config_store),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    out = _config_call(cs.delete_channel, channel_id)
    _log_channel_change(st, f"delete {channel_id}")
    return _channels_out(out)


@router.put("/v1/config/main-model")
async def set_main_model(
    body: MainModelIn,
    cs: ConfigStore = Depends(get_config_store),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    """Change the main model (used by !model / /切换模型)."""
    cid = _config_call(cs.set_main_model, body.model)
    _log_channel_change(st, f"model {cid} -> {body.model}")
    return {"channel": cid, "model": body.model.strip()}


@router.post("/v1/config/channels/models")
async def pull_channel_models(
    body: ChannelModelsIn,
    cs: ConfigStore = Depends(get_config_store),
) -> dict[str, Any]:
    import clonoth_model_list
    import clonoth_channels
    kind = body.type.strip().lower()
    base_url = clonoth_channels.resolve_ref(body.base_url.strip(), cs.root)
    api_key = clonoth_channels.resolve_ref(body.api_key.strip(), cs.root)
    if body.channel:  # 未填的字段（如密钥）用该渠道已保存的值
        saved = _config_call(cs.get_channel_secret, body.channel)
        kind, base_url, api_key = kind or saved.type, base_url or saved.base_url, api_key or saved.api_key
    try:
        models = await clonoth_model_list.pull_models(kind, base_url, api_key)
    except clonoth_model_list.ModelListError as e:
        raise HTTPException(status_code=502, detail=e.message)
    return {"type": kind, "models": models}


@router.post("/v1/config/channels/{channel_id}/test")
async def check_channel(
    channel_id: str,
    body: ChannelTestIn | None = None,
    cs: ConfigStore = Depends(get_config_store),
) -> dict[str, Any]:
    """用已保存的渠道（可换模型）发一次极小的真实请求，返回是否可用（engine.channel_probe）。"""
    import dataclasses
    from clonoth_runtime import load_runtime_config
    from engine.channel_probe import probe_channel
    ch = _config_call(cs.get_channel_secret, channel_id)
    model = (body.model if body else "").strip()
    if model:
        ch = dataclasses.replace(ch, model=model)
    try:
        return await probe_channel(ch, runtime_cfg=load_runtime_config(cs.root))
    except ValueError as e:  # no model / no key / unregistered type
        raise HTTPException(status_code=400, detail=str(e))


@router.put("/v1/config/fallbacks/{role}")
async def update_fallbacks(
    role: str,
    body: FallbacksUpdateIn,
    cs: ConfigStore = Depends(get_config_store),
    st: SupervisorState = Depends(get_state),
) -> dict[str, Any]:
    out = _config_call(cs.update_fallbacks, role, body.fallbacks)
    _log_channel_change(st, f"fallbacks {role}")
    return _channels_out(out)


@router.put("/v1/config/model-vision")
async def set_model_vision(
    body: ModelVisionIn,
    cs: ConfigStore = Depends(get_config_store),
) -> dict[str, Any]:
    return _channels_out(_config_call(cs.set_model_vision, body.model, body.vision))


@router.put("/v1/config/node-models/{node_id}")
async def update_node_model(
    node_id: str,
    body: ChannelRefUpdateIn,
    st: SupervisorState = Depends(get_state),
    cs: ConfigStore = Depends(get_config_store),
) -> dict[str, Any]:
    node = load_node(Path(st.workspace_root), node_id)
    if node is None or node.type != "ai":
        raise HTTPException(status_code=404, detail=f"不是 AI 节点：{node_id}")
    out = _config_call(cs.update_node_model, node_id, channel=body.channel, model=body.model)
    _log_channel_change(st, f"node {node_id}")
    return out
