"""supervisor/tts: TtsService config + limits, Mimo request shape, Ryza lifecycle, audio migration."""
from __future__ import annotations

import asyncio
import base64
import json
import types
from pathlib import Path

import httpx
import pytest
import yaml

from supervisor.config_store import ConfigStore
from supervisor.tts import SpeechRequest, TtsError, TtsService
from supervisor.tts.mimo import MimoSettings, MimoTts
from supervisor.tts.migration import migrate_config, strip_old_runtime_keys
from supervisor.tts.ryza_onnx import RyzaOnnxTts, RyzaSettings

MIMO = {"base_url": "http://mimo.test", "api_key": "k", "tts_voice": "v0", "tts_format": "wav"}


def run(coro):
    return asyncio.run(coro)


# ---- 1. from_config ----

def test_from_config_builds_only_configured_backends(tmp_path):
    svc = TtsService.from_config({"mimo": MIMO}, tmp_path)
    assert list(svc.backends) == ["mimo"] and svc.default == "mimo"
    assert [b["name"] for b in svc.describe()["backends"]] == ["mimo"]
    empty = TtsService.from_config({}, tmp_path)
    assert empty.backends == {} and empty.default == ""
    run(svc.aclose())


def test_from_config_rejects_default_that_is_not_configured(tmp_path):
    with pytest.raises(ValueError, match=r"audio\.tts\.default='ryza_onnx' but audio\.ryza_onnx"):
        TtsService.from_config({"tts": {"default": "ryza_onnx"}, "mimo": MIMO}, tmp_path)
    with pytest.raises(ValueError, match=r"audio\.ryza_onnx\.device"):
        TtsService.from_config({"ryza_onnx": {"device": "gpu"}}, tmp_path)


# ---- 2. limits, all in the service ----

class _Recorder:
    name = "fake"

    def __init__(self, limits):
        self.limits = limits
        self.calls: list[SpeechRequest] = []

    async def synthesize(self, req):
        from supervisor.tts import Speech
        self.calls.append(req)
        return Speech(audio=b"RIFF", mime_type="audio/wav", ext=".wav")

    async def aclose(self):
        pass


def _fake_service(tmp_path, **limits):
    from supervisor.tts import TtsLimits
    lim = TtsLimits(**{"max_chars": 5, "formats": ("wav",), "voices": ("a", "b"), "instruction_max": 0,
                       "default_voice": "a", "default_format": "wav", **limits})
    fake = _Recorder(lim)
    return TtsService(tmp_path, {"fake": fake}, "fake"), fake


@pytest.mark.parametrize("req, msg", [
    (SpeechRequest(text="toolong"), "too long"),
    (SpeechRequest(text="hi", voice="zz"), "unknown fake voice"),
    (SpeechRequest(text="hi", instruction="soft"), "does not support instruction"),
    (SpeechRequest(text="hi", format="mp3"), "does not support format"),
    (SpeechRequest(text="  "), "text is required"),
])
def test_limit_violations_are_400(tmp_path, req, msg):
    svc, fake = _fake_service(tmp_path)
    with pytest.raises(TtsError) as err:
        run(svc.synthesize(req))
    assert err.value.status == 400 and msg in err.value.message and fake.calls == []


def test_unknown_backend_400_and_no_backend_503(tmp_path):
    svc, _ = _fake_service(tmp_path)
    with pytest.raises(TtsError) as err:
        run(svc.synthesize(SpeechRequest(text="hi"), backend="mimo"))
    assert err.value.status == 400
    with pytest.raises(TtsError) as err:
        run(TtsService(tmp_path, {}, "").synthesize(SpeechRequest(text="hi")))
    assert err.value.status == 503


def test_instruction_length_and_defaults(tmp_path):
    svc, fake = _fake_service(tmp_path, instruction_max=3, voices=())
    with pytest.raises(TtsError, match="instruction too long"):
        run(svc.synthesize(SpeechRequest(text="hi", instruction="abcd")))
    out = run(svc.synthesize(SpeechRequest(text=" hi ", instruction="ab"), conversation_key="qq:1/2"))
    assert fake.calls[-1] == SpeechRequest(text="hi", voice="a", instruction="ab", format="wav")
    att = out["attachment"]
    assert att["path"].startswith("data/attachments/qq_1_2/tts_fake_") and (tmp_path / att["path"]).read_bytes() == b"RIFF"


# ---- 3. mimo ----

def test_mimo_request_body_and_decoding():
    seen = {}

    def handler(request: httpx.Request) -> httpx.Response:
        seen["url"] = str(request.url)
        seen["headers"] = request.headers
        seen["body"] = json.loads(request.content)
        audio = base64.b64encode(b"WAVDATA").decode()
        return httpx.Response(200, json={"choices": [{"message": {"audio": {"data": audio}}}]})

    backend = MimoTts(MimoSettings.from_mapping({**MIMO, "tts_model": "m-tts"}),
                      transport=httpx.MockTransport(handler))
    speech = run(backend.synthesize(SpeechRequest(text="你好", voice="v1", instruction="温柔", format="wav")))
    run(backend.aclose())
    assert speech.audio == b"WAVDATA" and speech.mime_type == "audio/wav" and speech.ext == ".wav"
    assert seen["url"] == "http://mimo.test/v1/chat/completions" and seen["headers"]["api-key"] == "k"
    assert seen["body"] == {
        "model": "m-tts",
        "messages": [{"role": "user", "content": "温柔"}, {"role": "assistant", "content": "你好"}],
        "audio": {"format": "wav", "voice": "v1"},
    }


def test_mimo_without_key_is_503_and_http_error_502():
    backend = MimoTts(MimoSettings.from_mapping({"api_key": ""}))
    with pytest.raises(TtsError) as err:
        run(backend.synthesize(SpeechRequest(text="x", voice="v", format="wav")))
    assert err.value.status == 503
    failing = MimoTts(MimoSettings.from_mapping(MIMO),
                      transport=httpx.MockTransport(lambda r: httpx.Response(500, text="boom")))
    with pytest.raises(TtsError) as err:
        run(failing.synthesize(SpeechRequest(text="x", voice="v", format="wav")))
    assert err.value.status == 502


def test_mimo_settings_resolve_env(monkeypatch):
    monkeypatch.setenv("MIMO_TEST_KEY", "secret")
    cfg = MimoSettings.from_mapping({"api_key": "${MIMO_TEST_KEY}", "tts_voice": ""})
    assert cfg.api_key == "secret" and cfg.tts_voice == "mimo_default"


# ---- 4. ryza ----

class _FakeEngine:
    active = 0
    max_active = 0

    def __init__(self, out_dir: Path):
        self.out_dir = out_dir
        self.calls = []

    def synthesize(self, **kw):
        import time
        _FakeEngine.active += 1
        _FakeEngine.max_active = max(_FakeEngine.max_active, _FakeEngine.active)
        time.sleep(0.02)
        _FakeEngine.active -= 1
        self.calls.append(kw)
        path = self.out_dir / f"out{len(self.calls)}.wav"
        path.write_bytes(b"RIFF" + kw["preset"].encode())
        return types.SimpleNamespace(path=str(path), metadata={"sr": 32000})


def _ryza(tmp_path, idle=30.0):
    built = []

    def factory(package_dir, settings, output_dir):
        output_dir.mkdir(parents=True, exist_ok=True)
        engine = _FakeEngine(output_dir)
        built.append(engine)
        return engine

    settings = RyzaSettings.from_mapping({"idle_unload_sec": idle})
    backend = RyzaOnnxTts(settings, package_dir=tmp_path / "pkg", output_dir=tmp_path / "data" / "tts" / "ryza_onnx",
                          engine_factory=factory)
    return backend, built


def test_ryza_serializes_and_deletes_temp_output(tmp_path):
    backend, built = _ryza(tmp_path)

    async def go():
        reqs = [SpeechRequest(text="你好", format="wav"), SpeechRequest(text="こんにちは", format="wav"),
                SpeechRequest(text="x", voice="whisper_cn", format="wav")]
        out = await asyncio.gather(*(backend.synthesize(r) for r in reqs))
        await backend.aclose()
        return out

    _FakeEngine.max_active = 0
    out = run(go())
    assert len(built) == 1 and _FakeEngine.max_active == 1
    assert [s.audio for s in out] == [b"RIFFnormal_cn", b"RIFFnormal_ja", b"RIFFwhisper_cn"]
    assert out[1].metadata["language"] == "ja"
    assert list((tmp_path / "data" / "tts" / "ryza_onnx").iterdir()) == []
    assert backend.limits.voices == ("normal_cn", "normal_ja", "whisper_cn", "whisper_ja")


def test_ryza_idle_unload_releases_engine(tmp_path):
    backend, built = _ryza(tmp_path, idle=0.05)

    async def go():
        await backend.synthesize(SpeechRequest(text="a", format="wav"))
        assert backend.loaded
        await asyncio.sleep(0.2)
        assert not backend.loaded
        await backend.synthesize(SpeechRequest(text="b", format="wav"))
        await backend.aclose()

    run(go())
    assert len(built) == 2


def test_ryza_missing_package_is_503(tmp_path):
    backend = RyzaOnnxTts.from_config({"package_dir": str(tmp_path / "nope")}, tmp_path)
    with pytest.raises(TtsError) as err:
        run(backend.synthesize(SpeechRequest(text="a", format="wav")))
    assert err.value.status == 503


# ---- 5. migration ----

def _runtime(pm):
    return {"supervisor": {"process_manager": pm}}


def test_migration_moves_mimo_and_installed_ryza(tmp_path):
    (tmp_path / "pkg" / "runtime").mkdir(parents=True)
    (tmp_path / "pkg" / "runtime" / "engine.py").write_text("", encoding="utf-8")
    data, changed = migrate_config(
        {"version": 1, "mimo_audio": {"api_key": "${MIMO_API_KEY}"}},
        root=tmp_path, environ={},
        runtime_cfg=_runtime({"tts_backend": "mimo", "local_onnx_tts_path": "pkg", "local_onnx_tts_provider": "cpu"}),
    )
    assert changed and "mimo_audio" not in data
    assert data["audio"] == {
        "tts": {"default": "mimo"},
        "mimo": {"api_key": "${MIMO_API_KEY}"},
        "ryza_onnx": {"package_dir": "pkg", "device": "cpu", "default_voice": "normal_cn", "seed": 1234,
                      "idle_unload_sec": 30.0},
    }
    again, changed_again = migrate_config(data, root=tmp_path, environ={}, runtime_cfg=_runtime({}))
    assert not changed_again and again == data


def test_migration_skips_ryza_without_package(tmp_path):
    data, changed = migrate_config({"mimo_audio": {"tts_voice": "v"}}, root=tmp_path, environ={},
                                   runtime_cfg=_runtime({}))
    # old default backend was ryza_onnx; it is not installed here, so mimo becomes the default
    assert changed and data["audio"] == {"tts": {"default": "mimo"}, "mimo": {"tts_voice": "v"}}
    TtsService.from_config(data["audio"], tmp_path)


def test_config_store_migrates_once_with_backup(tmp_path):
    (tmp_path / "data").mkdir()
    (tmp_path / "config").mkdir()
    cfg = tmp_path / "data" / "config.yaml"
    original = yaml.safe_dump({"version": 1, "mimo_audio": {"base_url": "http://m", "api_key": "k", "tts_voice": "v"}})
    cfg.write_text(original, encoding="utf-8")
    local = tmp_path / "config" / "runtime.local.yaml"
    local.write_text("supervisor:\n  process_manager:\n    # keep\n    tts_backend: mimo\n"
                     "    local_onnx_tts_seed: 7\n    spawn_napcat: true\n", encoding="utf-8")
    store = ConfigStore(path=cfg)
    saved = yaml.safe_load(cfg.read_text(encoding="utf-8"))
    assert "mimo_audio" not in saved and saved["audio"]["mimo"]["api_key"] == "k"
    assert saved["audio"]["tts"] == {"default": "mimo"}
    assert not any(c.get("base_url") == "http://m" for c in saved.get("channels") or [])
    assert (tmp_path / "data" / "config.yaml.bak-audio").read_text(encoding="utf-8") == original
    assert local.read_text(encoding="utf-8") == "supervisor:\n  process_manager:\n    # keep\n    spawn_napcat: true\n"
    before = cfg.read_text(encoding="utf-8")
    store.reload()
    assert cfg.read_text(encoding="utf-8") == before
    assert store.get_mimo_settings().tts_voice == "v"
    assert strip_old_runtime_keys(tmp_path) is False
