from __future__ import annotations

import os
import threading
import time

import pytest
import yaml

import clonoth_fs
from clonoth_fs import atomic_write_json, atomic_write_text, atomic_write_yaml, remove_file

posix_only = pytest.mark.skipif(not clonoth_fs.posix_modes(), reason="POSIX file modes")


def _leftovers(directory):
    return sorted(p.name for p in directory.iterdir() if p.name.endswith(".tmp"))


def test_writes_content_and_creates_parents(tmp_path):
    target = tmp_path / "a" / "b" / "state.yaml"
    atomic_write_yaml(target, {"z": 1, "名称": "值"})
    assert yaml.safe_load(target.read_text(encoding="utf-8")) == {"z": 1, "名称": "值"}
    assert target.read_text(encoding="utf-8").startswith("z: 1")  # sort_keys=False
    atomic_write_json(target.with_suffix(".json"), {"k": "中"}, indent=2)
    assert target.with_suffix(".json").read_text(encoding="utf-8") == '{\n  "k": "中"\n}'
    atomic_write_text(target, "x\ny\n")
    assert target.read_bytes() == b"x\ny\n"
    assert _leftovers(target.parent) == []


@posix_only
def test_keeps_existing_mode_and_secret_mode(tmp_path):
    target = tmp_path / "state.json"
    target.write_text("{}", encoding="utf-8")
    os.chmod(target, 0o640)
    atomic_write_json(target, {"a": 1})
    assert target.stat().st_mode & 0o777 == 0o640
    secret = tmp_path / ".token"
    atomic_write_text(secret, "t", secret=True)
    assert secret.stat().st_mode & 0o777 == 0o600
    # 旧的宽权限密钥文件在下次写入时收紧
    os.chmod(secret, 0o644)
    atomic_write_yaml(secret, {"k": 1}, secret=True)
    assert secret.stat().st_mode & 0o777 == 0o600


@posix_only
def test_private_dir_is_owner_only(tmp_path):
    target = tmp_path / "data" / "_x_backup_1"
    assert clonoth_fs.private_dir(target) == target
    assert target.stat().st_mode & 0o777 == 0o700
    os.chmod(target, 0o755)
    clonoth_fs.private_dir(target)
    assert target.stat().st_mode & 0o777 == 0o700


def test_failed_replace_keeps_original_and_removes_temp(tmp_path, monkeypatch):
    target = tmp_path / "state.yaml"
    target.write_text("old: 1\n", encoding="utf-8")

    def boom(src, dst):
        raise OSError("disk gone")

    monkeypatch.setattr(clonoth_fs.os, "replace", boom)
    with pytest.raises(OSError):
        atomic_write_yaml(target, {"new": 2})
    assert target.read_text(encoding="utf-8") == "old: 1\n"
    assert _leftovers(tmp_path) == []


def test_fsyncs_file(tmp_path, monkeypatch):
    calls = []
    real = os.fsync
    monkeypatch.setattr(clonoth_fs.os, "fsync", lambda fd: (calls.append(fd), real(fd)))
    atomic_write_text(tmp_path / "f.txt", "x")
    assert len(calls) == 1


def test_concurrent_writers_leave_one_complete_version(tmp_path, monkeypatch):
    # Windows refuses os.replace onto a file another replace holds (WinError 5);
    # retry only here, production targets Linux.
    real_replace = os.replace

    def replace(src, dst):
        for _ in range(200):
            try:
                return real_replace(src, dst)
            except PermissionError:
                time.sleep(0.005)
        return real_replace(src, dst)

    monkeypatch.setattr(clonoth_fs.os, "replace", replace)
    target = tmp_path / "state.txt"
    payloads = ["a" * 200_000, "b" * 200_000]
    errors = []

    def worker(text):
        try:
            for _ in range(20):
                atomic_write_text(target, text)
        except Exception as exc:  # pragma: no cover - reported below
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(t,)) for t in payloads]
    for t in threads:
        t.start()
    for t in threads:
        t.join()
    assert errors == []
    assert target.read_text(encoding="utf-8") in payloads
    assert _leftovers(tmp_path) == []


def test_remove_file(tmp_path):
    target = tmp_path / "x.yaml"
    target.write_text("a: 1", encoding="utf-8")
    assert remove_file(target) is True
    assert remove_file(target) is False


@posix_only
def test_config_store_writes_config_as_secret(tmp_path):
    from supervisor.config_store import ConfigStore

    ConfigStore(path=tmp_path / "data" / "config.yaml")
    assert (tmp_path / "data" / "config.yaml").stat().st_mode & 0o777 == 0o600
