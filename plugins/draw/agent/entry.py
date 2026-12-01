"""绘图 agent 入口：before_prompt_build 钩子接管 draw.novelai_planner。

流程：装配材料（已录入角色 / 绘图请求）→ 按布局组装规划消息链 →
PlannerRuntime 跑模型直到拿到合法的 submit_scene_plan → 逐张编译 NovelAI 请求并生成 →
每张完成即经 Supervisor 直发给用户（async_tool_result 快通道）→ 返回 finish。
引擎常规循环不再参与：provider 只由运行时调用，历史由这里影子写入 ConversationStore。
"""
from __future__ import annotations

import asyncio
import json
import logging
import re
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Mapping, Sequence
from uuid import uuid4

from engine.conversation_store import Message, MessageType
from engine.hooks import HookResult
from engine.prompt_segments import whole
from engine.protocol import ACTION_FINISH, TaskAction

from ..backends import novelai
from ..planner.assembly import build_planner_messages
from ..planner.contract import (
    SUBMIT_SCENE_PLAN_TOOL_NAME,
    ScenePlannerError,
    build_tool_protocol_retry_correction,
    parse_submitted_scene_plan,
)
from ..planner.frame import build_character_info
from . import llm
from .config import PlannerConfig, iter_presets, load_planner_config
from .protocol import create_tool_protocol
from .runtime import PlannerRequest, PlannerResult, PlannerRuntime
from .texts import builtin_texts, planner_limits
from .texts import submit_tool as build_submit_tool

logger = logging.getLogger(__name__)

TARGET_NODE_ID = "draw.novelai_planner"
HOOK_NAME = "draw.agent_entry"
# 高于其他 before_prompt_build 钩子：接管后返回 finish，后续钩子与引擎循环都不再执行。
HOOK_PRIORITY = 900
MAX_PRESENT_CHARACTERS = 8
# 匹配角色时回看的历史条数（覆盖“再画一张她”这类指代）
_SCAN_HISTORY_DEPTH = 4
SEND_TOOL_NAME = "nai_generate"
# 改图工具：规划模型调用成功即算本次产出（不再走 submit_scene_plan）。
EDIT_TOOL_NAME = "nai_edit"
_EDIT_SOURCE_SUFFIXES = (".png", ".jpg", ".jpeg", ".webp")
# 重试前的等待；测试里替换成不等待的版本。
_sleep = asyncio.sleep


def _finish(node_id: str, text: str, attachments: list[dict[str, Any]] | None = None,
            delivered: int = 0) -> HookResult:
    result: dict[str, Any] = {"text": text}
    if attachments:
        result["attachments"] = attachments
    if delivered:
        # 已经直发给用户的图片数；Supervisor 据此告诉调用方模型图片已送达。
        result["attachments_delivered"] = delivered
    return HookResult(action=TaskAction(action=ACTION_FINISH, node_id=node_id, result=result))


def _source_images(attachments: Any) -> list[str]:
    """本次任务带来的图片附件路径（委派的 attachment_paths 或用户消息里的图），供 nai_edit 作输入。"""
    out: list[str] = []
    for item in attachments or []:
        if not isinstance(item, Mapping) or str(item.get("type") or "") == "file":
            continue
        path = str(item.get("path") or "").strip()
        if path.lower().endswith(_EDIT_SOURCE_SUFFIXES) and path not in out:
            out.append(path)
    return out


def _text_of(content: Any) -> str:
    if isinstance(content, list):
        return " ".join(str(c.get("text", "")) for c in content if isinstance(c, dict) and c.get("type", "text") == "text")
    return str(content or "")


def _norm(text: Any) -> str:
    return re.sub(r"\s+", " ", str(text or "").strip().lower())


def _character_keywords(ch: Mapping[str, Any]) -> list[str]:
    keys: list[str] = []
    for key in ("name", "danbooru"):
        value = str(ch.get(key) or "").strip()
        if value:
            keys.append(value)
            keys.append(value.replace("_", " "))
    aliases = ch.get("aliases") if isinstance(ch.get("aliases"), list) else []
    keys.extend(str(a).strip() for a in aliases if str(a).strip())
    return list(dict.fromkeys(keys))


def _matches(query_norm: str, ch: Mapping[str, Any]) -> bool:
    return any(k and k in query_norm for k in (_norm(key) for key in _character_keywords(ch)))


def _build_scan_text(instruction: str, history: Any) -> str:
    parts: list[str] = [str(instruction or "")]
    if isinstance(history, list):
        for msg in history[-_SCAN_HISTORY_DEPTH:]:
            if isinstance(msg, dict):
                parts.append(_text_of(msg.get("content")) if isinstance(msg.get("content"), list)
                             else str(msg.get("content") or ""))
    return " ".join(parts)


def match_present_characters(characters: list[dict[str, Any]], instruction: str, history: Any) -> list[dict[str, Any]]:
    scan = _norm(_build_scan_text(instruction, history))
    if not scan:
        return []
    matched = [c for c in characters if _matches(scan, c)]
    return matched[:MAX_PRESENT_CHARACTERS]


def _api_tool_calls(calls: Any) -> list[dict[str, Any]]:
    out: list[dict[str, Any]] = []
    for call in calls or []:
        if not isinstance(call, Mapping):
            continue
        args = call.get("arguments")
        out.append({"id": str(call.get("id") or ""), "type": "function", "function": {
            "name": str(call.get("name") or ""),
            "arguments": args if isinstance(args, str) else json.dumps(args or {}, ensure_ascii=False),
        }})
    return out


class DrawAgentEntry:
    """before_prompt_build：draw.novelai_planner 的独立规划与生图 agent。"""

    name = HOOK_NAME
    priority = HOOK_PRIORITY

    def __init__(self, registry: Any = None) -> None:
        self.registry = registry

    # ---- history ----

    def _shadow_write(self, rctx: Any, node_id: str, message: Mapping[str, Any], message_type: str) -> None:
        store = getattr(rctx, "conversation_store", None)
        if store is None:
            return
        try:
            msg = Message(
                id=str(uuid4()), role=str(message.get("role") or "user"),
                content=message.get("content") if isinstance(message.get("content"), (str, list)) else str(message.get("content") or ""),
                message_type=message_type, created_at=datetime.now(timezone.utc).isoformat(),
                meta={"draw_agent": True},
                response_info=dict(getattr(rctx, "response_info", {}) or {}) if message.get("role") == "assistant" else {},
                source_node_id=node_id, source_task_id=str(getattr(rctx, "task_id", "") or ""),
                tool_calls=_api_tool_calls(message.get("tool_calls")),
                tool_call_id=str(message.get("tool_call_id") or ""), name=str(message.get("name") or ""),
            )
            store.append(getattr(rctx, "child_session_id", "") or rctx.session_id, msg)
            if not getattr(rctx, "first_shadow_message_id", ""):
                rctx.first_shadow_message_id = msg.id
            rctx.last_shadow_message_id = msg.id
        except Exception:  # noqa: BLE001
            logger.debug("draw agent: 影子写入失败", exc_info=True)

    def _on_message(self, rctx: Any, node_id: str, message: dict[str, Any]) -> None:
        role = message.get("role")
        if role == "assistant":
            self._shadow_write(rctx, node_id, message, MessageType.ASSISTANT)
        elif role == "tool":
            self._shadow_write(rctx, node_id, message, MessageType.TOOL_RESULT)
        elif role == "user":
            self._shadow_write(rctx, node_id, message, MessageType.USER_INPUT)

    # ---- tools ----

    def _custom_tools(self, node: Any, workspace_root: Path) -> list[dict[str, Any]]:
        """节点声明的自定义工具（OpenAI 格式）：与引擎常规循环同一处组装，allow/deny 与 tool_visibility 门控都生效。"""
        if self.registry is None:
            return []
        from engine.inference.pseudo_tools import node_full_tools

        return [t for t in node_full_tools(self.registry, node, workspace_root)
                if t["function"]["name"] != SUBMIT_SCENE_PLAN_TOOL_NAME]

    def _tool_executor(self, rctx: Any, node_id: str):
        registry = self.registry

        async def execute(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
            if registry is None:
                return {"ok": False, "error": "tool registry unavailable"}
            from toolbox.context import ToolContext
            tool_ctx = ToolContext(
                supervisor_url=rctx.supervisor_url, session_id=rctx.session_id, run_id=rctx.task_id,
                worker_id=rctx.worker_id, workspace_root=rctx.workspace_root, http=rctx.http, registry=registry,
                task_id=rctx.task_id, session_generation=rctx.session_generation,
                parent_session_id=rctx.parent_session_id, node_id=node_id,
            )
            return await registry.execute(name=name, arguments=arguments, ctx=tool_ctx)

        return execute

    # ---- delivery ----

    @staticmethod
    def _delivery_session_id(rctx: Any) -> str:
        """图片直发的目标会话。

        被其他节点委派（dispatch_to）时，本节点跑在子会话里，子会话的会话键是
        ``agent:<节点>:<父键>…``，频道适配器无法由它找到真实投递目标，图片会变成死信。
        这时改发到发起委派的父会话；直达入口（/生图）没有 dispatch_origin，仍用当前会话。
        """
        task_context = getattr(rctx, "task_context", None)
        origin = task_context.get("dispatch_origin") if isinstance(task_context, Mapping) else None
        if isinstance(origin, Mapping):
            parent = str(origin.get("parent_session_id") or "").strip()
            if parent:
                return parent
        return str(getattr(rctx, "session_id", "") or "")

    async def _send_image(self, rctx: Any, node_id: str, path: str) -> bool:
        http = getattr(rctx, "http", None)
        if http is None or not getattr(rctx, "supervisor_url", ""):
            return False
        session_id = self._delivery_session_id(rctx)
        if not session_id:
            return False
        try:
            resp = await http.post(
                f"{rctx.supervisor_url}/v1/sessions/{session_id}/async_tool_result",
                json={"message": "", "attachment_paths": [path], "task_id": rctx.task_id,
                      "node_id": node_id, "tool_name": SEND_TOOL_NAME, "success": True},
            )
            status = int(getattr(resp, "status_code", 200) or 200)
            return 200 <= status < 300
        except Exception as exc:  # noqa: BLE001
            logger.warning("draw agent: 直发图片失败 path=%s: %s", path, exc)
            return False

    # ---- main ----

    async def handle(self, ctx: Any) -> HookResult | None:
        node = getattr(ctx, "node", None)
        node_id = str(getattr(node, "id", "") or "")
        if node_id != TARGET_NODE_ID:
            return None
        rctx = ctx.rctx
        workspace_root = Path(getattr(rctx, "workspace_root", "") or ".")
        extra = ctx.extra or {}
        history = extra.get("history") or []
        instruction = str(extra.get("instruction_text") or "").strip()
        if not instruction:
            for msg in reversed(history):
                if isinstance(msg, dict) and msg.get("role") == "user":
                    instruction = _text_of(msg.get("content")).strip()
                    break
        if not instruction:
            text = "" if extra.get("is_resume") else "没有收到绘图请求，请告诉我要画什么。"
            return _finish(node_id, text)

        cfg = load_planner_config(workspace_root)
        sources = _source_images(extra.get("attachments"))
        try:
            result = await self._plan_with_retry(ctx, cfg, node_id, instruction, history, sources)
        except ScenePlannerError as error:
            retries = int((error.details or {}).get("retries") or 0)
            text = f"场景规划失败：{error.message}" + (f"（已自动重试 {retries} 次）" if retries else "")
            self._shadow_write(rctx, node_id, {"role": "assistant", "content": text}, MessageType.ASSISTANT)
            return _finish(node_id, text)

        text, attachments, delivered = await self._generate(rctx, cfg, node_id, result)
        self._shadow_write(rctx, node_id, {"role": "assistant", "content": text}, MessageType.ASSISTANT)
        return _finish(node_id, text, attachments, delivered)

    def _planner_provider(self, ctx: Any, cfg: PlannerConfig) -> Any:
        """规划用的模型调用对象：场景 Agent 预设选了渠道方案就按方案创建，否则用节点自身的。"""
        agent_preset = cfg.agent_preset
        if not llm.preset_is_configured(agent_preset):
            return ctx.provider
        rctx = ctx.rctx
        http = getattr(rctx, "llm_http", None) or getattr(rctx, "http", None)
        try:
            provider = llm.create_provider(llm.resolve_preset(agent_preset, rctx.workspace_root), http=http)
            provider.channel_id = agent_preset["channel"]
            return provider
        except Exception as error:  # noqa: BLE001
            raise ScenePlannerError(
                f"场景 Agent 预设「{agent_preset.get('name')}」无法使用：{error}", "AGENT_PRESET_INVALID") from error

    async def _plan_with_retry(self, ctx: Any, cfg: PlannerConfig, node_id: str, instruction: str,
                               history: Any, sources: Sequence[str] = ()) -> PlannerResult:
        """整次规划失败后的自动重试（只重试规划，不重试出图）。单次规划内的校验纠错由 PlannerRuntime 负责。"""
        rctx = ctx.rctx
        max_retries = llm.normalize_planner_max_retries(cfg.agent.get("planner_max_retries"))
        provider = self._planner_provider(ctx, cfg)
        retries = 0
        correction = ""
        while True:
            try:
                return await self._plan(ctx, cfg, node_id, instruction, history, provider, correction, sources)
            except ScenePlannerError as error:
                if retries >= max_retries or not llm.is_retryable_planner_error(error):
                    if retries:
                        error.details = {**(error.details or {}), "retries": retries}
                    raise
                retries += 1
                # 上一次是工具调用格式的问题时，下一次在原始消息后附一条纠错（只针对上一次，不累积）。
                correction = build_tool_protocol_retry_correction(error)
                delay = llm.planner_retry_delay(retries)
                logger.warning("draw agent: 规划失败（%s：%s），%.1f 秒后进行第 %d/%d 次重试",
                               error.code, error.message, delay, retries, max_retries)
                await _sleep(delay)
                check_cancelled = getattr(rctx, "check_cancelled", None)
                if check_cancelled is not None and await check_cancelled():
                    raise ScenePlannerError("场景规划已取消。", "REQUEST_ABORTED") from error

    async def _plan(self, ctx: Any, cfg: PlannerConfig, node_id: str, instruction: str, history: Any,
                    provider: Any, retry_correction: str = "", sources: Sequence[str] = ()) -> PlannerResult:
        rctx = ctx.rctx
        planner = cfg.planner
        agent_preset = cfg.agent_preset
        present = match_present_characters(cfg.characters, instruction, history)
        limits = planner_limits(cfg)
        custom_tools = self._custom_tools(ctx.node, Path(getattr(rctx, "workspace_root", "") or "."))
        custom_names = frozenset(t["function"]["name"] for t in custom_tools)
        draw_request = instruction
        if EDIT_TOOL_NAME in custom_names:
            extra_sources = [p for p in sources if p not in instruction]
            if extra_sources:
                draw_request = f"{instruction}\n\n可修改的图片（{EDIT_TOOL_NAME} 的 image_path）：{', '.join(extra_sources)}"
        texts = builtin_texts(cfg, character_info=build_character_info(present), draw_request=draw_request)
        presets = iter_presets(cfg.settings)
        submit_tool = build_submit_tool(cfg)
        tools = [submit_tool, *custom_tools]
        protocol = create_tool_protocol(str(agent_preset.get("tool_mode") or "native"))
        messages = build_planner_messages(planner.get("layout"), texts,
                                          tool_protocol_text=protocol.tool_protocol_text(tools))
        if retry_correction:
            messages.append(whole({"role": "user", "content": retry_correction}, "runtime", label="重试纠正",
                                  owner="draw", ref={"owner": "draw.retry_correction"}))

        def validate(calls: list[dict[str, Any]]) -> dict[str, Any]:
            return parse_submitted_scene_plan(calls, present_characters=present, center_mode=cfg.profile.center_mode,
                                              presets=presets, **limits)

        runtime = PlannerRuntime(
            provider=provider, protocol=protocol, rctx=rctx, node_id=node_id,
            execute_tool=self._tool_executor(rctx, node_id),
            on_message=lambda m: self._on_message(rctx, node_id, m),
        )
        request = PlannerRequest(
            messages=messages, tools=tools, validate=validate,
            custom_tool_names=custom_names,
            final_tool_names=custom_names & {EDIT_TOOL_NAME},
            max_attempts=int(planner.get("max_attempts") or 3),
            max_custom_tool_calls=int(planner.get("max_custom_tool_calls") or 5),
            timeout_sec=float(agent_preset.get("timeout_sec") or 0) or None,
        )
        return await runtime.run(request)

    async def _generate(self, rctx: Any, cfg: PlannerConfig, node_id: str,
                        result: PlannerResult) -> tuple[str, list[dict[str, Any]], int]:
        planner = cfg.planner
        send_each = bool(planner.get("send_each_image", True))
        ok: list[dict[str, Any]] = []
        failed: list[str] = []
        pending_attachments: list[dict[str, Any]] = []
        delivered = 0
        api_key, base_url = cfg.api_key, cfg.base_url
        edited = 0
        for payload in result.final_tool_results:
            # nai_edit 已在规划循环里执行并写入工具记录，这里只负责投递。
            for attachment in payload.get("attachments") or []:
                if not isinstance(attachment, Mapping) or not attachment.get("path"):
                    continue
                edited += 1
                if send_each and await self._send_image(rctx, node_id, str(attachment["path"])):
                    delivered += 1
                else:
                    pending_attachments.append(dict(attachment))
        for task in result.tasks:
            check_cancelled = getattr(rctx, "check_cancelled", None)
            if check_cancelled is not None and await check_cancelled():
                failed.append(f"第 {task.get('index')} 张：任务已取消")
                break
            preset = cfg.preset_for(task.get("preset"))
            label = str(task.get("title") or f"第 {task.get('index')} 张")
            try:
                # 画幅跟着预设走（预设的 override_size + 宽高）；旧的 planner.override_size 已在读预设时并入。
                compiled = novelai.compile_task(
                    task, preset=preset, known_characters=cfg.characters, seed=task.get("seed"), rules=cfg.taglint,
                )
                image = await novelai.generate_image(
                    compiled, api_key=api_key, base_url=base_url, workspace_root=rctx.workspace_root,
                    settings=cfg.settings,
                )
            except novelai.NovelAIError as error:
                failed.append(f"{label}：{error.message}")
                logger.warning("draw agent: 生图失败 %s code=%s", label, error.code)
                continue
            except Exception as error:  # noqa: BLE001
                failed.append(f"{label}：{type(error).__name__}: {error}")
                logger.exception("draw agent: 生图异常 %s", label)
                continue
            ok.append(image)
            record = {"ok": True, "path": image["path"], "seed": image["seed"], "title": image["title"], "prompt": image["prompt"]}
            if image.get("taglint"):
                record["taglint"] = image["taglint"]
            self._shadow_write(rctx, node_id, {
                "role": "tool", "name": SEND_TOOL_NAME, "tool_call_id": f"draw_{uuid4().hex[:8]}",
                "content": json.dumps(record, ensure_ascii=False),
            }, MessageType.TOOL_RESULT)
            if send_each and await self._send_image(rctx, node_id, image["path"]):
                delivered += 1
            else:
                pending_attachments.append(image["attachment"])

        parts: list[str] = []
        if edited:
            parts.append(f"已修改 {edited} 张图片")
        if ok:
            parts.append(f"已生成 {len(ok)} 张图片" + (f"：{'、'.join(str(i.get('title') or '') for i in ok if i.get('title'))}" if any(i.get("title") for i in ok) else ""))
        if failed:
            parts.append(f"{len(failed)} 张失败：" + "；".join(failed))
        if result.argument_repair:
            parts.append("（模型返回的参数经过自动修复）")
        if result.preempt_messages:
            parts.append("收到追加消息：" + " / ".join(result.preempt_messages) + "。本次已按原计划完成，如需调整请再说一次。")
        check_preempted = getattr(rctx, "check_preempted", None)
        if check_preempted is not None:
            try:
                state = await check_preempted()
                if state and state.get("preempted"):
                    message = str(state.get("message") or "")
                    consume = getattr(rctx, "consume_preempt", None)
                    if consume is not None:
                        await consume(message, len(state.get("attachments") or []))
                    if message:
                        parts.append(f"生成期间收到追加消息「{message}」，本次未处理，如需调整请再说一次。")
            except Exception:  # noqa: BLE001
                logger.debug("draw agent: 检查打断失败", exc_info=True)
        if not parts:
            parts.append("没有生成任何图片。")
        return ("，".join(parts) if len(parts) == 1 else "\n".join(parts)), pending_attachments, delivered
