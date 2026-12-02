"""knowledge_inject 关键词别名表来自 config/knowledge_aliases.yaml（私有）或其 .example 模板。"""

import os
from pathlib import Path

from engine.builtin.knowledge_inject import (
    KeywordAliases,
    compile_keyword,
    is_valid_keyword,
    load_keyword_aliases,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write(root: Path, name: str, text: str) -> Path:
    path = root / "config" / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def test_missing_config_means_no_aliases(tmp_path: Path):
    aliases = load_keyword_aliases(tmp_path)
    assert aliases == KeywordAliases()
    assert compile_keyword("example-proxy", aliases) == "example-proxy"


def test_template_used_when_private_file_missing(tmp_path: Path):
    _write(tmp_path, "knowledge_aliases.example.yaml", "groups:\n  demo: [示例项目, exproj]\n")
    aliases = load_keyword_aliases(tmp_path)
    assert aliases.group_of("EXPROJ") == "demo"
    pattern = compile_keyword("示例项目", aliases)
    assert pattern.search("最近 exproj 又更新了")
    assert not pattern.search("exprojx")  # 纯字母数字叫法按词边界匹配


def test_private_file_overrides_template_and_reloads_on_change(tmp_path: Path):
    _write(tmp_path, "knowledge_aliases.example.yaml", "groups:\n  demo: [示例项目]\n")
    private = _write(tmp_path, "knowledge_aliases.yaml", "groups:\n  net: [io, example-net]\ncorroborate: [网关]\n")
    aliases = load_keyword_aliases(tmp_path)
    assert aliases.group_of("示例项目") is None
    assert is_valid_keyword("io", aliases)  # 组里的叫法绕过泛词表
    assert aliases.corroborate == ("网关",)

    private.write_text("groups:\n  net: [example-net]\n", encoding="utf-8")
    stat = private.stat()
    os.utime(private, ns=(stat.st_atime_ns, stat.st_mtime_ns + 1_000_000_000))
    assert not is_valid_keyword("io", load_keyword_aliases(tmp_path))


def test_parse_ignores_malformed_sections():
    aliases = KeywordAliases.parse({"groups": ["not-a-dict"], "corroborate": "not-a-list"})
    assert aliases == KeywordAliases()
    aliases = KeywordAliases.parse({"groups": {"empty": [], "ok": [" A ", ""]}})
    assert list(aliases.patterns) == ["ok"] and aliases.group_of("a") == "ok"


def test_repo_template_parses():
    aliases = KeywordAliases.parse(
        __import__("yaml").safe_load((REPO_ROOT / "config" / "knowledge_aliases.example.yaml").read_text(encoding="utf-8"))
    )
    assert aliases.patterns and aliases.corroborate
