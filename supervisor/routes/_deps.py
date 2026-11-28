"""Shared FastAPI dependencies for core routes: read per-app objects from app.state.

create_app() puts every runtime object on app.state once; handlers take them with
``Depends(get_state)`` etc. instead of closing over the app. HTTPConnection makes
the same dependency work for HTTP and WebSocket routes.
"""
from __future__ import annotations

from pathlib import Path

from starlette.requests import HTTPConnection

from ..config_store import ConfigStore
from ..local_onnx_tts import LocalOnnxTts
from ..process_manager import ProcessManager
from ..remote_workers import RemoteWorkerManager
from ..state import SupervisorState


def get_state(conn: HTTPConnection) -> SupervisorState:
    return conn.app.state.state


def get_workspace_root(conn: HTTPConnection) -> Path:
    return conn.app.state.state.workspace_root


def get_config_store(conn: HTTPConnection) -> ConfigStore:
    return conn.app.state.config_store


def get_remote_workers(conn: HTTPConnection) -> RemoteWorkerManager:
    return conn.app.state.remote_workers


def get_process_manager(conn: HTTPConnection) -> ProcessManager | None:
    return conn.app.state.process_manager


def get_local_tts(conn: HTTPConnection) -> LocalOnnxTts:
    return conn.app.state.local_onnx_tts
