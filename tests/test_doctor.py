"""scripts/doctor.py：以子进程运行（插件声明节点是进程级全局表，不能污染测试进程）。"""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
DOCTOR = ROOT / "scripts" / "doctor.py"


def _doctor(*args: str) -> tuple[int, list[dict]]:
    proc = subprocess.run(
        [sys.executable, str(DOCTOR), "--json", *args],
        capture_output=True, text=True, encoding="utf-8", timeout=300,
    )
    report = json.loads(proc.stdout)
    return proc.returncode, report["checks"]


def _errors(checks: list[dict]) -> dict[str, str]:
    return {c["name"]: c["detail"] for c in checks if c["level"] == "error"}


def test_reports_missing_delegate_and_unknown_channel(tmp_path):
    config = "version: 1\nchannels:\n  - {id: main, type: openai, base_url: http://127.0.0.1:1/v1, api_key: \"${K}\", model: m}\n"
    (tmp_path / "config.example.yaml").write_text(config, encoding="utf-8")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config.yaml").write_text(
        config + "node_models:\n  t.lead: {channel: nope}\nfallbacks:\n  image: [{channel: gone}]\n", encoding="utf-8")
    nodes = tmp_path / "config" / "nodes"
    nodes.mkdir(parents=True)
    (nodes / "t.lead.yaml").write_text(
        "id: t.lead\ntype: ai\ndelegate_targets:\n  - t.ghost\n", encoding="utf-8")
    (nodes / "t.old.yaml").write_text("id: t.old\ntype: ai\nprompt: hi\n", encoding="utf-8")
    prompts = tmp_path / "config" / "prompts"
    prompts.mkdir(parents=True)
    (prompts / "t.lead.example.yaml").write_text(
        "id: t.lead\nentries:\n  - {id: main, fragment: gone}\n  - {slot: history}\n", encoding="utf-8")

    code, checks = _doctor("--root", str(tmp_path))
    errors = _errors(checks)

    assert code == 1
    assert "t.lead" in errors["delegates.t.ghost"]
    assert "渠道不存在：nope" in errors["channels.nodes"] and "t.lead" in errors["channels.nodes"]
    assert "gone" in errors["channels.fallback.image.gone"]
    assert "片段 gone 不存在" in errors["nodes.t.lead.preset"]
    assert "migrate_prompts_to_presets.py" in errors["nodes.t.old"]
    # 节点文件不能被 migrate 改写
    assert "delegate_targets" in (nodes / "t.lead.yaml").read_text(encoding="utf-8")


def test_repository_has_no_errors():
    # 与 scripts/check.py 的 nodes 组同一口径：只查入库内容，不受开发机 data/config.yaml 影响。
    code, checks = _doctor("--root", str(ROOT), "--config", "config.example.yaml")
    assert _errors(checks) == {}
    assert code == 0
