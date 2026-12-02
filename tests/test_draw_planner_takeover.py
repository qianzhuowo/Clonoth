"""draw.novelai_planner 被 DrawAgentEntry 接管：引擎为该节点拼好的 messages 不进入任何规划请求，
同一钩子点上排在它后面的钩子也不再执行。规划请求只由 planner.assembly 组装。"""
from __future__ import annotations

import asyncio
from pathlib import Path

from engine.hooks.registry import HookRegistry
from engine.protocol import ACTION_FINISH
from plugins.draw.agent.entry import DrawAgentEntry

from tests.test_draw_agent_entry import _draw_target  # noqa: F401  autouse：注册 draw.planner target
from tests.test_draw_agent_entry import FakeHttp, FakeProvider, _ctx, _plan_response, _workspace

SENTINEL = "ENGINE-ASSEMBLED-SENTINEL"


class _Later:
    name = "test.later"
    priority = 1

    def __init__(self) -> None:
        self.calls = 0

    async def handle(self, ctx):
        self.calls += 1
        return None


def test_planner_requests_ignore_engine_messages_and_later_hooks(tmp_path: Path, monkeypatch):
    root = _workspace(tmp_path, monkeypatch)
    provider = FakeProvider([_plan_response()])
    ctx = _ctx(root, provider, FakeHttp())
    # 引擎拼装结果（节点 prompt、static/dynamic section 等）都在 ctx.messages 里
    ctx.messages[:] = [{"role": "system", "content": SENTINEL}, {"role": "user", "content": SENTINEL}]
    later = _Later()
    hooks = HookRegistry()
    hooks.register("before_prompt_build", DrawAgentEntry(registry=None))
    hooks.register("before_prompt_build", later)

    result = asyncio.run(hooks.afire("before_prompt_build", ctx))

    assert result.action is not None and result.action.action == ACTION_FINISH
    assert later.calls == 0
    assert provider.requests
    for request in provider.requests:
        assert SENTINEL not in str(request["messages"])
