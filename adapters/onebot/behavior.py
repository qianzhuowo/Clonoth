"""QQ behaviour as seen by the adapter: the ``qq:`` block of data/config.yaml.

``current()`` is taken once per inbound message and once at the start of each reply,
and passed down as an immutable value; nothing here rewrites module globals. The file
is re-parsed only when its (mtime_ns, size) changes. A broken file keeps the last good
value (defaults on first read) and is logged once per broken version.
"""
from __future__ import annotations

import logging
import os
from pathlib import Path
from typing import Mapping

import yaml

from clonoth_qq_behavior import QQBehavior, parse

from .config import CLONOTH_WORKSPACE

logger = logging.getLogger("nonebot.plugin.clonoth_agent")

CONFIG_PATH = Path(CLONOTH_WORKSPACE) / "data" / "config.yaml"

# Environment variables that used to control QQ behaviour; no longer read.
OBSOLETE_ENV = (
    "ONEBOT_GROUP_TRIGGER", "ONEBOT_TRIGGER_PREFIXES", "ONEBOT_QQ_MESSAGE_LIMIT",
    "ONEBOT_ENABLE_IMAGE_FORWARD_MERGE", "ONEBOT_IMAGE_FORWARD_MERGE_THRESHOLD",
    "ONEBOT_IMAGE_FORWARD_MERGE_NICKNAME", "ONEBOT_STRIP_MARKDOWN_ASTERISK_STYLES",
    "ONEBOT_STRIP_MARKDOWN_UNDERSCORE_STYLES", "ONEBOT_ENABLE_REACTIONS", "ONEBOT_REPLY_TO_TRIGGER",
    "ONEBOT_ENABLE_PREEMPT",
    "ONEBOT_ENABLE_AUTO_LIKE", "ONEBOT_AUTO_LIKE_TIMES", "ONEBOT_SEARCH_PROGRESS_MAX_STILL_NOTICES",
    # QQ 排队已由私聊防抖（qq.debounce.private_seconds）取代
    "ONEBOT_ENABLE_QQ_QUEUE", "ONEBOT_QQ_QUEUE_INTERVAL", "ONEBOT_QQ_QUEUE_REPLY_TIMEOUT",
    "ONEBOT_QQ_QUEUE_WORKERS", "ONEBOT_QQ_QUEUE_WAIT_FOR_REPLY",
    # 语音回复开关已迁入 qq.voice_reply
    "CLONOTH_ONEBOT_VOICE_REPLY", "CLONOTH_ONEBOT_VOICE_REPLY_ON_VOICE_INPUT",
    "CLONOTH_ONEBOT_VOICE_REPLY_AUTO_ON_TEXT", "CLONOTH_ONEBOT_VOICE_REPLY_PRIVATE",
    "CLONOTH_ONEBOT_VOICE_REPLY_GROUP",
)


class _Cache:
    stamp: tuple[int, int] | None = None
    value: QQBehavior = QQBehavior()
    warned: tuple[int, int] | None = None


_cache = _Cache()


def current() -> QQBehavior:
    try:
        st = os.stat(CONFIG_PATH)
        stamp: tuple[int, int] | None = (st.st_mtime_ns, st.st_size)
    except FileNotFoundError:
        stamp = None
    if stamp == _cache.stamp:
        return _cache.value
    if stamp is None:
        _cache.stamp, _cache.value = None, QQBehavior()
        return _cache.value
    issues: list[str] = []
    try:
        data = yaml.safe_load(CONFIG_PATH.read_text(encoding="utf-8"))
        block = data.get("qq") if isinstance(data, dict) else None
        value = parse(block, issues=issues)
    except Exception as exc:  # unreadable YAML: keep the last good value
        if _cache.warned != stamp:
            _cache.warned = stamp
            logger.warning("qq behaviour: %s unreadable, keeping previous values: %s", CONFIG_PATH, exc)
        _cache.stamp = stamp
        return _cache.value
    if issues and _cache.warned != stamp:
        _cache.warned = stamp
        logger.warning("qq behaviour: data/config.yaml qq.* adjusted: %s", "; ".join(issues))
    _cache.stamp, _cache.value = stamp, value
    return value


def warn_obsolete_env(environ: Mapping[str, str] = os.environ) -> list[str]:
    """Log once at startup for old behaviour variables still present in the environment."""
    found = [name for name in OBSOLETE_ENV if str(environ.get(name) or "").strip()]
    if found:
        logger.warning(
            "QQ 行为环境变量已不再读取，已迁移到 data/config.yaml 的 qq.*；请在网页「设置 → QQ」设置后从 .env 删除：%s",
            ", ".join(found),
        )
    return found
