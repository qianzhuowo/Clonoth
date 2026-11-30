"""reply_quality: check the reply about to reach the user; regenerate once when a rule hits.

Only the final reply is checked (plain text in hybrid mode, or a lone finish/ask
call; see engine.inference.reply_view). A hit re-asks the same channel through
``call_provider`` with one feedback message appended; neither the rejected text
nor the feedback enters history, and the host voids the rejected request's card.
Quality retries have their own budget (one per step, ``max_retries_per_task`` per
task) and never trigger the fallback channel: bad content is not a broken channel.

Rules live in ``config/reply_quality.yaml`` (template: reply_quality.example.yaml);
no file or no rules = no check. Enable/disable through the plugin manager.
"""
from __future__ import annotations

import fnmatch
import logging
import re
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import yaml

from engine.builtin.preempt import is_user_entry_task
from engine.builtin.result import hook_result
from engine.inference.reply_view import ReplyView, final_reply, with_reply_text
from engine.protocol import TaskAction
from providers.base import ProviderResponse

log = logging.getLogger(__name__)

PLUGIN_META = {
    "name": "reply_quality",
    "version": "1.0.0",
    "description": "最终回复命中规则时带反馈重新生成一次",
    "author": "clonoth",
    "processes": ["engine"],
    "handler_class": "ReplyQualityHandler",
    "hook_points": [("after_llm_call", "handle")],
    # After fallback_provider (-20): judge only the response that will be delivered.
    "priority": -30,
}

CONFIG_NAME = "reply_quality.yaml"
MAX_RULES = 32
MAX_PATTERN = 200
MATCHES = ("contains", "regex", "exact")
ON_EXHAUSTED = ("keep", "fail", "replace")
REASON = "reply_quality"
_QUOTED = re.compile(r"「[^」]*」|“[^”]*”|\"[^\"]*\"")


@dataclass(frozen=True)
class Rule:
    label: str
    match: str
    pattern: str
    ignore_quoted: bool
    regex: re.Pattern[str] | None = None

    def hits(self, text: str) -> bool:
        if self.ignore_quoted:
            text = _QUOTED.sub("", text)
        if self.match == "exact":
            return text.strip() == self.pattern
        if self.match == "regex":
            return self.regex.search(text) is not None
        return self.pattern in text


@dataclass(frozen=True)
class Config:
    rules: tuple[Rule, ...]
    nodes: tuple[str, ...] = ()
    max_chars: int = 4000
    max_retries_per_task: int = 2
    feedback: str = "上一条回复未通过检查（{label}）。请直接重新回复用户，不要提及本提示。"
    on_exhausted: str = "keep"
    replacement_text: str = ""
    fail_message: str = "本次没有获得有效回复。"

    def applies_to(self, node_id: str) -> bool:
        return not self.nodes or any(fnmatch.fnmatchcase(node_id, p) for p in self.nodes)

    def first_hit(self, text: str) -> Rule | None:
        head = text[: self.max_chars]
        return next((r for r in self.rules if r.hits(head)), None)


def parse_config(data: Any) -> Config:
    """Validated config; raises ValueError on anything malformed."""
    if data is None:
        data = {}
    if not isinstance(data, dict):
        raise ValueError("top level must be a mapping")
    raw_rules = data.get("rules")
    if raw_rules is None:
        raw_rules = []
    if not isinstance(raw_rules, list):
        raise ValueError("rules must be a list")
    if len(raw_rules) > MAX_RULES:
        log.warning("reply_quality: %d rules, only the first %d are used", len(raw_rules), MAX_RULES)
    rules = []
    for i, item in enumerate(raw_rules[:MAX_RULES]):
        if not isinstance(item, dict):
            raise ValueError(f"rules[{i}] must be a mapping")
        match = str(item.get("match") or "contains")
        if match not in MATCHES:
            raise ValueError(f"rules[{i}].match must be one of {MATCHES}")
        pattern = str(item.get("pattern") or "")
        if not pattern:
            raise ValueError(f"rules[{i}].pattern is empty")
        if len(pattern) > MAX_PATTERN:
            log.warning("reply_quality: rules[%d].pattern cut to %d chars", i, MAX_PATTERN)
            pattern = pattern[:MAX_PATTERN]
        try:
            regex = re.compile(pattern) if match == "regex" else None
        except re.error as exc:
            raise ValueError(f"rules[{i}].pattern: {exc}") from exc
        rules.append(Rule(label=str(item.get("label") or f"rule{i + 1}"), match=match, pattern=pattern,
                          ignore_quoted=bool(item.get("ignore_quoted", False)), regex=regex))
    nodes = data.get("nodes")
    if nodes is None:
        nodes = []
    if not isinstance(nodes, list):
        raise ValueError("nodes must be a list")
    on_exhausted = str(data.get("on_exhausted") or "keep")
    if on_exhausted not in ON_EXHAUSTED:
        raise ValueError(f"on_exhausted must be one of {ON_EXHAUSTED}")
    defaults = Config(rules=())
    replacement_text = str(data.get("replacement_text") or "")
    if on_exhausted == "replace" and not replacement_text.strip():
        raise ValueError("on_exhausted: replace needs replacement_text")
    return Config(
        rules=tuple(rules),
        nodes=tuple(str(n) for n in nodes),
        max_chars=max(1, int(data.get("max_chars", defaults.max_chars))),
        max_retries_per_task=max(0, int(data.get("max_retries_per_task", defaults.max_retries_per_task))),
        feedback=str(data.get("feedback") or defaults.feedback),
        on_exhausted=on_exhausted,
        replacement_text=replacement_text,
        fail_message=str(data.get("fail_message") or defaults.fail_message),
    )


# path -> (mtime_ns, config or None when invalid); a broken file is logged once per version.
_cache: dict[Path, tuple[int, Config | None]] = {}


def load_config(path: Path) -> Config | None:
    """Current config, re-read only when the file changes; None = do not check."""
    try:
        mtime = path.stat().st_mtime_ns
    except OSError:
        _cache.pop(path, None)
        return None
    cached = _cache.get(path)
    if cached is not None and cached[0] == mtime:
        return cached[1]
    try:
        cfg: Config | None = parse_config(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, TypeError, yaml.YAMLError) as exc:
        log.warning("reply_quality: %s is invalid, replies are not checked: %s", path, exc)
        cfg = None
    _cache[path] = (mtime, cfg)
    return cfg


class ReplyQualityHandler:
    name = "reply_quality"

    async def handle(self, ctx: Any):
        resp = ctx.response
        ls = (ctx.extra or {}).get("loop_state")
        if resp is None or not resp.ok or ls is None or not is_user_entry_task(ls):
            return None
        cfg = load_config(Path(ctx.rctx.workspace_root) / "config" / CONFIG_NAME)
        if cfg is None or not cfg.rules or not cfg.applies_to(str(ctx.node.id)):
            return None
        view = final_reply(resp, ctx.node)
        rule = cfg.first_hit(view.text) if view is not None else None
        if rule is None:
            return None

        state = ls.plugin_data.setdefault(REASON, {"retries": 0})
        if state["retries"] >= cfg.max_retries_per_task:
            return await self._exhausted(ctx, cfg, rule, resp, view)
        state["retries"] += 1
        await self._emit(ctx, rule, "retry")
        feedback = {"role": "user", "content": cfg.feedback.replace("{label}", rule.label)}
        new = await ctx.extra["call_provider"](ctx.provider, messages=[*ctx.messages, feedback], reason=REASON)
        if isinstance(new, TaskAction):
            return hook_result(action=new)
        if new is None:  # preempted
            return hook_result(skip_step=True)
        if not new.ok:  # the retry itself failed: no fallback, judge the original
            return await self._exhausted(ctx, cfg, rule, resp, view)
        new_view = final_reply(new, ctx.node)
        new_rule = cfg.first_hit(new_view.text) if new_view is not None else None
        if new_rule is None:  # passes, or became real tool calls: deliver it
            ctx.response = new
            return hook_result(modified=True)
        return await self._exhausted(ctx, cfg, new_rule, new, new_view)

    async def _exhausted(self, ctx: Any, cfg: Config, rule: Rule, resp: ProviderResponse, view: ReplyView):
        await self._emit(ctx, rule, cfg.on_exhausted)
        if cfg.on_exhausted == "fail":
            ctx.response = ProviderResponse(ok=False, error=cfg.fail_message,
                                            provider_meta={"reply_quality": rule.label})
        elif cfg.on_exhausted == "replace":
            ctx.response = with_reply_text(resp, view, cfg.replacement_text)
        else:
            ctx.response = resp
        return hook_result(modified=True)

    async def _emit(self, ctx: Any, rule: Rule, action: str) -> None:
        await ctx.rctx.emit_event("reply_quality_rejected", {
            "node_id": ctx.node.id, "task_id": ctx.rctx.task_id, "label": rule.label, "action": action,
        })
