"""外连守卫自测：pytest 进程与 Python 子进程都只能连本机临时端口。"""
from __future__ import annotations

import socket
import subprocess
import sys

import pytest

import clonoth_netguard


def test_external_connect_is_rejected():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(RuntimeError, match="external connections"):
            sock.connect(("1.1.1.1", 443))


def test_forbidden_local_port_is_rejected():
    assert {8765, 18080} <= clonoth_netguard.forbidden_ports()
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        with pytest.raises(RuntimeError, match="local service port"):
            sock.connect(("127.0.0.1", 8765))


def test_loopback_ephemeral_port_is_allowed():
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as server:
        server.bind(("127.0.0.1", 0))
        server.listen(1)
        with socket.create_connection(server.getsockname(), timeout=5):
            conn, _ = server.accept()
            conn.close()


def test_subprocess_external_connect_is_rejected():
    code = (
        "import socket\n"
        "s = socket.socket()\n"
        "try:\n"
        "    s.connect(('1.1.1.1', 443))\n"
        "except RuntimeError as exc:\n"
        "    print('blocked:', exc)\n"
        "else:\n"
        "    print('connected')\n"
    )
    proc = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, timeout=30)
    assert "blocked: tests must not open external connections" in proc.stdout, proc.stdout + proc.stderr
