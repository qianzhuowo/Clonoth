"""Core supervisor routers.

create_app() includes CORE_ROUTERS in this order, then mounts static files and
finally lets the plugin routes face attach (plugins never include routers
themselves). Order only matters for routes that can match the same request;
tests/test_supervisor_route_table.py pins those pairs.
"""
from __future__ import annotations

from . import (
    admin,
    admin_config,
    approvals,
    attachments,
    audio,
    auth,
    channels,
    config,
    engine_protocol,
    events,
    health,
    inbound,
    monitor,
    plugins,
    prompts,
    remote,
    session_controls,
    sessions,
    tasks,
    usage,
    workspace,
)

CORE_ROUTERS = (
    health.router,
    usage.router,
    auth.router,
    plugins.router,
    config.router,
    channels.router,
    workspace.router,
    approvals.router,
    admin.router,
    attachments.router,
    inbound.router,
    engine_protocol.router,
    audio.router,
    tasks.router,
    remote.router,
    events.router,
    sessions.router,
    session_controls.router,
    monitor.router,
    admin_config.router,
    prompts.router,
)
