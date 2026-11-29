"""State files go through clonoth_fs; this scan stops raw overwrites from coming back.

Flags, in the scanned trees: ``Path.write_text``, ``os.replace`` / ``os.rename``,
``tempfile.mkstemp`` / ``NamedTemporaryFile``, ``open(..., "w"/"wb"/"x")`` and
``json.dump`` / ``yaml.safe_dump`` into a stream. Append-only logs (``"a"``),
``write_bytes`` of uniquely named attachments and SQLite are out of scope.
"""
from __future__ import annotations

import ast
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
SCANNED = ("supervisor", "engine", "adapters", "plugins", "tools", "toolbox", "clonoth_sdk", "clonoth_channels.py")

# (relative path, kind) -> reason. Keep this list short.
ALLOWED: dict[tuple[str, str], str] = {
    # E3: agent tools edit user files in place; replace would change inode, mode and hard links.
    ("toolbox/builtins/write_file.py", "write_text"): "user file edit (E3)",
    ("toolbox/builtins/apply_diff.py", "write_text"): "user file edit (E3)",
    ("toolbox/builtins/search_in_files.py", "write_text"): "user file edit (E3)",
    ("toolbox/builtins/system.py", "write_text"): "user file edit (E3)",
    # Per-call raw tool output under a unique artifact name, read back only by the same task.
    ("engine/tool_step.py", "write_text"): "unique tool-result artifact",
    # Generated image bytes under a unique name.
    ("tools/gpt_image_2.py", "open-w"): "unique image attachment",
    # Per-request payload temp files for the NovelAI client, unique name, deleted after use.
    ("tools/drawtools/nai_generate.py", "write_text"): "unique request payload temp file",
    ("plugins/draw/backends/novelai.py", "write_text"): "unique request payload temp file",
    # Cleanup throttle timestamp; an unreadable value only triggers one extra cleanup.
    ("tools/drawtools/cleanup.py", "write_text"): "throttle marker, corruption harmless",
    # NapCat security research harness writes its own report/log outputs, not runtime state.
    ("adapters/onebot/napcat-security/run_research.py", "write_text"): "offline research report",
    ("adapters/onebot/napcat-security/verify_image.py", "write_text"): "offline research report",
    # Rotation renames append-only logs in place (events.jsonl -> .1), not an overwrite.
    ("engine/data_cleanup.py", "rename"): "log rotation",
    # Plugin enable/disable renames the entry to/from *.disabled; nothing is rewritten.
    ("supervisor/state.py", "rename"): "plugin entry enable/disable",
    # An unparsable config.yaml is moved aside to .bak once, then rewritten via clonoth_fs.
    ("supervisor/config_store.py", "replace"): "move unreadable config aside",
}

_WRITE_MODES = {"w", "wb", "w+", "wb+", "x", "xb"}


def _kinds(tree: ast.AST):
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Attribute):
            owner = func.value.id if isinstance(func.value, ast.Name) else ""
            if func.attr == "write_text":
                yield node.lineno, "write_text"
            elif func.attr in {"replace", "rename"} and owner == "os":
                yield node.lineno, "replace"
            elif func.attr == "rename" and owner != "os":
                yield node.lineno, "rename"
            elif func.attr in {"mkstemp", "NamedTemporaryFile"} and owner == "tempfile":
                yield node.lineno, "tempfile"
            elif func.attr in {"dump", "safe_dump"} and owner in {"json", "yaml"} and len(node.args) >= 2:
                yield node.lineno, "dump-stream"
            elif func.attr == "replace" and owner not in {"os", "str"} and _looks_like_path_replace(node):
                yield node.lineno, "replace"
        elif isinstance(func, ast.Name) and func.id == "open":
            mode = node.args[1] if len(node.args) >= 2 else next(
                (k.value for k in node.keywords if k.arg == "mode"), None)
            if isinstance(mode, ast.Constant) and mode.value in _WRITE_MODES:
                yield node.lineno, "open-w"


def _looks_like_path_replace(node: ast.Call) -> bool:
    # Path.replace(target) takes one argument; str.replace takes two or more.
    return len(node.args) == 1 and not node.keywords


def _files():
    for entry in SCANNED:
        path = ROOT / entry
        if path.is_file():
            yield path
        else:
            yield from (p for p in path.rglob("*.py") if "node_modules" not in p.parts)


def test_state_files_are_written_through_clonoth_fs():
    hits = []
    used = set()
    for path in _files():
        rel = path.relative_to(ROOT).as_posix()
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=rel)
        for lineno, kind in _kinds(tree):
            if (rel, kind) in ALLOWED:
                used.add((rel, kind))
                continue
            hits.append(f"{rel}:{lineno}: {kind}")
    assert not hits, "write state files with clonoth_fs.atomic_write_*:\n" + "\n".join(sorted(hits))
    assert not set(ALLOWED) - used, f"stale allow-list entries: {sorted(set(ALLOWED) - used)}"
