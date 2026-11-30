"""clonoth_sdk.speech: the shared <tts> markup vectors and the synthesize call (offline)."""
from __future__ import annotations

import asyncio
import json
from dataclasses import asdict
from pathlib import Path

import httpx
import pytest

from clonoth_sdk import ClonothClient, speech
from clonoth_sdk.speech import SpeechSegment

CASES = json.loads((Path(__file__).parent / "data" / "tts_markup_cases.json").read_text(encoding="utf-8"))


@pytest.mark.parametrize("case", CASES, ids=[c["name"] for c in CASES])
def test_markup_vectors(case) -> None:
    display, segments = speech.parse_segments(case["input"])
    assert display == case["display"]
    assert [asdict(s) for s in segments] == case["segments"]


def test_fallback_text_drops_code_and_truncates() -> None:
    assert speech.fallback_text("看 `a.py`\n```\nx\n```\n好") == "看 a.py 好"
    assert speech.fallback_text("字" * 700) == "字" * 600 + "。"


def test_synthesize_sends_segment_fields_and_platform_format() -> None:
    seen: list[dict] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(json.loads(request.content))
        if seen[-1]["text"] == "bad":
            return httpx.Response(400, json={"detail": "voice"})
        return httpx.Response(200, json={"attachment": {"path": "data/tts/x.wav"}})

    client = ClonothClient("http://sup.test")
    client._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
    client._last_token = client._resolve_admin_token()

    async def run():
        ok = await speech.synthesize(client, SpeechSegment(text="嗨", voice="v", backend="mimo"),
                                     conversation_key="qq:1", format="wav")
        bad = await speech.synthesize(client, SpeechSegment(text="bad"), conversation_key="", format="")
        await client._client.aclose()
        return ok, bad

    ok, bad = asyncio.run(run())
    assert ok == {"path": "data/tts/x.wav"} and bad is None
    assert seen[0] == {"text": "嗨", "conversation_key": "qq:1", "voice": "v", "backend": "mimo", "format": "wav"}
    assert seen[1] == {"text": "bad", "conversation_key": "default"}
