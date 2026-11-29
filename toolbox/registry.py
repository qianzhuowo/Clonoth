from __future__ import annotations

import ast
import asyncio
import json
import logging
import os
import sys
from pathlib import Path
from typing import Any, Awaitable, Callable

from clonoth_runtime import get_float, load_runtime_config

from . import builtins as _builtins
from ._common import kill_process_group as _kill_process_group
from ._common import safe_subprocess_env as _safe_subprocess_env


ToolFunc = Callable[[dict[str, Any], Any], Awaitable[dict[str, Any]]]


def _json_text(value: Any) -> str:
    # [AutoC 2026-05-31] Why: registry-level fallback wrapping needs a stable
    # readable transcript for arbitrary legacy tool payloads. How: serialize JSON
    # values compactly and fall back to str() if serialization fails. Purpose: let
    # every tool result expose data.result even when the tool itself is old.
    try:
        return json.dumps(value, ensure_ascii=False, default=str)
    except Exception:
        return str(value)


def _error_tool_response(message: Any, **fields: Any) -> dict[str, Any]:
    # [AutoC 2026-05-31] Why: registry-generated failures, such as missing tools or
    # script timeouts, bypass individual tool code. How: put the error in both error
    # and data.result, with optional metadata under data and top level. Purpose:
    # keep all registry-originated failures in the unified ok/data/error shape.
    text = str(message)
    data: dict[str, Any] = {"result": f"ERROR: {text}"}
    data.update(fields)
    response: dict[str, Any] = {"ok": False, "error": text, "data": data}
    response.update(fields)
    return response


def _ensure_tool_response_shape(result: Any) -> dict[str, Any]:
    # [AutoC 2026-05-31] Why: user-created external tools and older built-ins may
    # still return legacy top-level fields. How: preserve already unified payloads,
    # add data.result to ok=false payloads, and otherwise move legacy fields under
    # data while mirroring attachments during migration. Purpose: enforce the new
    # ok/data/error contract at the registry boundary without losing metadata.
    if not isinstance(result, dict):
        return {"ok": True, "data": {"result": str(result), "value": result}}

    data = result.get("data") if isinstance(result.get("data"), dict) else None
    if isinstance(data, dict) and isinstance(data.get("result"), str) and "ok" in result:
        # [AutoC 2026-05-31] Why: some already-migrated tools may still provide
        # attachments only at the top level for migration compatibility. How: add
        # the nested data.attachments mirror when it is missing. Purpose: keep the
        # attachment contract consistent at the registry boundary.
        attachments = result.get("attachments")
        if isinstance(attachments, list) and not isinstance(data.get("attachments"), list):
            result = dict(result)
            data = dict(data)
            data["attachments"] = attachments
            result["data"] = data
        return result

    ok_value = False if result.get("ok") is False else True
    error_value = result.get("error")
    if ok_value is False:
        merged_data = dict(data or {})
        if not isinstance(merged_data.get("result"), str):
            merged_data["result"] = f"ERROR: {error_value or 'unknown'}"
        for key, value in result.items():
            if key not in {"ok", "data", "error"} and key not in merged_data:
                merged_data[key] = value
        return {"ok": False, "data": merged_data, "error": str(error_value or merged_data.get("result") or "unknown")}

    merged_data = dict(data or {})
    for key, value in result.items():
        if key in {"ok", "data", "error"}:
            continue
        merged_data.setdefault(key, value)
    if not isinstance(merged_data.get("result"), str):
        for key in ("text", "description", "message", "output", "result", "note"):
            value = result.get(key)
            if isinstance(value, str):
                merged_data["result"] = value
                break
    if not isinstance(merged_data.get("result"), str):
        merged_data["result"] = _json_text({k: v for k, v in result.items() if k not in {"ok", "data", "error"}})

    response = {"ok": True, "data": merged_data}
    attachments = merged_data.get("attachments") or result.get("attachments")
    if isinstance(attachments, list):
        response["attachments"] = attachments
        merged_data.setdefault("attachments", attachments)
    return response


def _extract_tool_spec(py: Path) -> tuple[dict[str, Any] | None, float | None]:
    """Extract tool spec from a python file via AST.

    External tool format:
        SPEC = { ... }
        TIMEOUT_SEC = 60  # optional

        if __name__ == "__main__":
            # reads JSON from stdin, writes JSON to stdout

    Security:
    - We do NOT import or execute the module at registration time.
    - We only parse literals via ast.literal_eval.
    - At invocation, the script runs as an isolated subprocess.
    """

    try:
        text = py.read_text(encoding="utf-8")
    except Exception:
        return None, None

    try:
        tree = ast.parse(text, filename=str(py))
    except SyntaxError:
        return None, None

    vals: dict[str, Any] = {}
    for node in tree.body:
        if not isinstance(node, ast.Assign):
            continue
        for tgt in node.targets:
            if not isinstance(tgt, ast.Name):
                continue
            name = tgt.id
            if name not in {"SPEC", "TIMEOUT_SEC"}:
                continue
            try:
                vals[name] = ast.literal_eval(node.value)
            except Exception:
                continue

    spec = vals.get("SPEC")
    if not isinstance(spec, dict):
        return None, None

    timeout_sec: float | None = None
    if isinstance(vals.get("TIMEOUT_SEC"), (int, float)):
        timeout_sec = float(vals.get("TIMEOUT_SEC"))

    return spec, timeout_sec


# Script tools import root modules (clonoth_fs, clonoth_channels) of this install.
_INSTALL_ROOT = str(Path(__file__).resolve().parents[1])

_SCRIPT_IDENTITY_ENV_KEYS = (
    "CLONOTH_SUPERVISOR_URL",
    "CLONOTH_SESSION_ID",
    "CLONOTH_PARENT_SESSION_ID",
    "CLONOTH_TASK_ID",
    "CLONOTH_NODE_ID",
    "CLONOTH_CONVERSATION_KEY",
    "CLONOTH_TOOL_CALL_ID",
    "CLONOTH_PLATFORM_USER_ID",
)


def _script_tool_env(ctx: Any) -> dict[str, str]:
    """External-tool environment carrying the calling task's identity.

    Identity keys inherited from the Engine process are dropped first, so a
    value missing on the current ToolContext never leaks a stale identity.
    Tools such as qq_forward / drawtools use these to call back into the
    supervisor for the right session and conversation. PYTHONPATH starts with
    the install root so every script can import its root modules.
    """
    env = _safe_subprocess_env()
    env["PYTHONPATH"] = os.pathsep.join(p for p in (_INSTALL_ROOT, env.get("PYTHONPATH", "")) if p)
    for key in _SCRIPT_IDENTITY_ENV_KEYS:
        env.pop(key, None)
    values = {
        "CLONOTH_SUPERVISOR_URL": getattr(ctx, "supervisor_url", ""),
        "CLONOTH_SESSION_ID": getattr(ctx, "session_id", ""),
        "CLONOTH_PARENT_SESSION_ID": getattr(ctx, "parent_session_id", ""),
        "CLONOTH_TASK_ID": getattr(ctx, "task_id", ""),
        "CLONOTH_NODE_ID": getattr(ctx, "node_id", ""),
        "CLONOTH_CONVERSATION_KEY": getattr(ctx, "conversation_key", ""),
        "CLONOTH_TOOL_CALL_ID": getattr(ctx, "tool_call_id", ""),
        "CLONOTH_PLATFORM_USER_ID": getattr(ctx, "platform_user_id", ""),
    }
    for key, value in values.items():
        value = str(value or "").strip()
        if value:
            env[key] = value
    return env


def _make_script_tool(*, script_path: Path, timeout_sec: float | None) -> ToolFunc:
    """Create a tool function that runs a Python script as a subprocess.

    Protocol:
    - Input: tool arguments as JSON on stdin
    - Output: result as JSON on stdout
    - Environment: sensitive variables stripped
    - Timeout: configurable
    """

    async def _run(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        root = getattr(ctx, "workspace_root", None)
        default_timeout_sec = 60.0
        if isinstance(root, Path):
            try:
                runtime_cfg = load_runtime_config(root)
                default_timeout_sec = get_float(
                    runtime_cfg,
                    "tools.script.default_timeout_sec",
                    60.0,
                    min_value=1.0,
                    max_value=3600.0,
                )
            except Exception:
                default_timeout_sec = 60.0

        timeout_val = float(timeout_sec) if timeout_sec is not None else float(default_timeout_sec)
        max_output = 16000

        input_json = json.dumps(args or {}, ensure_ascii=False)

        try:
            sub_env = _script_tool_env(ctx)
            if isinstance(root, Path):
                sub_env["CLONOTH_WORKSPACE"] = str(root)
            proc = await asyncio.create_subprocess_exec(
                sys.executable, str(script_path),
                stdin=asyncio.subprocess.PIPE,
                stdout=asyncio.subprocess.PIPE,
                stderr=asyncio.subprocess.PIPE,
                cwd=str(root) if isinstance(root, Path) else None,
                env=sub_env,
                # Fix: run in new session so os.killpg can kill the entire
                # process tree, preventing orphaned grandchildren from holding
                # pipe fds and causing communicate() to hang forever.
                start_new_session=True,
            )
            waiter = asyncio.create_task(proc.communicate(input=input_json.encode("utf-8")))
            started = asyncio.get_running_loop().time()
            while True:
                done, _pending = await asyncio.wait({waiter}, timeout=0.2)
                if waiter in done:
                    stdout_bytes, stderr_bytes = waiter.result()
                    break
                try:
                    if hasattr(ctx, "check_cancelled") and await ctx.check_cancelled():
                        # Fix: kill entire process group, not just the interpreter
                        _kill_process_group(proc)
                        # Fix: 5s safety timeout — if killpg didn't clean all
                        # grandchildren, don't hang forever waiting for pipe EOF
                        try:
                            await asyncio.wait_for(asyncio.gather(waiter, return_exceptions=True), timeout=5.0)
                        except asyncio.TimeoutError:
                            pass
                        return _error_tool_response("script task cancelled", cancelled=True)
                except Exception:
                    pass
                if asyncio.get_running_loop().time() - started >= timeout_val:
                    _kill_process_group(proc)
                    try:
                        await asyncio.wait_for(asyncio.gather(waiter, return_exceptions=True), timeout=5.0)
                    except asyncio.TimeoutError:
                        pass
                    return _error_tool_response(f"script timeout after {timeout_val}s")
        except asyncio.TimeoutError:
            try:
                _kill_process_group(proc)  # type: ignore[union-attr]
            except Exception:
                pass
            return _error_tool_response(f"script timeout after {timeout_val}s")
        except Exception as e:
            return _error_tool_response(f"script execution failed: {e}")

        stdout_text = stdout_bytes.decode("utf-8", errors="replace").strip()
        stderr_text = stderr_bytes.decode("utf-8", errors="replace").strip()

        if proc.returncode != 0:
            # [AutoC 2026-05-31] Why: migrated external tools may intentionally
            # exit non-zero after printing a structured ok=false JSON payload.
            # How: parse stdout first and preserve the tool-owned error fields,
            # adding data.result only when the payload does not already have it.
            # Purpose: keep failures readable without discarding specific messages.
            try:
                parsed = json.loads(stdout_text)
                if isinstance(parsed, dict) and parsed.get("ok") is False:
                    parsed_data = parsed.get("data") if isinstance(parsed.get("data"), dict) else {}
                    if not isinstance(parsed_data.get("result"), str):
                        parsed = dict(parsed)
                        parsed_data = dict(parsed_data)
                        parsed_data["result"] = f"ERROR: {parsed.get('error', f'script exited with code {proc.returncode}')}"
                        parsed["data"] = parsed_data
                    return parsed
            except (json.JSONDecodeError, ValueError):
                pass
            err_msg = f"script exited with code {proc.returncode}"
            if stderr_text:
                err_msg = f"{err_msg}: {stderr_text[:500]}"
            return _error_tool_response(
                err_msg,
                stderr=stderr_text[:2000] if stderr_text else "",
                stdout=stdout_text[:2000] if stdout_text else "",
            )

        # Parse structured JSON output BEFORE applying plain-text length truncation,
        # so valid JSON payloads >16KB (e.g. search_web / clonoth_debug) are not sliced
        # mid-JSON and misclassified as plain text. Downstream SpillPolicy bounds inline size.
        try:
            result = json.loads(stdout_text)
            if isinstance(result, dict):
                return _ensure_tool_response_shape(result)
            # [AutoC 2026-05-31] Why: script tools can print JSON scalars, but the
            # engine now expects ok/data/error. How: keep the scalar under value and
            # expose its string form as data.result. Purpose: make every successful
            # external script output readable through the same contract.
            text_val = str(result)
            if len(text_val) > max_output:
                text_val = text_val[:max_output]
            return {"ok": True, "data": {"result": text_val, "value": result}}
        except json.JSONDecodeError:
            # [AutoC 2026-05-31] Why: legacy scripts may still print plain text.
            # How: wrap stdout as both data.result and data.output. Purpose: keep
            # plain-text scripts usable while conforming to the unified schema.
            if len(stdout_text) > max_output:
                stdout_text = stdout_text[:max_output]
            return {"ok": True, "data": {"result": stdout_text, "output": stdout_text}}

    return _run


class ToolRegistry:
    def __init__(self, *, workspace_root: Path, tools_dir: Path) -> None:
        self.workspace_root = workspace_root
        self.tools_dir = tools_dir

        self._tool_specs: dict[str, dict[str, Any]] = {}
        self._tool_funcs: dict[str, ToolFunc] = {}

        self._load_builtin_meta_tools()
        self._builtin_specs = dict(self._tool_specs)
        self._builtin_funcs = dict(self._tool_funcs)

        self.reload()

    def register_builtin_tool(self, name: str, description: str, input_schema: dict[str, Any], func: ToolFunc, *, pure: bool = False, source: str = "") -> Callable[[], None]:
        """Register one builtin tool declared by a built-in plugin.

        Why: some built-in tools now live with their owning plugin instead of
        the central registry table. How: install the spec and callable into the
        active maps and, when available, into the builtin snapshots used by
        reload(). Purpose: plugin-owned builtin tools remain visible after tools
        hot-reload and cannot be overridden by external script tools.

        Returns a disposer that removes only this exact registration: the
        identity check on func prevents an earlier disposer from removing a
        later same-name replacement. Disposal also drops the builtin snapshots
        so a later reload() cannot resurrect the removed tool.
        """
        clean_name = str(name or "").strip()
        if not clean_name:
            raise ValueError("builtin tool name is required")
        if not isinstance(input_schema, dict):
            input_schema = {"type": "object", "properties": {}, "required": []}
        if not callable(func):
            raise TypeError(f"builtin tool function is not callable: {clean_name}")

        spec = {
            "name": clean_name,
            "description": str(description or ""),
            "input_schema": input_schema,
            "pure": bool(pure),
        }
        if source:
            spec["source"] = source  # e.g. "mcp": tool_catalog folds these first
        self._tool_specs[clean_name] = spec
        self._tool_funcs[clean_name] = func

        # Why: plugin tools are registered after ToolRegistry.__init__ has already
        # captured its builtin snapshot. How: refresh the snapshots when they
        # exist. Purpose: later reload() calls keep plugin-declared tools.
        if hasattr(self, "_builtin_specs"):
            self._builtin_specs[clean_name] = spec
        if hasattr(self, "_builtin_funcs"):
            self._builtin_funcs[clean_name] = func

        def _dispose() -> None:
            self._remove_builtin_tool(clean_name, func)

        # Why: tool disposers must join the same per-plugin ledger as hooks so
        # unload_plugin() undoes every surface a plugin touched. How: when a
        # ledger is attached (via Contributions.mount) and a loader collecting
        # block is active, record here. Purpose: delete the loader's manual
        # bridging of tool disposers.
        ledger = getattr(self, "_disposal_ledger", None)
        if ledger is not None:
            ledger.record(_dispose, key=("tool", self, clean_name))
        return _dispose

    def set_disposal_ledger(self, ledger: Any) -> None:
        """Attach the shared disposal ledger (see engine/registry_core.py)."""
        self._disposal_ledger = ledger

    def _remove_builtin_tool(self, name: str, func: ToolFunc) -> bool:
        """Remove one builtin tool only when it is still the registered callable."""
        if self._tool_funcs.get(name) is not func:
            return False
        self._tool_specs.pop(name, None)
        self._tool_funcs.pop(name, None)
        if hasattr(self, "_builtin_specs"):
            self._builtin_specs.pop(name, None)
        if hasattr(self, "_builtin_funcs"):
            self._builtin_funcs.pop(name, None)
        return True

    def _load_builtin_meta_tools(self) -> None:
        builtins: list[tuple[str, str, dict[str, Any], ToolFunc]] = [
            (
                "list_dir",
                "List one or more directories under workspace root. Supports batch listing and recursive mode. Ignores .git by default.",
                {
                    "type": "object",
                    "properties": {
                        "paths": {
                            "type": "array",
                            "description": "Array of directory paths to list (relative to workspace root). MUST be an array even for single directory.",
                            "items": {"type": "string"},
                        },
                        "recursive": {
                            "type": "boolean",
                            "description": "Whether to list subdirectories recursively. Default false.",
                        },
                        "path": {"type": "string", "description": "(Legacy) Single directory path."},
                    },
                    "required": [],
                },
                _builtins.list_dir,
            ),
            (
                "read_file",
                "Read one local file (pass {path, startLine?, endLine?}) or a batch of 1-8 files (pass {files: [{path, startLine?, endLine?}, ...]}). Supports text files (up to 500 lines / 64 KB per read, or 50-line head preview on >10 MB files when startLine is omitted), images (returned as multimodal), and binary files. Policy+approval guarded.",
                {
                    "type": "object",
                    "properties": {
                        "path": {"type": "string", "description": "Single file path relative to workspace root. For reading multiple files at once, use 'files' instead."},
                        "startLine": {"type": "integer", "description": "Optional 1-based inclusive start line for single-file text read."},
                        "endLine": {"type": "integer", "description": "Optional 1-based inclusive end line for single-file text read."},
                        "files": {
                            "type": "array",
                            "description": "Batch of 1-8 independent files to read. Each item has: path (required), startLine (optional, 1-based), endLine (optional, 1-based inclusive).",
                            "minItems": 1,
                            "maxItems": 8,
                            "items": {
                                "type": "object",
                                "properties": {
                                    "path": {"type": "string", "description": "File path relative to workspace root."},
                                    "startLine": {"type": "integer", "description": "Start line (1-based, inclusive). Only for text files; also works on >10 MB files via bounded streaming."},
                                    "endLine": {"type": "integer", "description": "End line (1-based, inclusive). Only for text files."},
                                },
                                "required": ["path"],
                            },
                        },
                    },
                    "required": [],
                },
                _builtins.read_file,
            ),
            (
                "write_file",
                "Write a text file under workspace root (policy+approval guarded).",
                {
                    "type": "object",
                    "properties": {"path": {"type": "string"}, "content": {"type": "string"}},
                    "required": ["path", "content"],
                },
                _builtins.write_file,
            ),
            (
                "apply_diff",
                "Apply sequential search/replace diffs to a file. "
                "Each diff specifies an exact 'search' string and a 'replace' string. "
                "The search must match 100% exactly (including whitespace and indentation). "
                "Multiple diffs are applied in order; each operates on the result of the previous. "
                "If 'start_line' is omitted and search matches multiple locations, the diff is rejected. "
                "Policy+approval guarded.",
                {
                    "type": "object",
                    "properties": {
                        "path": {
                            "type": "string",
                            "description": "File path relative to workspace root.",
                        },
                        "diffs": {
                            "type": "array",
                            "description": "Array of diff objects to apply sequentially.",
                            "items": {
                                "type": "object",
                                "properties": {
                                    "search": {
                                        "type": "string",
                                        "description": "Exact text to find. Must match 100% including whitespace and indentation.",
                                    },
                                    "replace": {
                                        "type": "string",
                                        "description": "Replacement text.",
                                    },
                                    "start_line": {
                                        "type": "integer",
                                        "description": "(Recommended) 1-based line number from the original file to start searching from. Required when search matches multiple locations. Line shifts from earlier diffs in the array are compensated automatically.",
                                    },
                                },
                                "required": ["search", "replace"],
                            },
                        },
                    },
                    "required": ["path", "diffs"],
                },
                _builtins.apply_diff,
            ),
            (
                "execute_command",
                "Execute a shell command in workspace root (policy+approval guarded; secrets are stripped from env; default timeout 90s; commands running >60s automatically upgrade to background async execution and deliver results via preempt).",
                {
                    "type": "object",
                    "properties": {
                        "command": {"type": "string"},
                        "timeout_sec": {"type": "number", "description": "Timeout in seconds (default 90s)."},
                    },
                    "required": ["command"],
                },
                _builtins.execute_command,
            ),
            (
                "set_workspace",
                "Switch to a named workspace. Changes cwd for execute_command and path resolution for file tools. Also isolates memory storage. Workspace names are abstract labels; a filesystem path binding is optional.",
                {
                    "type": "object",
                    "properties": {
                        "name": {"type": "string", "description": "Workspace name (e.g. 'tangqiu', 'clonoth', '闲聊'). Auto-registered if new."},
                        "path": {"type": "string", "description": "Optional: absolute or workspace-relative directory path to bind. Updates the cwd."},
                    },
                    "required": ["name"],
                },
                _builtins.set_workspace,
            ),
            (
                "grep",
                "Search file contents using pattern matching (like grep). Supports regex, glob filter, replace mode, and output_mode (content/files_only/count). Search mode is case-insensitive; replace mode is case-sensitive.",
                {
                    "type": "object",
                    "properties": {
                        "query": {"type": "string"},
                        "path": {"type": "string", "description": "Directory or file path to search in (relative or absolute). Supports single file. Default '.'"},
                        "mode": {"type": "string", "description": "search (default, case-insensitive) or replace (case-sensitive)", "enum": ["search", "replace"]},
                        "pattern": {"type": "string", "description": "file glob pattern, e.g. '*.py', '**/*.js'. Default '**/*'"},
                        "isRegex": {"type": "boolean", "description": "treat query as regex. Default false"},
                        "maxResults": {"type": "integer", "description": "max matches for search mode. Default 100"},
                        "replace": {"type": "string", "description": "replacement string for replace mode. Supports $1/$2 or \\1/\\2 capture groups when isRegex=true"},
                        "maxFiles": {"type": "integer", "description": "max files to modify in replace mode. Default 50"},
                        "output_mode": {"type": "string", "description": "Output format: content (default, full match text), files_only (file paths only), count (match count per file)", "enum": ["content", "files_only", "count"]},
                    },
                    "required": ["query"],
                },
                _builtins.search_in_files,
            ),
            (
                "manage_tool",
                "Manage external tools under tools/: action='upsert' creates or updates a Python tool script (JSON in via stdin, JSON out via stdout) and reloads the registry; action='reload' reloads tools/ directory.",
                {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["upsert", "reload"], "description": "Operation: 'upsert' (create/update tool script, default when name/script given) or 'reload' (reload tools/ directory)."},
                        "name": {"type": "string", "description": "[upsert] Tool name."},
                        "description": {"type": "string", "description": "[upsert] Tool description."},
                        "input_schema": {"type": "object", "description": "[upsert] JSON Schema for tool parameters."},
                        "script": {"type": "string", "description": "[upsert] Python script body. Has access to: args (dict from stdin), output(result), fail(error)."},
                        "timeout_sec": {"type": "number", "description": "[upsert] Execution timeout in seconds."},
                        "pure": {"type": "boolean", "description": "[upsert] Whether the tool is pure/side-effect-free (safe for parallel execution in the same turn). Default false."},
                        "async_mode": {"type": "boolean", "description": "[upsert] Whether the tool runs asynchronously in background and delivers results via preempt. Default false."},
                    },
                    "required": ["action"],
                },
                _builtins.manage_tool,
            ),
            (
                "request_restart",
                "Request supervisor to restart engine/all (policy+approval guarded; creates a git checkpoint of tracked files and includes git diff summary).",
                {
                    "type": "object",
                    "properties": {
                        "target": {"type": "string", "enum": ["engine", "all"]},
                        "reason": {"type": "string"},
                    },
                    "required": ["target"],
                },
                _builtins.request_restart,
            ),
            (
                "manage_schedule",
                "Manage scheduled tasks in data/schedules.yaml: action='list' lists all schedules; action='upsert' creates or updates a schedule (type='message' or 'script', requires approval); action='delete' deletes a schedule by id (requires approval).",
                {
                    "type": "object",
                    "properties": {
                        "action": {"type": "string", "enum": ["list", "upsert", "delete"], "description": "Operation: 'list' (default), 'upsert' (create/update), or 'delete'."},
                        "id": {"type": "string", "description": "[upsert/delete] Unique schedule id."},
                        "cron": {"type": "string", "description": "[upsert] 5-field cron: minute hour day month weekday (UTC)."},
                        "text": {"type": "string", "description": "[upsert] Message text injected as inbound (for message type); prefix text (for script type)."},
                        "type": {"type": "string", "enum": ["message", "script"], "description": "[upsert] Schedule type: message (default) or script."},
                        "command": {"type": "string", "description": "[upsert] Shell command to run (required for script type). stdout must be a single-line JSON object with a 'text' field: {\"text\": \"message to inject\"}. Optional 'attachments' field for file paths. Empty stdout = silent skip (if silent=true) or prefix-only injection."},
                        "timeout": {"type": "integer", "description": "[upsert] Script timeout in seconds (default 30, script type only)."},
                        "silent": {"type": "boolean", "description": "[upsert] If true, skip inbound when script stdout is empty (default true, script type only)."},
                        "conversation_key": {"type": "string", "description": "[upsert] Conversation key (defaults to current session's conversation_key; falls back to scheduler:{id} if none)."},
                        "entry_node_id": {"type": "string", "description": "[upsert] Optional entry node override for the injected inbound."},
                        "workflow_id": {"type": "string", "description": "[upsert] Optional workflow override."},
                        "enabled": {"type": "boolean", "description": "[upsert] Whether the schedule is active."},
                        "once": {"type": "boolean", "description": "[upsert] If true, auto-delete after first trigger."},
                    },
                    "required": ["action"],
                },
                _builtins.manage_schedule,
            ),
            (
                "get_context_window",
                "Get current context window token usage for this session. "
                "Returns actual LLM-reported tokens (if available), character-based estimates, "
                "compact threshold, and utilization ratio. "
                "Use this to check how much context budget remains before automatic compaction triggers.",
                {"type": "object", "properties": {}, "required": []},
                _builtins.get_context_window,
            ),
        ]

        _pure_builtins = {"list_dir", "read_file", "get_context_window"}
        for name, desc, schema, func in builtins:
            # Why: built-in tools now have a public registration path shared by
            # registry-owned and plugin-owned tools. How: seed the central table
            # through register_builtin_tool(). Purpose: keep one code path for
            # validating and storing builtin specs.
            self.register_builtin_tool(name, desc, schema, func, pure=(name in _pure_builtins))

        # [2026-09-06] Why: execute_command runs a second, internal guard
        # (op="execute_command", command-level approval) inside its body. The
        # adaptive async scheduler pre-flights only the registry-level guard,
        # so the internal approval wait still sat inside the timed execution
        # task and pending approvals were counted toward the 60s async-upgrade
        # threshold. How: declare the internal guard on the spec; authorize()
        # pre-flights it and request_guard hands off via ctx fingerprints.
        # Purpose: the upgrade timer measures only post-approval execution.
        # register_builtin_tool stores the same spec object in both the active
        # map and the builtin snapshot, so in-place mutation covers reload().
        _cmd_spec = self._tool_specs.get("execute_command")
        if isinstance(_cmd_spec, dict):
            _cmd_spec["guard_op"] = "execute_command"
            _cmd_spec["guard_params"] = ["command"]

    def reload(self) -> int:
        """Reload external tools under tools/.

        Returns total number of tools available.
        """

        self._tool_specs = dict(self._builtin_specs)
        self._tool_funcs = dict(self._builtin_funcs)

        self.tools_dir.mkdir(parents=True, exist_ok=True)
        (self.tools_dir / "__init__.py").touch(exist_ok=True)

        if str(self.workspace_root) not in sys.path:
            sys.path.insert(0, str(self.workspace_root))

        builtin_names = set(self._tool_specs.keys())

        # Tool packs (tools/drawtools/, tools/stocktool/) keep entrypoints in
        # subdirectories. Only files declaring a top-level SPEC register; helper
        # modules, private (_*) and *.disabled.py files are skipped.
        for py in sorted(self.tools_dir.rglob("*.py")):
            if py.name == "__init__.py" or py.name.startswith("_") or py.name.endswith(".disabled.py"):
                continue
            if "__pycache__" in py.parts:
                continue

            spec, timeout_sec = _extract_tool_spec(py)
            if spec is None:
                continue

            name = spec.get("name")
            if not isinstance(name, str) or not name.strip():
                continue
            name = name.strip()

            if name in builtin_names:
                continue

            description = str(spec.get("description", ""))
            input_schema = spec.get("input_schema")
            if not isinstance(input_schema, dict):
                input_schema = {"type": "object", "properties": {}, "required": []}

            # [AutoC 2026-05-31] Why: external tools may declare SPEC.result_format
            # so result_to_raw() can route by an explicit formatter id before
            # falling back to structural predicates. How: copy the literal field
            # into the registered spec when it is a non-empty string. Purpose: keep
            # tool metadata available without changing any tool return payload.
            registered_spec = {
                "name": name,
                "description": description,
                "input_schema": input_schema,
                "async_mode": bool(spec.get("async_mode", False)),
                "pure": bool(spec.get("pure", False)),
            }
            result_format = spec.get("result_format")
            if isinstance(result_format, str) and result_format.strip():
                registered_spec["result_format"] = result_format.strip()
            self._tool_specs[name] = registered_spec
            self._tool_funcs[name] = _make_script_tool(
                script_path=py.resolve(), timeout_sec=timeout_sec,
            )

        return len(self._tool_specs)

    _LEGACY_ALIAS_MAP: dict[str, tuple[str, str | None]] = {
        "read_image": ("read_media", None),
        "read_video": ("read_media", None),
        "list_schedules": ("manage_schedule", "list"),
        "create_schedule": ("manage_schedule", "upsert"),
        "delete_schedule": ("manage_schedule", "delete"),
        "list_mcp_clients": ("manage_mcp_client", "list"),
        "create_or_update_mcp_client": ("manage_mcp_client", "upsert"),
        "delete_mcp_client": ("manage_mcp_client", "delete"),
        "list_skills": ("manage_skill", "list"),
        "create_or_update_skill": ("manage_skill", "upsert"),
        "delete_skill": ("manage_skill", "delete"),
        "list_memories": ("manage_memory", "list"),
        "save_memory": ("manage_memory", "upsert"),
        "delete_memory": ("manage_memory", "delete"),
        "create_or_update_tool": ("manage_tool", "upsert"),
        "reload_tools": ("manage_tool", "reload"),
    }

    def _resolve_alias(self, name: str, arguments: dict[str, Any] | None = None) -> tuple[str, dict[str, Any]]:
        args = dict(arguments or {})
        if name in self._tool_funcs:
            return name, args
        alias = self._LEGACY_ALIAS_MAP.get(name)
        if alias is not None:
            target_name, default_action = alias
            # Memory aliases represent fixed actions, matching engine authorization.
            # Preserve the existing override contract for older consolidated tools.
            if default_action and (target_name == "manage_memory" or "action" not in args):
                args["action"] = default_action
            return target_name, args
        return name, args

    def list_specs(self) -> list[dict[str, Any]]:
        return list(self._tool_specs.values())

    def get_spec(self, name: str) -> dict[str, Any] | None:
        """按名称获取单个工具的 spec，不存在返回 None（支持旧工具名别名回退）。"""
        spec = self._tool_specs.get(name)
        if spec is not None:
            return spec
        alias = self._LEGACY_ALIAS_MAP.get(name)
        if alias is not None:
            return self._tool_specs.get(alias[0])
        return None

    async def authorize(self, *, name: str, arguments: dict[str, Any], ctx: Any) -> dict[str, Any] | None:
        """Run the policy + approval gate without executing the tool."""
        if name == "cancel_active_tasks" and name not in self._tool_funcs:
            return None
        name, arguments = self._resolve_alias(name, arguments)
        if name not in self._tool_funcs:
            return _error_tool_response(f"tool not found: {name}")
        from ._common import request_guard
        _op, _err = await request_guard(
            ctx, "tool_call",
            {"tool_name": name, "arguments": arguments},
        )
        if _err is not None:
            return {
                "ok": False,
                "error": _err.get("error", "denied"),
                "cancelled": _err.get("cancelled", False),
                "approval_id": _err.get("approval_id"),
            }
        # [2026-09-06] Pre-flight the tool's own internal guard when declared.
        # Why: execute_command's command-level approval used to wait inside the
        # scheduler's timed execution task, so a pending approval tripped the
        # 60s async-upgrade threshold before the command ever ran. How: run the
        # declared guard here; request_guard records the approved fingerprint
        # on ctx, making the in-tool repeat a no-op for this exact operation.
        # Purpose: approval latency is excluded from execution timing on both
        # the adaptive and the direct paths.
        _spec = self._tool_specs.get(name) or {}
        _guard_op = str(_spec.get("guard_op") or "").strip()
        if _guard_op:
            _guard_params = {
                k: arguments[k]
                for k in (_spec.get("guard_params") or [])
                if isinstance(k, str) and k in (arguments or {})
            }
            _op2, _err2 = await request_guard(ctx, _guard_op, _guard_params)
            if _err2 is not None:
                return {
                    "ok": False,
                    "error": _err2.get("error", "denied"),
                    "cancelled": _err2.get("cancelled", False),
                    "approval_id": _err2.get("approval_id"),
                }
        return None

    async def execute(self, *, name: str, arguments: dict[str, Any], ctx: Any, _authorized: bool = False) -> dict[str, Any]:
        if name == "cancel_active_tasks" and name not in self._tool_funcs:
            return _ensure_tool_response_shape(await _builtins.cancel_active_tasks(arguments or {}, ctx))
        name, arguments = self._resolve_alias(name, arguments)
        if _authorized:
            if name not in self._tool_funcs:
                return _error_tool_response(f"tool not found: {name}")
        else:
            denied = await self.authorize(name=name, arguments=arguments, ctx=ctx)
            if denied is not None:
                return denied

        func = self._tool_funcs[name]
        return _ensure_tool_response_shape(await func(arguments, ctx))

    async def load_remote_tools(self, supervisor_url: str) -> int:
        """Load remote-worker tools from Supervisor and register wrappers."""
        # [AutoC 2026-08-01] Register Supervisor-brokered remote tools as first-class
        # ToolRegistry entries. Why: AI/tool tasks should call remote workers through
        # the same registry path as builtin, script, and MCP tools. How: fetch the
        # broker tool list, skip names that would override builtin or local script
        # tools, then install a small wrapper per remote tool. Purpose: remote tools
        # are available after startup and hot reload without changing inference code.
        from . import remote_runtime

        count = 0
        try:
            tools = await remote_runtime.list_remote_tools(supervisor_url)
        except Exception:
            logging.warning("[registry] remote tool list unavailable, skipping")
            return 0

        builtin_names = set(self._builtin_specs.keys())
        for tool in tools:
            if not isinstance(tool, dict):
                continue
            registered_name = str(tool.get("name") or "").strip()
            if not registered_name or registered_name in builtin_names or registered_name in self._tool_specs:
                continue

            description = str(tool.get("description") or "").strip()
            schema = tool.get("input_schema")
            if not isinstance(schema, dict):
                schema = {"type": "object", "properties": {}, "required": []}
            try:
                timeout_sec = float(tool.get("timeout_sec") or 60.0)
            except Exception:
                timeout_sec = 60.0

            self._tool_specs[registered_name] = {
                "name": registered_name,
                "description": description or registered_name,
                "input_schema": schema,
                "remote": tool.get("remote") if isinstance(tool.get("remote"), dict) else {},
            }
            self._tool_funcs[registered_name] = _make_remote_tool(registered_name, timeout_sec, supervisor_url)
            count += 1
        return count

def _make_remote_tool(registered_name: str, timeout_sec: float, supervisor_url: str) -> ToolFunc:
    async def _call(args: dict[str, Any], ctx: Any) -> dict[str, Any]:
        # [AutoC 2026-08-01] Defer remote runtime import until execution. Why: the
        # registry module is imported by many engine paths, but remote HTTP client
        # code is only needed for remote tools. How: import inside the wrapper and
        # pass the fixed registered name, timeout, and Supervisor URL. Purpose: keep
        # remote tool calls isolated while preserving the standard ToolFunc shape.
        from . import remote_runtime

        return await remote_runtime.call_remote_tool(ctx, registered_name, args or {}, timeout_sec, supervisor_url)
    return _call
