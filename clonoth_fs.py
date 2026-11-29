"""Atomic writes for state files: the single write/remove entry point.

Every config/state file (YAML, JSON, token, pid, cache) is written through
this module so a crash never leaves a half-written file and concurrent writers
never share a temp name. Append-only logs, SQLite, unique-name attachments and
user files edited by the agent are out of scope.

A write goes to a sibling ``.{name}.XXXX.tmp`` (same directory, same file
system), is flushed and fsynced, gets the target's existing mode (or the
process umask default for a new file), then ``os.replace`` swaps it in. The
directory is not fsynced. ``engine/data_cleanup.py`` removes ``.*.tmp`` left
behind by a killed process.
"""
from __future__ import annotations

import json
import os
import tempfile
from pathlib import Path
from typing import Any, BinaryIO

import yaml

# Read once at import: os.umask can only be queried by setting it.
_UMASK = os.umask(0o022)
os.umask(_UMASK)


def open_temp(path: Path) -> tuple[BinaryIO, Path]:
    """Create the sibling temp file for ``path``; finish with commit_temp or discard_temp."""
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(prefix=f".{path.name}.", suffix=".tmp", dir=str(path.parent))
    return os.fdopen(fd, "wb"), Path(name)


def commit_temp(handle: BinaryIO, tmp: Path, path: Path, *, mode: int | None = None) -> None:
    """Flush, fsync and close ``handle``, set the mode, replace ``path``.

    ``mode=None`` keeps the target's current mode (umask default for a new file).
    """
    handle.flush()
    os.fsync(handle.fileno())
    handle.close()
    if mode is None:
        try:
            mode = path.stat().st_mode & 0o7777
        except FileNotFoundError:
            mode = 0o666 & ~_UMASK
    os.chmod(tmp, mode)
    os.replace(tmp, path)


def discard_temp(handle: BinaryIO, tmp: Path) -> None:
    handle.close()
    tmp.unlink(missing_ok=True)


def atomic_write_text(path: str | Path, text: str, *, mode: int | None = None) -> None:
    """Write UTF-8 ``text`` (newlines untranslated) atomically; creates parent dirs.

    ``mode`` is for secrets (e.g. ``0o600``): the file never exists with a wider mode.
    """
    path = Path(path)
    handle, tmp = open_temp(path)
    try:
        handle.write(text.encode("utf-8"))
        commit_temp(handle, tmp, path, mode=mode)
    except BaseException:
        discard_temp(handle, tmp)
        raise


def atomic_write_json(path: str | Path, obj: Any, *, indent: int | None = None) -> None:
    atomic_write_text(path, json.dumps(obj, ensure_ascii=False, indent=indent))


def atomic_write_yaml(path: str | Path, obj: Any) -> None:
    atomic_write_text(path, yaml.safe_dump(obj, sort_keys=False, allow_unicode=True))


def remove_file(path: str | Path) -> bool:
    """Delete a state file; returns whether it existed."""
    try:
        Path(path).unlink()
    except FileNotFoundError:
        return False
    return True
