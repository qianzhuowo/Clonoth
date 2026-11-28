"""测试外连守卫：pytest 进程（conftest）与其 Python 子进程（sitecustomize）共用这一份实现。

只拦截 ``socket.connect``：非回环地址、以及本机正在运行的服务端口（Supervisor 8765、
OneBot 18080）一律拒绝。审计钩子进程级不可卸载，所以用模块级开关 ``_GUARD_ENABLED``
给 ``allow_network`` 测试临时放行。
"""
from __future__ import annotations

import ipaddress
import os
import socket
import sys

# main.py 的 Supervisor 默认端口、clonoth_runtime.py 的 OneBot 端口：开发机上常有真实服务在跑。
DEFAULT_FORBIDDEN_PORTS = frozenset({8765, 18080})
FORBIDDEN_PORTS_ENV = "CLONOTH_TEST_FORBIDDEN_PORTS"
# allow_network 测试置 0，让该测试启动的子进程也放行。
GUARD_ENV = "CLONOTH_TEST_NETGUARD"

_GUARD_ENABLED = True
_INSTALLED = False
_FORBIDDEN_PORTS: frozenset[int] = DEFAULT_FORBIDDEN_PORTS


def set_enabled(enabled: bool) -> None:
    global _GUARD_ENABLED
    _GUARD_ENABLED = bool(enabled)


def is_enabled() -> bool:
    return _GUARD_ENABLED


def forbidden_ports() -> frozenset[int]:
    return _FORBIDDEN_PORTS


def _parse_ports(raw: str) -> set[int]:
    ports: set[int] = set()
    for part in (raw or "").replace(";", ",").split(","):
        part = part.strip()
        if part.isdigit():
            ports.add(int(part))
    return ports


def _is_loopback(host: str) -> bool:
    if host == "localhost":
        return True
    try:
        return ipaddress.ip_address(host.split("%", 1)[0]).is_loopback
    except ValueError:
        return False


def check_address(family: int, address: object) -> None:
    """不允许的目标抛 RuntimeError（审计钩子里抛出的异常会从 connect 调用处冒出）。"""
    if family == getattr(socket, "AF_UNIX", object()):
        return
    if not isinstance(address, tuple) or len(address) < 2:
        return
    host, port = str(address[0]), address[1]
    if not _is_loopback(host):
        raise RuntimeError(f"tests must not open external connections: {host}:{port}")
    if port in _FORBIDDEN_PORTS:
        raise RuntimeError(f"tests must not connect to local service port: {host}:{port}")


def _audit(event: str, args: tuple) -> None:
    if event != "socket.connect" or not _GUARD_ENABLED:
        return
    sock, address = args
    check_address(getattr(sock, "family", None), address)


def install() -> None:
    """装钩子（幂等）。端口表与开关在安装时从环境变量读取，子进程由此继承父进程设置。"""
    global _INSTALLED, _FORBIDDEN_PORTS
    _FORBIDDEN_PORTS = frozenset(DEFAULT_FORBIDDEN_PORTS | _parse_ports(os.environ.get(FORBIDDEN_PORTS_ENV, "")))
    set_enabled(os.environ.get(GUARD_ENV, "1") != "0")
    if not _INSTALLED:
        sys.addaudithook(_audit)
        _INSTALLED = True
