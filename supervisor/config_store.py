from __future__ import annotations

import threading
from pathlib import Path
from typing import Any

import yaml

import clonoth_channels as chn
import clonoth_qq_behavior as qqb
from clonoth_fs import atomic_write_text, atomic_write_yaml
from clonoth_runtime import load_runtime_config

from .types import (
    AppConfigPublic,
    AudioConfigPublic,
    AudioConfigUpdateIn,
    AudioMimoPublic,
    AudioRyzaOnnxPublic,
    ChannelSummary,
)
from .tts import BACKEND_TYPES, check_config
from .tts.migration import migrate_config as migrate_audio, strip_old_runtime_keys
from .tts.mimo import MimoSettings
from .tts.ryza_onnx import RyzaSettings



def _redact_api_key(api_key: str) -> tuple[bool, str]:
    k = (api_key or "").strip()
    if not k:
        return False, ""
    if k.startswith("${") and k.endswith("}") and len(k) > 3:
        return True, f"<env:{k[2:-1].strip()}>"
    if len(k) <= 4:
        return True, "****"
    return True, "****" + k[-4:]


_CHANNEL_ID_CHARS = set("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_.-")


class ConfigStore:
    """YAML-backed store for data/config.yaml (channels, fallback order, node choices, audio).

    The layout is described in ``clonoth_channels``; reading an older file migrates
    it once and writes it back. api_key values are secrets (data/config.yaml is ignored by git).
    """

    def __init__(self, *, path: Path):
        self.path = path
        # data/config.yaml -> workspace root (node YAML files migrate with the config).
        self.root = path.parent.parent
        self._lock = threading.RLock()
        self.path.parent.mkdir(parents=True, exist_ok=True)
        self.reload()

    # ---- raw file ----

    def _load_raw(self) -> dict[str, Any]:
        if not self.path.exists():
            return {"version": 1}
        try:
            data = yaml.safe_load(self.path.read_text(encoding="utf-8"))
        except Exception:
            bak = self.path.with_suffix(self.path.suffix + ".bak")
            if not bak.exists():
                self.path.replace(bak)
            return {"version": 1}
        return data if isinstance(data, dict) else {"version": 1}

    def _save_raw(self, data: dict[str, Any]) -> None:
        atomic_write_yaml(self.path, data, secret=True)

    def reload(self) -> dict[str, Any]:
        with self._lock:
            existed = self.path.exists()
            raw = self._load_raw()
            data, audio_moved = migrate_audio(raw, root=self.root, runtime_cfg=load_runtime_config(self.root))
            data, changed = chn.migrate(data, root=self.root)
            if audio_moved and existed:
                bak = self.path.with_name(self.path.name + ".bak-audio")
                if not bak.exists():
                    atomic_write_text(bak, self.path.read_text(encoding="utf-8"), secret=True)
            if changed or audio_moved or not existed:
                self._save_raw(data)
            if audio_moved:
                strip_old_runtime_keys(self.root)
            return data

    # ---- public summary ----

    def get_public(self) -> AppConfigPublic:
        with self._lock:
            data = self._load_raw()
            summaries = [
                ChannelSummary(id=str(c["id"]), name=str(c.get("name") or c["id"]),
                               type=str(c.get("type") or ""), model=chn.resolve_ref(c.get("model"), self.root))
                for c in chn.channel_list(data)
            ]
            main_model = next((s.model for s in summaries if s.id == chn.MAIN), "")
            return AppConfigPublic(version=int(data.get("version") or 1), main_model=main_model,
                                   channels=summaries, audio=self.get_audio_public())

    def _vision(self, caps: dict[str, Any], model: str) -> bool:
        from engine.vision import vision_from_capabilities
        return vision_from_capabilities(caps, model)

    def get_channels_public(self) -> dict[str, Any]:
        """Channels (each with its role), the fallback order and node choices; api_keys redacted."""
        with self._lock:
            data = self._load_raw()
            caps = data.get("model_capabilities") if isinstance(data.get("model_capabilities"), dict) else {}
            channels = []
            for c in chn.channel_list(data):
                present, redacted = _redact_api_key(str(c.get("api_key") or ""))
                model = chn.resolve_ref(c.get("model"), self.root)
                base_url = str(c.get("base_url") or "")
                kind = str(c.get("type") or "")
                cid = str(c["id"])
                channels.append({
                    "id": cid, "name": str(c.get("name") or cid), "type": kind,
                    "role": chn.role_of(data, cid), "enabled": c.get("enabled") is not False,
                    "base_url": base_url, "base_url_resolved": chn.resolve_ref(base_url, self.root),
                    "model": model, "api_key_present": present, "api_key_redacted": redacted,
                    "vision": self._vision(caps, model),
                    "type_hint": chn.type_mismatch(kind, chn.resolve_ref(base_url, self.root)),
                })
            return {
                "channels": channels,
                "fallbacks": {role: chn.fallback_ids(data, role) for role in chn.FALLBACK_ROLES},
                "roles": dict(chn.ROLE_CHANNELS),
                "node_models": {k: self._ref_public(data, "node_models", k)
                                for k in (data.get("node_models") or {})},
                "model_capabilities": caps,
            }

    @staticmethod
    def _ref_public(data: dict[str, Any], scope: str, key: str) -> dict[str, str]:
        block = data.get(scope) if isinstance(data.get(scope), dict) else {}
        entry = block.get(key) if isinstance(block.get(key), dict) else {}
        return {"channel": str(entry.get("channel") or ""), "model": str(entry.get("model") or "")}

    # ---- channels ----

    def get_channel_secret(self, channel_id: str) -> chn.Channel:
        with self._lock:
            return chn.get_channel(self._load_raw(), channel_id, root=self.root)

    def upsert_channel(self, channel_id: str, *, name: str | None = None, type: str | None = None,
                       base_url: str | None = None, api_key: str | None = None, model: str | None = None,
                       enabled: bool | None = None, clear_api_key: bool = False,
                       copy_key_from: str | None = None) -> dict[str, Any]:
        cid = (channel_id or "").strip()
        if not cid or not set(cid) <= _CHANNEL_ID_CHARS or len(cid) > 64:
            raise ValueError("渠道 id 只能用字母、数字、_ . -，最长 64 位")
        with self._lock:
            data = self._load_raw()
            channels = [dict(c) for c in chn.channel_list(data)]
            entry = next((c for c in channels if str(c["id"]) == cid), None)
            if entry is None:
                if not (type or "").strip():
                    raise ValueError("新渠道必须选择格式")
                entry = {"id": cid, "name": chn.ROLE_CHANNELS.get(cid, cid), "type": "",
                         "base_url": "", "api_key": "", "model": ""}
                channels.append(entry)
            for key, value in (("name", name), ("type", type), ("base_url", base_url), ("model", model)):
                if value is not None:
                    entry[key] = value.strip().lower() if key == "type" else value.strip()
            if api_key is not None and api_key.strip():
                entry["api_key"] = api_key.strip()
            elif clear_api_key:
                entry["api_key"] = ""
            elif copy_key_from and not str(entry.get("api_key") or "").strip():
                src = next((c for c in channels if str(c["id"]) == copy_key_from.strip()), None)
                if src is None:
                    raise ValueError(f"渠道不存在：{copy_key_from}")
                entry["api_key"] = src.get("api_key") or ""
            if enabled is not None:
                if cid == chn.MAIN and not enabled:
                    raise ValueError("主模型不能关闭")
                if enabled:
                    entry.pop("enabled", None)
                else:
                    entry["enabled"] = False
            entry["name"] = entry.get("name") or chn.ROLE_CHANNELS.get(cid, cid)
            data["channels"] = channels
            self._save_raw(data)
            return self.get_channels_public()

    def delete_channel(self, channel_id: str) -> dict[str, Any]:
        with self._lock:
            data = self._load_raw()
            if channel_id == chn.MAIN:
                raise ValueError("主模型不能删除")
            used = chn.references(data, channel_id)
            if used:
                raise ValueError(f"渠道「{channel_id}」正在使用：{'、'.join(used)}；请先改掉这些引用")
            data["channels"] = [c for c in chn.channel_list(data) if str(c["id"]) != channel_id]
            if isinstance(data.get("fallbacks"), dict):
                data["fallbacks"] = {role: [e for e in chn.fallback_entries(data, role) if e.get("channel") != channel_id]
                                     for role in data["fallbacks"]}
            self._save_raw(data)
            return self.get_channels_public()

    def set_main_model(self, model: str) -> str:
        """Change the main model (chat commands); returns its channel id."""
        model = (model or "").strip()
        if not model:
            raise ValueError("model is required")
        with self._lock:
            data = self._load_raw()
            channels = [dict(c) for c in chn.channel_list(data)]
            main = next((c for c in channels if str(c["id"]) == chn.MAIN), None)
            if main is None:
                raise ValueError("还没有配置主模型")
            main["model"] = model
            data["channels"] = channels
            self._save_raw(data)
            return chn.MAIN

    # ---- fallbacks / capabilities ----

    def update_fallbacks(self, role: str, channel_ids: list[str]) -> dict[str, Any]:
        """Set ``role``'s fallback order. Options already on an entry are kept."""
        role = (role or "").strip()
        if role not in chn.FALLBACK_ROLES:
            raise ValueError(f"「{role or '（空）'}」没有备用链路，可选：{'、'.join(chn.FALLBACK_ROLES)}")
        with self._lock:
            data = self._load_raw()
            types = {str(c["id"]): str(c.get("type") or "") for c in chn.channel_list(data)}
            old = {str(e.get("channel")): e for e in chn.fallback_entries(data, role)}
            chain: list[dict[str, Any]] = []
            for cid in channel_ids:
                cid = str(cid or "").strip()
                if cid not in types:
                    raise ValueError(f"备用链路引用了不存在的渠道：{cid or '（空）'}")
                if cid in chn.ROLE_CHANNELS:
                    raise ValueError(f"「{chn.ROLE_CHANNELS[cid]}」不能当作备用链路")
                if not chn.fallback_type_ok(role, types[cid]):
                    raise ValueError(f"渠道「{cid}」的格式 {types[cid] or '（空）'} 不能用作「{chn.ROLE_CHANNELS[role]}」的备用链路")
                other = chn.fallback_role_of(data, cid)
                if (other and other != role) or any(e["channel"] == cid for e in chain):
                    raise ValueError(f"渠道「{cid}」已在「{chn.ROLE_CHANNELS[other or role]}」的备用链路里")
                chain.append({**old.get(cid, {}), "channel": cid})
            block = data.get("fallbacks") if isinstance(data.get("fallbacks"), dict) else {}
            data["fallbacks"] = {**block, role: chain}
            self._save_raw(data)
            return self.get_channels_public()

    def set_model_vision(self, model: str, vision: bool) -> dict[str, Any]:
        model = (model or "").strip()
        if not model:
            raise ValueError("model is required")
        with self._lock:
            data = self._load_raw()
            caps = data.get("model_capabilities") if isinstance(data.get("model_capabilities"), dict) else {}
            entry = caps.get(model) if isinstance(caps.get(model), dict) else {}
            entry["vision"] = bool(vision)
            caps[model] = entry
            data["model_capabilities"] = caps
            self._save_raw(data)
            return self.get_channels_public()

    # ---- node models ----

    def update_node_model(self, node_id: str, *, channel: str | None = None, model: str | None = None) -> dict[str, str]:
        with self._lock:
            data = self._load_raw()
            block = data.get("node_models") if isinstance(data.get("node_models"), dict) else {}
            entry = dict(block.get(node_id)) if isinstance(block.get(node_id), dict) else {}
            if channel is not None:
                cid = channel.strip()
                if cid and cid not in {str(c["id"]) for c in chn.channel_list(data)}:
                    raise ValueError(f"渠道不存在：{cid}")
                entry["channel"] = cid
            if model is not None:
                entry["model"] = model.strip()
            entry = {k: v for k, v in entry.items() if v}
            if entry:
                block[node_id] = entry
            else:
                block.pop(node_id, None)
            data["node_models"] = block
            self._save_raw(data)
            return {"node_id": node_id, **self._ref_public(data, "node_models", node_id)}

    # ---- qq behaviour (schema: clonoth_qq_behavior) ----

    def get_qq_behavior(self) -> dict[str, Any]:
        with self._lock:
            return qqb.dump(qqb.parse(self._load_raw().get("qq")))

    def update_qq_behavior(self, patch: dict[str, Any]) -> dict[str, Any]:
        """Merge a (partial) update into the ``qq:`` block; raises QQBehaviorError before writing."""
        with self._lock:
            data = self._load_raw()
            current = qqb.dump(qqb.parse(data.get("qq")))
            cfg = qqb.parse(qqb.merge(current, patch), strict=True)
            data["qq"] = qqb.dump(cfg)
            self._save_raw(data)
            return data["qq"]

    # ---- audio (schema: supervisor/tts) ----

    def get_audio_raw(self) -> dict[str, Any]:
        """The ``audio`` block as stored (``${ENV}`` references unresolved); TtsService reads this."""
        with self._lock:
            block = self._load_raw().get("audio")
            return dict(block) if isinstance(block, dict) else {}

    def get_mimo_settings(self) -> MimoSettings | None:
        """Resolved ``audio.mimo`` (ASR and TTS share it); None when the block is absent."""
        block = self.get_audio_raw().get("mimo")
        return MimoSettings.from_mapping(block) if isinstance(block, dict) else None

    def get_audio_public(self) -> AudioConfigPublic:
        audio = self.get_audio_raw()
        try:
            default = check_config(audio)
        except ValueError:
            default = str((audio.get("tts") or {}).get("default") or "")
        out = AudioConfigPublic(default=default)
        if isinstance(audio.get("mimo"), dict):
            m = MimoSettings.from_mapping(audio["mimo"])
            present, redacted = _redact_api_key(m.api_key)
            out.mimo = AudioMimoPublic(**{**m.__dict__, "api_key": redacted, "api_key_present": present})
        if isinstance(audio.get("ryza_onnx"), dict):
            try:
                out.ryza_onnx = AudioRyzaOnnxPublic(**RyzaSettings.from_mapping(audio["ryza_onnx"]).__dict__)
            except ValueError:
                out.ryza_onnx = None
        return out

    def update_audio(self, update: AudioConfigUpdateIn) -> dict[str, Any]:
        """Merge into ``audio``; raises ValueError (nothing written) when the result is invalid.

        Returns the new raw block so the caller can reconfigure TtsService.
        """
        with self._lock:
            data = self._load_raw()
            audio = dict(data.get("audio")) if isinstance(data.get("audio"), dict) else {}
            for name in update.remove:
                if name not in BACKEND_TYPES:
                    raise ValueError(f"unknown TTS backend {name!r}")
                audio.pop(name, None)
            for name, patch in (("mimo", update.mimo), ("ryza_onnx", update.ryza_onnx)):
                if patch is None:
                    continue
                block = dict(audio.get(name)) if isinstance(audio.get(name), dict) else {}
                for key, value in patch.model_dump(exclude_none=True).items():
                    block[key] = value.strip() if isinstance(value, str) else value
                audio[name] = block
            if update.default is not None:
                tts = dict(audio.get("tts")) if isinstance(audio.get("tts"), dict) else {}
                tts["default"] = update.default.strip().lower()
                audio["tts"] = tts
            check_config(audio)
            data["audio"] = audio
            self._save_raw(data)
            return audio
