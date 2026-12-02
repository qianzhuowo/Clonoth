"""tools/sci_calc.py: SPEC discovery and subprocess behavior (stdin JSON -> stdout JSON)."""
from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from toolbox.registry import _extract_tool_spec

ROOT = Path(__file__).resolve().parents[1]
TOOL = ROOT / "tools" / "sci_calc.py"

pytest.importorskip("sympy")


def _run(args: dict) -> tuple[int, dict]:
    env = {**os.environ, "PYTHONIOENCODING": "utf-8"}  # Windows pipes default to the locale codec
    proc = subprocess.run(
        [sys.executable, str(TOOL)],
        input=json.dumps(args), capture_output=True, text=True, encoding="utf-8", timeout=60,
        env=env, cwd=str(ROOT),
    )
    return proc.returncode, json.loads(proc.stdout.strip().splitlines()[-1])


def test_spec_is_discoverable():
    spec, _ = _extract_tool_spec(TOOL)
    assert spec and spec["name"] == "sci_calc"
    assert spec["input_schema"]["required"] == ["expr"]


def test_eval_returns_exact_and_numeric_value():
    rc, payload = _run({"expr": "2+3*4"})
    assert rc == 0 and payload["ok"] is True
    assert payload["data"]["value"] == "14"
    assert payload["data"]["numeric"] == 14.0


def test_solve_uses_var():
    rc, payload = _run({"expr": "y^2 - 4", "raw": "y**2 - 4", "mode": "solve", "var": "y"})
    assert rc == 0
    assert sorted(payload["data"]["solutions"]) == ["-2", "2"]


def test_unparseable_expression_fails_with_readable_result():
    rc, payload = _run({"expr": "\\frac{"})
    assert rc == 1 and payload["ok"] is False
    assert payload["data"]["result"].startswith("ERROR:")


def test_latex_input():
    pytest.importorskip("antlr4")
    rc, payload = _run({"expr": r"\frac{3}{7} + \frac{2}{5}"})
    assert rc == 0
    assert payload["data"]["value"] == "29/35"
