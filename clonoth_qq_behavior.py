"""QQ interaction behaviour: the single schema of the ``qq:`` block in data/config.yaml.

Pure module (no nonebot, no supervisor imports): the supervisor's ConfigStore
validates writes with it and the OneBot adapter reads the same block with it.

``parse(raw, strict=True)`` is used for writes: unknown keys and out-of-range values
raise :class:`QQBehaviorError`. ``parse(raw)`` is used for reads: out-of-range values
are clamped, wrong types fall back to the default, unknown keys are reported through
``issues`` so the caller can log them once.
"""
from __future__ import annotations

import math
from dataclasses import dataclass, field, fields, is_dataclass
from typing import Any

GROUP_TRIGGERS = ("mention_only", "prefix", "all")
SPLIT_MODES = ("model", "paragraph", "sentence")


class QQBehaviorError(ValueError):
    def __init__(self, issues: list[str]):
        super().__init__("; ".join(issues))
        self.issues = list(issues)


# Per-field limits: (min, max) for numbers, max length for strings.
_LIMITS: dict[str, Any] = {
    "debounce.private_seconds": (0.0, 30.0),
    "chunk_chars": (500, 10000),
    "pacing.chars_per_second": (0.0, 100.0),
    "pacing.min_gap_seconds": (0.0, 10.0),
    "pacing.max_gap_seconds": (0.0, 30.0),
    "pacing.max_total_seconds": (0.0, 120.0),
    "forward.char_threshold": (1, 100000),
    "forward.segment_threshold": (1, 100),
    "forward.image_threshold": (0, 16),
    "forward.nickname": 32,
    "receipt.processing_emoji": 10,
    "receipt.done_emoji": 10,
    "receipt.failed_emoji": 10,
    "auto_like_times": (0, 20),
    "notices.task_failed": 500,
    "notices.dead_letter": 500,
    "notices.search_first": 500,
    "notices.search_still": 500,
    "notices.search_interval_seconds": (1.0, 600.0),
    "notices.search_max": (0, 20),
}
_EMOJI_FIELDS = {"receipt.processing_emoji", "receipt.done_emoji", "receipt.failed_emoji"}


@dataclass(frozen=True)
class Debounce:
    private_seconds: float = 0.0  # 0 = private messages are not merged


@dataclass(frozen=True)
class Pacing:
    chars_per_second: float = 0.0  # 0 = no typing simulation, fixed min_gap
    min_gap_seconds: float = 0.5
    max_gap_seconds: float = 4.0
    max_total_seconds: float = 15.0


@dataclass(frozen=True)
class Forward:
    enabled: bool = True
    char_threshold: int = 1500  # visible chars above this -> whole reply as one forward
    segment_threshold: int = 6  # planned units above this -> forward
    image_threshold: int = 0  # images >= this (and >= 2) -> one forward; 0 = off
    nickname: str = ""  # empty = the bot's own nickname


@dataclass(frozen=True)
class Receipt:
    reactions: bool = True  # master switch, also for model [REACT:]
    processing_emoji: str = "281"
    done_emoji: str = ""  # empty = only remove "processing"
    failed_emoji: str = ""  # empty = only remove "processing" (text notice is still sent)


@dataclass(frozen=True)
class VoiceReply:
    enabled: bool = False  # off until a TTS backend is configured; off = no <tts> hint to the model
    on_voice_input: bool = True  # voice input -> reply by voice
    auto_on_text: bool = True  # text input -> model may mark <tts> segments
    private: bool = True
    group: bool = True


@dataclass(frozen=True)
class Notices:
    task_failed: str = "出错了，这次没能回复，请稍后再试。"
    dead_letter: str = "刚才的回复 QQ 侧没有确认送达。如果你没收到，发送 /重发 可重新投递（若其实已送达会重复一条）。"
    search_first: str = "已收到联网搜索请求，正在检索网页资料，可能需要几秒钟……"
    search_still: str = "还在联网搜索中，我会拿到结果后马上整理回复。"
    search_interval_seconds: float = 20.0
    search_max: int = 3


@dataclass(frozen=True)
class QQBehavior:
    group_trigger: str = "mention_only"
    trigger_prefixes: tuple[str, ...] = ("!", "！", "/", "，/")
    preempt: bool = False  # group: a member's new message joins their unanswered task; private always joins
    quote_trigger: bool = True  # first reply message quotes (and in groups @) the trigger
    debounce: Debounce = field(default_factory=Debounce)
    split: str = "model"  # model = only [SPLIT]; paragraph = also blank lines; sentence = unformatted text by sentence
    chunk_chars: int = 4300  # one QQ message; longer units are chunked, never truncated
    pacing: Pacing = field(default_factory=Pacing)
    forward: Forward = field(default_factory=Forward)
    receipt: Receipt = field(default_factory=Receipt)
    strip_markdown_asterisk: bool = True
    strip_markdown_underscore: bool = False
    auto_like_times: int = 0  # 0 = off
    voice_reply: VoiceReply = field(default_factory=VoiceReply)
    notices: Notices = field(default_factory=Notices)


class _Parser:
    def __init__(self) -> None:
        self.issues: list[str] = []

    def issue(self, text: str) -> None:
        self.issues.append(text)

    def build(self, cls: type, raw: Any, prefix: str) -> Any:
        default = cls()
        if raw is None:
            return default
        if not isinstance(raw, dict):
            self.issue(f"{prefix or 'qq'}: expected a mapping")
            return default
        names = {f.name for f in fields(cls)}
        for key in raw:
            if key not in names:
                self.issue(f"{prefix}{key}: unknown key")
        values: dict[str, Any] = {}
        for f in fields(cls):
            if f.name not in raw:
                continue
            path = f"{prefix}{f.name}"
            current = getattr(default, f.name)
            if is_dataclass(current):
                values[f.name] = self.build(type(current), raw[f.name], path + ".")
            else:
                values[f.name] = self.scalar(path, raw[f.name], current)
        return cls(**values)

    def scalar(self, path: str, value: Any, default: Any) -> Any:
        if isinstance(default, bool):
            if isinstance(value, bool):
                return value
            self.issue(f"{path}: expected true/false")
            return default
        if isinstance(default, (int, float)):
            return self.number(path, value, default)
        if isinstance(default, tuple):
            return self.prefixes(path, value, default)
        return self.text(path, value, default)

    def number(self, path: str, value: Any, default: int | float) -> int | float:
        if isinstance(value, bool) or not isinstance(value, (int, float)) or not math.isfinite(value):
            self.issue(f"{path}: expected a number")
            return default
        if isinstance(default, int) and value != int(value):
            self.issue(f"{path}: expected an integer")
            return default
        low, high = _LIMITS[path]
        if not low <= value <= high:
            self.issue(f"{path}: must be between {low} and {high}")
            value = min(max(value, low), high)
        return type(default)(value)

    def text(self, path: str, value: Any, default: str) -> str:
        if not isinstance(value, (str, int)) or isinstance(value, bool):
            self.issue(f"{path}: expected a string")
            return default
        value = str(value).strip()
        if path == "group_trigger" and value not in GROUP_TRIGGERS:
            self.issue(f"{path}: must be one of {', '.join(GROUP_TRIGGERS)}")
            return default
        if path == "split" and value not in SPLIT_MODES:
            self.issue(f"{path}: must be one of {', '.join(SPLIT_MODES)}")
            return default
        if path in _EMOJI_FIELDS and value and not value.isdigit():
            self.issue(f"{path}: must be a QQ emoji id (digits) or empty")
            return default
        limit = _LIMITS.get(path)
        if path.startswith("notices.") and not value:
            self.issue(f"{path}: must not be empty")
            return default
        if limit is not None and len(value) > limit:
            self.issue(f"{path}: at most {limit} characters")
            value = value[:limit]
        return value

    def prefixes(self, path: str, value: Any, default: tuple[str, ...]) -> tuple[str, ...]:
        if not isinstance(value, (list, tuple)) or not all(isinstance(v, str) for v in value):
            self.issue(f"{path}: expected a list of strings")
            return default
        items = tuple(dict.fromkeys(v.strip() for v in value if v.strip()))
        if len(items) > 10 or any(len(v) > 8 for v in items):
            self.issue(f"{path}: at most 10 prefixes of at most 8 characters")
            items = tuple(v[:8] for v in items[:10])
        return items


def _check(cfg: QQBehavior, parser: _Parser) -> QQBehavior:
    pacing = cfg.pacing
    if pacing.max_gap_seconds < pacing.min_gap_seconds:
        parser.issue("pacing.max_gap_seconds: must not be below pacing.min_gap_seconds")
        cfg = _replace(cfg, pacing=Pacing(**{**_as_dict(pacing), "max_gap_seconds": pacing.min_gap_seconds}))
    if cfg.forward.image_threshold == 1:
        parser.issue("forward.image_threshold: 0 (off) or at least 2")
        cfg = _replace(cfg, forward=Forward(**{**_as_dict(cfg.forward), "image_threshold": 2}))
    return cfg


def _as_dict(obj: Any) -> dict[str, Any]:
    return {f.name: getattr(obj, f.name) for f in fields(obj)}


def _replace(cfg: QQBehavior, **changes: Any) -> QQBehavior:
    return QQBehavior(**{**_as_dict(cfg), **changes})


def parse(raw: Any, *, strict: bool = False, issues: list[str] | None = None) -> QQBehavior:
    """Build a QQBehavior from the raw ``qq:`` mapping (None = all defaults)."""
    parser = _Parser()
    cfg = _check(parser.build(QQBehavior, raw, ""), parser)
    if strict and parser.issues:
        raise QQBehaviorError(parser.issues)
    if issues is not None:
        issues.extend(parser.issues)
    return cfg


def dump(cfg: QQBehavior) -> dict[str, Any]:
    """Plain YAML/JSON mapping; ``parse(dump(cfg)) == cfg``."""
    out: dict[str, Any] = {}
    for f in fields(cfg):
        value = getattr(cfg, f.name)
        if is_dataclass(value):
            out[f.name] = dump(value)  # type: ignore[arg-type]
        elif isinstance(value, tuple):
            out[f.name] = list(value)
        else:
            out[f.name] = value
    return out


def merge(base: dict[str, Any], patch: dict[str, Any]) -> dict[str, Any]:
    """Deep-merge a partial update into a dumped mapping (lists and scalars replace)."""
    out = dict(base)
    for key, value in patch.items():
        if isinstance(value, dict) and isinstance(out.get(key), dict):
            out[key] = merge(out[key], value)
        else:
            out[key] = value
    return out
