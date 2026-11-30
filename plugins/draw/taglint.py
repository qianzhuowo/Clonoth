"""NovelAI 提示词自动整理（tag 体检）：提交出图前只做确定性修正，并把每处修正写成 findings。

开关：settings.yaml 的 ``generation.taglint_enabled``（绘图面板 → API 配置 → 提示词自动整理），默认关闭。
关闭时 ``active_rules`` 返回 None，compile_task 不调用本模块，提示词逐字节不变、没有 findings。

开启后的机制（不需要配置）：
- 权重语法 ``n::tags::`` 不合法时只报告，不改；
- 同一段提示词里重复的 tag 只留第一个（带权重 / 括号语法的 tag 不参与，原样保留）；
数据（tools/drawtools/taglint.yaml，缺失时用 taglint.example.yaml，定位规则见 paths.py）：
- ``drop_cjk``：删除含中日韩文字的 tag，默认 false（V5 已支持中日韩提示词）；
- ``exclusive_groups``：互斥组，同组只保留最先出现的那个；
- ``replacements``：替换表，值为 null 表示删除。

唯一调用方是 backends/novelai.py 的 compile_task；findings 跟着编译结果进绘图记录，从不打断出图，
也不回灌给规划模型。``lint`` / ``lint_text`` 是纯函数，``load_rules`` / ``active_rules`` 只读文件。
"""
from __future__ import annotations

import logging
import re
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Mapping

import yaml

from .paths import drawtools_file

logger = logging.getLogger(__name__)

RULES_FILE = "taglint.yaml"
MAX_GROUPS = 64
MAX_GROUP_SIZE = 32
MAX_REPLACEMENTS = 512
MAX_TAG_CHARS = 100

_CJK = re.compile(r"[\u3000-\u303f\u3040-\u30ff\u3400-\u4dbf\u4e00-\u9fff\uac00-\ud7af\uff00-\uffef]")
_WEIGHTED = re.compile(r"^-?(?:\d+(?:\.\d*)?|\.\d+)::(?!:)(.+?)::$", re.S)
_SYNTAX = re.compile(r"::|[(){}\[\]]")
_TEXT_BLOCK = re.compile(r"\bText\s*:", re.IGNORECASE)
_OPEN, _CLOSE = "({[", ")}]"


@dataclass(frozen=True)
class TagRules:
    exclusive_groups: tuple[frozenset[str], ...] = ()
    replacements: Mapping[str, str | None] = field(default_factory=dict)
    drop_cjk: bool = False


def tag_key(tag: str) -> str:
    """比较用的键：不分大小写，下划线与空格等价，连续空白合一。"""
    return re.sub(r"\s+", " ", str(tag).casefold().replace("_", " ")).strip()


def split_tags(text: Any) -> list[str]:
    """按逗号切 tag；括号内与 ``n::…::`` 权重段内的逗号不切。"""
    source = str(text or "")
    parts: list[str] = []
    buf: list[str] = []
    depth = 0
    weighted = False
    i = 0
    while i < len(source):
        if source.startswith("::", i):
            weighted = not weighted
            buf.append("::")
            i += 2
            continue
        char = source[i]
        if char in _OPEN:
            depth += 1
        elif char in _CLOSE and depth:
            depth -= 1
        elif char in ",，、" and not depth and not weighted:
            parts.append("".join(buf))
            buf = []
            i += 1
            continue
        buf.append(char)
        i += 1
    parts.append("".join(buf))
    return [p.strip() for p in parts if p.strip()]


def _finding(tag: str, rule: str, fix: str) -> dict[str, str]:
    return {"tag": tag, "rule": rule, "fix": fix}


def lint(tags: list[str], rules: TagRules) -> tuple[list[str], list[dict[str, str]]]:
    """返回 (修正后的 tag 列表, findings)。规则为空且输入干净时原样返回。"""
    kept: list[str] = []
    findings: list[dict[str, str]] = []
    seen: set[str] = set()
    taken_groups: set[int] = set()
    for raw in tags:
        tag = str(raw).strip()
        if not tag:
            continue
        if rules.drop_cjk and _CJK.search(tag):
            findings.append(_finding(tag, "cjk", "删除"))
            continue
        if _SYNTAX.search(tag):
            # 带权重 / 括号语法的 tag 是作者有意写的，只检查权重语法，不去重不替换。
            if "::" in tag and not _WEIGHTED.match(tag):
                findings.append(_finding(tag, "weight_syntax", "保留（权重语法应为 n::tags::）"))
            kept.append(tag)
            continue
        key = tag_key(tag)
        if key in rules.replacements:
            target = rules.replacements[key]
            if not target:
                findings.append(_finding(tag, "replace", "删除"))
                continue
            findings.append(_finding(tag, "replace", f"替换为 {target}"))
            tag, key = target, tag_key(target)
        if key in seen:
            findings.append(_finding(tag, "duplicate", "删除"))
            continue
        group = next((i for i, g in enumerate(rules.exclusive_groups) if key in g), None)
        if group is not None:
            if group in taken_groups:
                findings.append(_finding(tag, "exclusive", "删除（同组已保留更早的 tag）"))
                continue
            taken_groups.add(group)
        seen.add(key)
        kept.append(tag)
    return kept, findings


def lint_text(text: Any, rules: TagRules) -> tuple[str, list[dict[str, str]]]:
    """对一段逗号分隔的提示词做体检；V5 的 ``Text:`` 段是画面文字，原样留在最后。"""
    source = str(text or "")
    match = _TEXT_BLOCK.search(source)
    body = source if match is None else source[:match.start()]
    tags = split_tags(body)
    fixed, findings = lint(tags, rules)
    if not findings:
        return source, []
    joined = ", ".join(fixed)
    if match is None:
        return joined, findings
    tail = source[match.start():].lstrip()
    return (f"{joined}\n{tail}" if joined else tail), findings


def parse_rules(data: Any) -> TagRules:
    """YAML 数据 → TagRules；结构不对抛 ValueError。超出上限的部分截断。"""
    if data is None:
        return TagRules()
    if not isinstance(data, Mapping):
        raise ValueError("taglint 规则应为映射")
    groups_raw = data.get("exclusive_groups") or []
    repl_raw = data.get("replacements") or {}
    if not isinstance(groups_raw, list) or not isinstance(repl_raw, Mapping):
        raise ValueError("exclusive_groups 应为列表，replacements 应为映射")
    drop_cjk = data.get("drop_cjk", False)
    if not isinstance(drop_cjk, bool):
        raise ValueError("drop_cjk 应为 true / false")
    groups: list[frozenset[str]] = []
    for group in groups_raw[:MAX_GROUPS]:
        if not isinstance(group, list):
            raise ValueError("exclusive_groups 的每一项应为 tag 列表")
        keys = frozenset(tag_key(t) for t in group[:MAX_GROUP_SIZE] if str(t or "").strip() and len(str(t)) <= MAX_TAG_CHARS)
        if len(keys) >= 2:
            groups.append(keys)
    replacements: dict[str, str | None] = {}
    for src, dst in list(repl_raw.items())[:MAX_REPLACEMENTS]:
        key = tag_key(src)
        if not key or len(key) > MAX_TAG_CHARS:
            continue
        target = str(dst).strip() if dst is not None else ""
        replacements[key] = target[:MAX_TAG_CHARS] or None
    return TagRules(exclusive_groups=tuple(groups), replacements=replacements, drop_cjk=drop_cjk)


def load_rules(workspace_root: Path | str) -> TagRules:
    """读用户规则（私有文件优先，模板兜底）；文件坏了只告警并用空规则（机制仍然生效）。"""
    path = drawtools_file(workspace_root, RULES_FILE)
    if path is None:
        return TagRules()
    try:
        return parse_rules(yaml.safe_load(path.read_text(encoding="utf-8")))
    except (OSError, ValueError, yaml.YAMLError) as exc:
        logger.warning("draw taglint: 规则文件 %s 无效，只做内置检查：%s", path, exc)
        return TagRules()


def enabled(settings: Mapping[str, Any]) -> bool:
    """开关的唯一来源：settings.yaml 的 generation.taglint_enabled（默认 false）。"""
    generation = settings.get("generation") if isinstance(settings.get("generation"), Mapping) else {}
    return generation.get("taglint_enabled") is True


def active_rules(workspace_root: Path | str, settings: Mapping[str, Any]) -> TagRules | None:
    """开关打开时返回规则，关闭时返回 None（compile_task 据此完全跳过整理）。"""
    return load_rules(workspace_root) if enabled(settings) else None
