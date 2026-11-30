"""生图渠道：可用性判定、选路与失败转移的唯一实现。

每种生图方式有一个角色渠道（设置 → 模型 → Gemini/GPT 生图）和一条按序的备用链
（``fallbacks.<角色>``，clonoth_channels）。角色渠道缺失或关闭 = 整个生图方式不可用，
备用链也不用。门控（gating）、可用性注入（image_gen_inject）读 ``image_channel_availability``；
两个生图工具（tools/gpt_image_2.py、tools/gemini_image.py）只负责协议请求与解析，
选路、重试、冷却与尝试记录都在 ``run_image_route``。

失败分类用 providers.failure.classify（与聊天同一套规则），冷却用 engine.channel_cooldown，
同渠道重试的等待用 providers.failure.retry_delay 与 ``engine.retry.*``。
"""
from __future__ import annotations

import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable, Iterable
from urllib.error import HTTPError, URLError

import clonoth_channels as chn

# 绘图渠道 -> (生图角色渠道 id, 生图工具名)
IMAGE_CHANNELS: dict[str, tuple[str, str]] = {
    "gpt": ("image_gpt", "gpt_image_2"),
    "gemini": ("image", "gemini_image"),
}
IMAGE_GEN_TOOLS = frozenset(tool for (_slot, tool) in IMAGE_CHANNELS.values())
# 两个渠道都未配置时从委派目标中移除的节点
IMAGE_GEN_NODE_ID = "draw.image_gen"
# NovelAI 渠道（tools/drawtools/settings.yaml 的 api 段 + NOVELAI_API_KEY）缺密钥时不可见的工具
NOVELAI_TOOLS = frozenset({"nai_generate", "nai_generate_from_plan", "nai_edit"})

REQUEST_TIMEOUT = 120.0  # 单次请求上限（正常生图 30-90 秒）
MIN_ATTEMPT_SEC = 30.0   # 剩余预算不足此值时不再发起请求
MAX_SAME_RETRIES = 1     # 同一渠道最多再试一次


def image_route(cfg: dict[str, Any], mode: str, *, root: Path | str | None = None) -> list[chn.Channel]:
    """[角色渠道, *备用链]；角色渠道缺失或关闭时为 []。"""
    slot = IMAGE_CHANNELS[mode][0]
    primary = chn.slot_channel(cfg, slot, root=root)
    return [primary, *chn.fallback_channels(cfg, slot, root=root)] if primary is not None else []


def image_channel_availability(workspace_root: Path | str) -> dict[str, bool]:
    """返回 {'gpt': bool, 'gemini': bool}。"""
    cfg = chn.load_config(workspace_root)
    result: dict[str, bool] = {}
    for mode in IMAGE_CHANNELS:
        try:
            result[mode] = bool(image_route(cfg, mode, root=workspace_root))
        except chn.ChannelError:
            result[mode] = False
    return result


def novelai_available(workspace_root: Path | str) -> bool:
    """NovelAI 渠道可用 = 能解析出 API 密钥（与出图时 agent/config.resolve_api_key 同一条规则）。"""
    from .agent.config import load_draw_settings, resolve_api_key

    root = Path(workspace_root)
    return bool(resolve_api_key(load_draw_settings(root), root))


# ---------------------------------------------------------------------------
#  失败
# ---------------------------------------------------------------------------

def redact(text: str, secrets: Iterable[str]) -> str:
    for secret in secrets:
        if secret:
            text = text.replace(secret, "***")
    return text


def failure(error: str, *, status: int = 0, kind: str = "", secrets: Iterable[str] = ()) -> Any:
    """工具自己判定的失败（无图、缺密钥等）；``kind`` 直接指定 classify 的分类。"""
    from providers.base import ProviderResponse
    return ProviderResponse(ok=False, status_code=status, error=redact(error, secrets),
                            provider_meta={"failure_kind": kind} if kind else {})


def http_failure(exc: BaseException, *, secrets: Iterable[str] = ()) -> Any:
    """urllib 异常 -> ProviderResponse，供 classify 判定。正文与信息中的密钥脱敏。"""
    from providers.base import ProviderResponse
    secrets = tuple(secrets)
    if isinstance(exc, HTTPError):
        try:
            body = exc.read().decode("utf-8", errors="replace")[:2000]
        except Exception:
            body = ""
        meta: dict[str, Any] = {}
        try:
            retry_after = float(exc.headers.get("Retry-After") or "")
        except (TypeError, ValueError, AttributeError):
            retry_after = None
        if retry_after is not None and retry_after >= 0:
            meta["http"] = {"retry_after": retry_after}
        return ProviderResponse(ok=False, status_code=exc.code, error=redact(f"HTTP {exc.code}: {body}".strip(), secrets),
                                provider_meta=meta)
    reason = exc.reason if isinstance(exc, URLError) else exc
    timed_out = isinstance(reason, TimeoutError) or "timed out" in str(reason).lower()
    name = "timeout" if timed_out else type(reason).__name__
    return ProviderResponse(ok=False, status_code=0, error=redact(f"{name}: {reason}", secrets),
                            provider_meta={"transport_error": name})


# ---------------------------------------------------------------------------
#  选路与失败转移
# ---------------------------------------------------------------------------

@dataclass(frozen=True)
class Attempt:
    channel: str
    model: str
    ok: bool
    kind: str = ""
    status: int | None = None
    elapsed_ms: float = 0


@dataclass
class RouteResult:
    value: Any | None                 # call 的成功结果；None = 失败
    primary: str                      # 角色渠道 id
    channel: chn.Channel | None = None  # 成功的渠道
    attempts: list[Attempt] = field(default_factory=list)
    error: str = ""

    def data(self) -> dict[str, Any]:
        """写进工具结果 data 的部分：最终渠道 id 与尝试记录（不含地址和密钥）。"""
        return {"channel": self.channel.id if self.channel else "", "attempts": [asdict(a) for a in self.attempts]}

    def note(self) -> str:
        """用了备用渠道时追加在工具 result 末尾的说明。"""
        if self.channel is None or self.channel.id == self.primary:
            return ""
        return f"（主渠道失败，本次改用 {self.channel.name}）"


def _summary(attempts: list[Attempt], last_error: str) -> str:
    parts = [" ".join(x for x in (a.channel, a.kind, str(a.status or "")) if x) for a in attempts]
    text = f"生图失败，已尝试 {len(attempts)} 条渠道：{'，'.join(parts)}"
    return f"{text}；最后错误：{last_error}" if last_error else text


def run_image_route(root: Path | str, mode: str, call: Callable[[chn.Channel, float], Any], *,
                    budget_sec: float, clock: Callable[[], float] = time.time,
                    sleep: Callable[[float], None] = time.sleep) -> RouteResult:
    """依次对 image_route 的每条渠道调用 ``call(channel, timeout)``。

    call 成功返回任意结果，失败返回 ProviderResponse（``http_failure`` / ``failure``）。
    冷却中的渠道跳过；剩余预算不足 MIN_ATTEMPT_SEC 时停止；classify 判为 retry_same 且
    等待放得进预算时同渠道最多再试一次；try_next 换下一条，否则停止。
    """
    from clonoth_runtime import get_float, load_runtime_config
    from engine.channel_cooldown import ChannelCooldowns, cooldown_scope
    from providers.base import ProviderResponse
    from providers.failure import COOLDOWN, DEADLINE, QUOTA_KINDS, classify, retry_delay

    slot = IMAGE_CHANNELS[mode][0]
    root = Path(root)
    out = RouteResult(value=None, primary=slot)
    route = image_route(chn.load_config(root), mode, root=root)
    if not route:
        out.error = f"{chn.ROLE_CHANNELS[slot]}未配置或已关闭：在 设置 → 模型 → {chn.ROLE_CHANNELS[slot]} 开启"
        return out
    runtime_cfg = load_runtime_config(root)
    cooldowns = ChannelCooldowns.from_config(root, runtime_cfg, clock=clock)
    retry = {
        "initial": get_float(runtime_cfg, "engine.retry.initial_delay_sec", 1.0, min_value=0.1, max_value=60.0),
        "backoff": get_float(runtime_cfg, "engine.retry.backoff_multiplier", 2.0, min_value=1.0, max_value=10.0),
        "max_delay": get_float(runtime_cfg, "engine.retry.max_delay_sec", 30.0, min_value=1.0, max_value=300.0),
    }
    max_wait = get_float(runtime_cfg, "engine.retry.max_wait_sec", 60.0, min_value=0.0, max_value=3600.0)
    deadline = clock() + budget_sec
    last_error = ""

    for ch in route:
        scope = cooldown_scope(ch.id, ch.model)
        if cooldowns is not None and cooldowns.remaining(scope) > 0:
            out.attempts.append(Attempt(ch.id, ch.model, False, COOLDOWN))
            continue
        retries = 0
        while True:
            left = deadline - clock()
            if left < MIN_ATTEMPT_SEC:
                out.attempts.append(Attempt(ch.id, ch.model, False, DEADLINE))
                out.error = _summary(out.attempts, last_error)
                return out
            started = clock()
            result = call(ch, min(REQUEST_TIMEOUT, left))
            elapsed_ms = round((clock() - started) * 1000, 1)
            if not isinstance(result, ProviderResponse):
                out.attempts.append(Attempt(ch.id, ch.model, True, elapsed_ms=elapsed_ms))
                if cooldowns is not None:
                    cooldowns.clear(scope)
                out.value, out.channel = result, ch
                return out
            f = classify(result)
            kind = f.kind if f else ""
            out.attempts.append(Attempt(ch.id, ch.model, False, kind, result.status_code or None, elapsed_ms))
            last_error = str(result.error or kind)
            if f is None:
                break
            if f.kind in QUOTA_KINDS and cooldowns is not None:
                cooldowns.record(scope, f.kind, f.retry_after_sec)
            if retries < MAX_SAME_RETRIES:
                room = deadline - clock() - MIN_ATTEMPT_SEC
                delay = retry_delay(f, retries + 1, **retry, max_wait=min(max_wait, room))
                if delay is not None:
                    retries += 1
                    sleep(delay)
                    continue
            if f.try_next:
                break
            out.error = _summary(out.attempts, last_error)
            return out
    out.error = _summary(out.attempts, last_error)
    return out
