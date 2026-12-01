"""Declarative prompt-preset face: plugins ship their own prompt presets.

Same shape as the nodes face (engine/faces/nodes.py): declarations live in a
module-level store so plain functions (engine/prompt_presets.load_preset,
scripts/doctor.py) can query them without an EngineContext. A plugin-declared
preset wins over config/prompts/ and is read-only there; unloading the plugin
reverts it through the shared disposal ledger.

Conflict rule matches the nodes face: the same preset id declared by two
different plugins is rejected; re-registration by the same plugin replaces.
"""

from __future__ import annotations

from typing import Any, Callable

# preset_id -> {"owner": str, "data": dict, "path": str}
_DECLS: dict[str, dict[str, Any]] = {}


def declared_preset(preset_id: str) -> dict[str, Any] | None:
    """Return the plugin-declared preset dict for one id, or None."""
    entry = _DECLS.get((preset_id or "").strip())
    return entry["data"] if entry is not None else None


def declared_preset_path(preset_id: str) -> str:
    """Return the declaration source file for one id, or empty string."""
    entry = _DECLS.get((preset_id or "").strip())
    return str(entry.get("path") or "") if entry is not None else ""


def iter_declared_presets() -> list[dict[str, Any]]:
    """Return all declarations as {"id", "owner", "data", "path"} rows, sorted by id."""
    return [
        {"id": pid, "owner": str(entry["owner"]), "data": entry["data"], "path": str(entry.get("path") or "")}
        for pid, entry in sorted(_DECLS.items())
    ]


class PluginPromptsFace:
    """Contribution face for plugin-declared prompt presets (both processes)."""

    def __init__(self) -> None:
        self._ledger: Any = None

    def set_disposal_ledger(self, ledger: Any) -> None:
        self._ledger = ledger

    def register(self, decl: dict[str, Any], source_path: str = "") -> Callable[[], None]:
        """Declare one preset (same schema as config/prompts/<id>.yaml) and return its disposer.

        Validation happens in engine.prompt_presets.parse_preset when the preset is
        loaded, so a broken declaration surfaces as a load error for the nodes bound to it.
        """
        owner = self._ledger.current_owner() if self._ledger is not None else None
        if not isinstance(decl, dict):
            raise ValueError("prompt preset declaration must be a dict")
        pid = str(decl.get("id") or "").strip()
        if not pid:
            raise ValueError("prompt preset declaration missing id")
        existing = _DECLS.get(pid)
        if existing is not None and existing["owner"] != (owner or ""):
            raise ValueError(f"prompt preset {pid!r} already declared by plugin {existing['owner']!r}")
        data = dict(decl)
        data["id"] = pid
        if existing is not None and existing["data"] == data:
            return lambda: None
        _DECLS[pid] = {"owner": owner or "", "data": data, "path": source_path or ""}

        def _dispose() -> None:
            current = _DECLS.get(pid)
            if current is not None and current["data"] is data:
                del _DECLS[pid]

        if self._ledger is not None:
            self._ledger.record(_dispose, key=("prompt_preset", pid))
        return _dispose
