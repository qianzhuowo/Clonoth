"""{{include:X}} 解析：本地文件优先，缺失用同目录 *.example.* 模板，都缺失替换为空并报告。"""
from __future__ import annotations

import logging
from pathlib import Path

from engine import prompt as prompt_mod
from engine.prompt import IncludeResolution, expand_includes, resolve_include


def _nodes(tmp_path: Path) -> Path:
    d = tmp_path / "config" / "nodes"
    d.mkdir(parents=True)
    return d


def test_local_file_wins_over_template(tmp_path, caplog):
    nodes = _nodes(tmp_path)
    (nodes / "_persona.md").write_text("LOCAL", encoding="utf-8")
    (nodes / "_persona.example.md").write_text("TEMPLATE", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="engine.prompt"):
        assert expand_includes("a {{include:_persona.md}} b", nodes) == "a LOCAL b"
    assert not caplog.records


def test_missing_local_uses_template_and_warns_with_both_paths(tmp_path, caplog):
    nodes = _nodes(tmp_path)
    (nodes / "sub").mkdir()
    (nodes / "sub" / "part.example.md").write_text("TEMPLATE {{include:_shared.md}}", encoding="utf-8")
    (nodes / "_shared.md").write_text("SHARED", encoding="utf-8")
    with caplog.at_level(logging.WARNING, logger="engine.prompt"):
        assert expand_includes("{{include:sub/part.md}}", nodes) == "TEMPLATE SHARED"
        expand_includes("{{include:sub/part.md}}", nodes)  # 同一结果每进程只记一次
    messages = [r.getMessage() for r in caplog.records]
    assert len(messages) == 1
    assert str((nodes / "sub" / "part.md").resolve()) in messages[0]
    assert str((nodes / "sub" / "part.example.md").resolve()) in messages[0]

    res = resolve_include(nodes, "sub/part.md")
    assert res.from_template and res.path == (nodes / "sub" / "part.example.md").resolve()


def test_unresolvable_include_becomes_empty_and_is_reported(tmp_path, caplog):
    nodes = _nodes(tmp_path)
    (tmp_path / "outside.md").write_text("SECRET", encoding="utf-8")
    (nodes / "loop.md").write_text("x{{include:loop.md}}", encoding="utf-8")
    seen: list[IncludeResolution] = []
    text = "a{{include:nope.md}}b{{include:../../outside.md}}c{{include:loop.md}}"
    out = expand_includes(text, nodes, on_resolve=seen.append)
    assert out == "abc" + "x" * (prompt_mod.INCLUDE_MAX_DEPTH + 1)
    errors = [r for r in seen if r.path is None]
    assert [r.name for r in errors] == ["nope.md", "../../outside.md", "loop.md"]
    assert "nope.example.md" in errors[0].error
    assert "{{include" not in out

    with caplog.at_level(logging.WARNING, logger="engine.prompt"):
        assert expand_includes("[{{include:gone.md}}]", nodes) == "[]"
    assert "gone.md" in caplog.records[0].getMessage()


def test_doctor_reports_template_as_warn_and_missing_as_error(tmp_path):
    # check_includes 不加载插件，可以在测试进程内直接调用
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "_doctor_under_test", Path(__file__).resolve().parents[1] / "scripts" / "doctor.py")
    doctor = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(doctor)
    nodes = _nodes(tmp_path)
    (nodes / "_persona.example.md").write_text("T", encoding="utf-8")

    class _Node:
        def __init__(self, prompt):
            self.prompt = prompt

    report = doctor.Report()
    doctor.check_includes(report, tmp_path, {
        "a": _Node("{{include:_persona.md}}"),
        "b": _Node([{"role": "system", "content": "{{include:missing.md}}"}]),
    })
    levels = {r["name"]: r["level"] for r in report.items}
    assert levels == {"nodes.a.include": "warn", "nodes.b.include": "error"}
