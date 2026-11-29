from __future__ import annotations

from contextvars import ContextVar
from dataclasses import dataclass, field
import hashlib
import inspect
from pathlib import Path
from typing import Any

import clonoth_channels as chn

from .channel_cooldown import cooldown_scope
from .node import Node

_current_sticky_sid_var: ContextVar[str] = ContextVar("_current_sticky_sid_var", default="")


def parse_sticky_session_config(raw: Any) -> dict[str, Any] | None:
    """Normalize sticky_session config from bool or dict.

    Returns:
      - None if not configured
      - {"enabled": False, ...} if explicitly disabled
      - {"enabled": True, "header": str, "ip_prefix": str} if enabled
    """
    if raw is None:
        return None
    if isinstance(raw, bool):
        return {
            "enabled": raw,
            "header": "X-Forwarded-For",
            "ip_prefix": "10",
        }
    if isinstance(raw, dict):
        enabled = bool(raw.get("enabled", True))
        header = str(raw.get("header") or "X-Forwarded-For").strip() or "X-Forwarded-For"
        ip_prefix = str(raw.get("ip_prefix") or "10").strip().strip(".") or "10"
        return {
            "enabled": enabled,
            "header": header,
            "ip_prefix": ip_prefix,
        }
    return None


def compute_sticky_ip(session_key: str, ip_prefix: str = "10") -> str:
    """Deterministically map a session_key into an IPv4 string under ip_prefix."""
    clean_prefix = str(ip_prefix or "10").strip().strip(".")
    parts = [p.strip() for p in clean_prefix.split(".") if p.strip()]
    octets: list[int] = []
    for p in parts[:4]:
        try:
            val = int(p)
            if 0 <= val <= 255:
                octets.append(val)
        except ValueError:
            pass
    if not octets:
        octets = [10]
    if len(octets) >= 4:
        return ".".join(str(x) for x in octets[:4])

    digest = hashlib.md5(str(session_key or "default").encode("utf-8")).digest()
    needed = 4 - len(octets)
    for i in range(needed):
        b = digest[i]
        if i == needed - 1:
            # Avoid .0 and .255 on final host octet
            octets.append(1 + (b % 254))
        else:
            octets.append(b)
    return ".".join(str(x) for x in octets)


class StickyHttpProxy:
    """Lightweight httpx.AsyncClient proxy that injects a sticky session header
    into post/get/request/stream/build_request/send calls while sharing the
    underlying connection pool.
    """

    def __init__(self, client: Any, header_name: str, header_value: str):
        self._client = client
        self._header_name = header_name
        self._header_value = header_value

    def _merge_headers(self, headers: Any) -> dict[str, Any]:
        merged: dict[str, Any] = dict(headers) if headers else {}
        lower_keys = {str(k).lower() for k in merged.keys()}
        if self._header_name.lower() not in lower_keys:
            merged[self._header_name] = self._header_value
        return merged

    async def post(self, url: Any, **kwargs: Any) -> Any:
        kwargs["headers"] = self._merge_headers(kwargs.get("headers"))
        return await self._client.post(url, **kwargs)

    async def get(self, url: Any, **kwargs: Any) -> Any:
        kwargs["headers"] = self._merge_headers(kwargs.get("headers"))
        return await self._client.get(url, **kwargs)

    async def request(self, method: str, url: Any, **kwargs: Any) -> Any:
        kwargs["headers"] = self._merge_headers(kwargs.get("headers"))
        return await self._client.request(method, url, **kwargs)

    def stream(self, method: str, url: Any, **kwargs: Any) -> Any:
        kwargs["headers"] = self._merge_headers(kwargs.get("headers"))
        return self._client.stream(method, url, **kwargs)

    def build_request(self, method: str, url: Any, **kwargs: Any) -> Any:
        kwargs["headers"] = self._merge_headers(kwargs.get("headers"))
        return self._client.build_request(method, url, **kwargs)

    async def send(self, request: Any, **kwargs: Any) -> Any:
        if hasattr(request, "headers") and self._header_name not in request.headers:
            request.headers[self._header_name] = self._header_value
        return await self._client.send(request, **kwargs)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._client, name)


def wrap_http_with_sticky_session(
    http: Any,
    sticky_cfg_raw: Any,
    session_key: str,
) -> Any:
    """Wrap an httpx.AsyncClient with StickyHttpProxy if sticky_cfg_raw is enabled."""
    if http is None or not session_key:
        return http
    parsed = parse_sticky_session_config(sticky_cfg_raw)
    if not parsed or not parsed.get("enabled"):
        return http
    base_client = getattr(http, "_client", http)
    sticky_ip = compute_sticky_ip(session_key, parsed["ip_prefix"])
    return StickyHttpProxy(base_client, parsed["header"], sticky_ip)


@dataclass
class ResolvedProvider:
    model: str
    # provider_type 是 ProviderRegistry 的 key（渠道方案的 type）。
    provider_type: str
    api_key: str = ""
    base_url: str = ""
    provider_options: dict[str, Any] = field(default_factory=dict)
    channel_id: str = ""
    # engine.channel_cooldown scope; empty when a session override replaced the
    # address or key (no longer the configured channel, so it never cools down).
    cooldown_scope: str = ""


def channel_provider(ch: chn.Channel, *, replaced: bool = False) -> ResolvedProvider:
    """One configured channel as a ResolvedProvider (its options become provider_options).

    ``replaced``: a session override swapped the address or key, so the result is no
    longer the configured channel and gets no cooldown scope.
    """
    po: dict[str, Any] = {k: v for k, v in ch.options.items() if k != "sticky_session"}
    if "sticky_session" in ch.options:
        po["_provider_sticky_session"] = ch.options["sticky_session"]
    return ResolvedProvider(model=ch.model, provider_type=ch.type, api_key=ch.api_key,
                            base_url=ch.base_url, provider_options=po, channel_id=ch.id,
                            cooldown_scope="" if replaced else cooldown_scope(ch.id, ch.model))


def resolve_provider(
    workspace_root: Path,
    node: Node,
    session_override: dict[str, Any] | None = None,
    cfg: dict[str, Any] | None = None,
) -> ResolvedProvider:
    """节点要用的渠道：角色渠道 / node_models / 主模型，再叠加会话覆盖（clonoth_channels）。

    Raises clonoth_channels.ChannelError when no scheme is configured.
    """
    cfg = cfg if cfg is not None else chn.load_config(workspace_root)
    ch = chn.node_channel(cfg, node.id, root=workspace_root)
    override = session_override if isinstance(session_override, dict) else {}
    ch = chn.apply_session_override(cfg, ch, override, root=workspace_root)

    replaced = any(str(override.get(k) or "").strip() for k in ("base_url", "api_key"))
    rp = channel_provider(ch, replaced=replaced)
    po = rp.provider_options
    raw_override_po = override.get("provider_options")
    if isinstance(raw_override_po, dict):
        po.update(raw_override_po)
    for key in ("reasoning_field", "reasoning_effort", "max_tokens", "max_completion_tokens", "thought_summary"):
        if override.get(key) is not None:
            po[key] = override[key]
    raw_override_tc = override.get("thinking_config")
    if isinstance(raw_override_tc, dict):
        existing_tc = po.get("thinking_config")
        po["thinking_config"] = {**existing_tc, **raw_override_tc} if isinstance(existing_tc, dict) else dict(raw_override_tc)

    cur_sid = _current_sticky_sid_var.get()
    if cur_sid and getattr(node, "persistent", False) and not cur_sid.endswith(f":{node.id}"):
        po.setdefault("_sticky_session_id", f"{cur_sid}:{node.id}")
    return rp


def merge_provider_options(base: dict[str, Any], overlay: dict[str, Any]) -> dict[str, Any]:
    """Recursively merge provider options; ``overlay`` wins (copies, never mutates inputs)."""
    # [AutoC 2026-06-01] Why: provider-wide defaults belong in runtime.yaml, but
    # individual nodes still need to override a nested option such as reasoning
    # effort. Purpose: pass one complete provider_options dict to provider adapters
    # without mutating runtime or node configuration objects.
    merged: dict[str, Any] = dict(base or {})
    for key, value in (overlay or {}).items():
        base_value = merged.get(key)
        if isinstance(base_value, dict) and isinstance(value, dict):
            merged[key] = merge_provider_options(base_value, value)
        else:
            merged[key] = value
    return merged


def provider_options_for(runtime_cfg: dict[str, Any], rp: ResolvedProvider,
                         node_options: Any = None) -> dict[str, Any]:
    """runtime.yaml providers.<type>.options, then the node's provider_options, then the channel's."""
    provider_cfg = (runtime_cfg.get("providers") or {}).get(rp.provider_type)
    global_options = provider_cfg.get("options") if isinstance(provider_cfg, dict) else {}
    if not isinstance(global_options, dict):
        global_options = {}
    po = merge_provider_options(global_options, node_options if isinstance(node_options, dict) else {})
    if isinstance(rp.provider_options, dict) and rp.provider_options:
        po = merge_provider_options(po, rp.provider_options)
    return po


def _instantiate_provider(provider_cls: type, init_kwargs: dict[str, Any]) -> Any:
    """Instantiate a provider, passing only kwargs its constructor accepts."""
    # [provider-registry 2026-05-03] Provider constructors differ (OpenAI takes no
    # provider_options); a constructor declaring **kwargs gets the full superset.
    parameters = inspect.signature(provider_cls).parameters
    if any(param.kind is inspect.Parameter.VAR_KEYWORD for param in parameters.values()):
        return provider_cls(**init_kwargs)
    allowed = {
        name
        for name, param in parameters.items()
        if param.kind in {inspect.Parameter.POSITIONAL_OR_KEYWORD, inspect.Parameter.KEYWORD_ONLY}
    }
    return provider_cls(**{key: value for key, value in init_kwargs.items() if key in allowed})


def create_provider(rp: ResolvedProvider, *, llm_http: Any, provider_options: dict[str, Any]) -> Any:
    """The provider object for ``rp`` through ProviderRegistry — the one construction path
    (task inference and the channel test both use it).

    Raises clonoth_channels.ChannelError when the channel's type is not registered.
    """
    from providers import registry as provider_registry

    provider_cls = provider_registry.get((rp.provider_type or "").strip().lower())
    if provider_cls is None:
        raise chn.ChannelError(
            f"渠道方案「{rp.channel_id}」的类型 '{rp.provider_type}' 未注册（可选：{provider_registry.list()}）")
    effective_po = merge_provider_options(rp.provider_options or {}, provider_options)
    # sticky_session: explicit provider_options (session_override > node > runtime)
    # > the channel's own setting (_provider_sticky_session).
    sticky_cfg = effective_po.get("sticky_session")
    if sticky_cfg is None:
        sticky_cfg = effective_po.get("_provider_sticky_session")
    sticky_sid = str(effective_po.get("_sticky_session_id") or _current_sticky_sid_var.get() or "").strip()
    provider = _instantiate_provider(provider_cls, {
        "http": wrap_http_with_sticky_session(llm_http, sticky_cfg, sticky_sid),
        "api_key": rp.api_key,
        "base_url": rp.base_url or None,
        "model": rp.model,
        "provider_options": effective_po,
    })
    provider.channel_id = rp.channel_id
    provider.cooldown_scope = rp.cooldown_scope
    return provider
