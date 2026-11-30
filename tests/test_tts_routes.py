"""/v1/audio/tts/backends, /v1/audio/synthesize and /v1/config/audio over the real app."""
from __future__ import annotations

from pathlib import Path

import pytest
import yaml
from starlette.testclient import TestClient

HEADERS = {"Authorization": "Bearer t"}


@pytest.fixture
def app_state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch):
    import supervisor.auth as auth
    from supervisor.api import create_app
    from supervisor.config_store import ConfigStore
    from supervisor.eventlog import EventLog
    from supervisor.policy import PolicyEngine
    from supervisor.state import SupervisorState

    monkeypatch.setattr(auth, "get_admin_token", lambda: "t")
    (tmp_path / "data").mkdir()
    (tmp_path / "data" / "config.yaml").write_text(yaml.safe_dump({
        "version": 1, "audio": {"tts": {"default": "mimo"}, "mimo": {"api_key": "", "tts_voice": "v0"}},
    }), encoding="utf-8")
    state = SupervisorState(
        workspace_root=tmp_path, eventlog=EventLog(tmp_path / "events.jsonl", run_id="r"),
        policy=PolicyEngine(workspace_root=tmp_path),
    )
    cs = ConfigStore(path=tmp_path / "data" / "config.yaml")
    return create_app(state=state, process_manager=None, config_store=cs), state, cs.path


def test_backends_and_synthesize_errors(app_state) -> None:
    app, _state, _path = app_state
    with TestClient(app) as client:
        info = client.get("/v1/audio/tts/backends", headers=HEADERS).json()
        assert info["default"] == "mimo"
        assert [(b["name"], b["default_voice"], b["voices"]) for b in info["backends"]] == [("mimo", "v0", [])]
        r = client.post("/v1/audio/synthesize", headers=HEADERS, json={"text": "hi", "backend": "ryza_onnx"})
        assert r.status_code == 400 and "not configured" in r.json()["detail"]
        r = client.post("/v1/audio/synthesize", headers=HEADERS, json={"text": "hi"})
        assert r.status_code == 503 and "api_key" in r.json()["detail"]


def test_config_audio_update_audits_and_reconfigures(app_state) -> None:
    app, state, path = app_state
    with TestClient(app) as client:
        r = client.post("/v1/config/audio", headers=HEADERS, json={"default": "ryza_onnx"})
        assert r.status_code == 400 and "audio.ryza_onnx is not configured" in r.json()["detail"]
        r = client.post("/v1/config/audio", headers=HEADERS,
                        json={"default": "ryza_onnx", "ryza_onnx": {"device": "cpu", "package_dir": "pkg"}})
        assert r.status_code == 200, r.text
        body = r.json()
        assert body["default"] == "ryza_onnx" and body["ryza_onnx"]["device"] == "cpu"
        assert body["mimo"]["api_key_present"] is False
        info = client.get("/v1/audio/tts/backends", headers=HEADERS).json()
        assert info["default"] == "ryza_onnx" and {b["name"] for b in info["backends"]} == {"mimo", "ryza_onnx"}
        r = client.post("/v1/config/audio", headers=HEADERS, json={"default": "mimo", "remove": ["ryza_onnx"]})
        assert r.status_code == 200 and r.json()["ryza_onnx"] is None
    saved = yaml.safe_load(path.read_text(encoding="utf-8"))
    assert set(saved["audio"]) == {"tts", "mimo"}
    events = [e for e in state.eventlog.iter_after(0) if e["type"] == "config_changed"]
    keys = {c["key"] for e in events for f in e["payload"]["files"] for c in f["changes"]}
    assert "audio.ryza_onnx.device" in keys or "audio.ryza_onnx" in keys
