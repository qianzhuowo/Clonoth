"""providers.failure: the decision table, and retry delay from retry-after."""
from __future__ import annotations

from email.utils import format_datetime
from datetime import datetime, timezone

import httpx
import pytest

from providers.base import ProviderResponse, ToolCall
from providers.failure import classify, retry_delay
from providers.http_meta import http_failure, parse_retry_after, response_meta, transport_failure


def _fail(status, error="", **meta):
    return ProviderResponse(ok=False, status_code=status, error=error, provider_meta=meta)


@pytest.mark.parametrize("resp, kind, retry_same, try_next", [
    (transport_failure(httpx.ConnectError("refused")), "connection", True, True),
    (transport_failure(httpx.ReadTimeout("slow")), "timeout", True, True),
    (_fail(0, "x", failure_kind="deadline"), "deadline", True, True),
    (_fail(429, "Too Many Requests"), "rate_limit", True, True),
    (_fail(400, "upstream rate limit reached for key pool"), "rate_limit", True, True),
    (_fail(500, "boom"), "upstream", True, True),
    (_fail(503, "busy"), "upstream", True, True),
    (_fail(504, "gateway timeout"), "timeout", True, True),
    (_fail(200, "Overloaded"), "upstream", True, True),
    (ProviderResponse(ok=True, text="  "), "empty", True, True),
    (_fail(429, "Daily limit exceeded for model x"), "daily_quota", False, True),
    (_fail(400, "provider response failed: quota exhausted"), "daily_quota", False, True),
    (_fail(429, "Quota exceeded for metric GenerateRequestsPerDayPerProjectPerModel"), "daily_quota", False, True),
    (_fail(429, "You exceeded your current quota (insufficient_quota)"), "billing", False, True),
    (_fail(402, "Payment Required"), "billing", False, True),
    (_fail(403, "insufficient balance"), "billing", False, True),
    # Gateway spend cap (production 2026-12: 422 from a LiteLLM-style key budget).
    (_fail(422, "All relay-c/gemini-x error: ExceededBudget: User=u over budget. Spend=407.0, Budget=407.0"),
     "billing", False, True),
    (_fail(400, "Budget has been exceeded! Current cost: 10.2, Max budget: 10.0"), "billing", False, True),
    # Gateway relaying Vertex AI on an unbilled project (production 2026-12).
    (_fail(403, 'Vertex_aiException BadRequestError - {"error": {"code": 403, "message": "Access requires an '
                'eligible paid billing account in a supported region", "status": "PERMISSION_DENIED"}}'),
     "billing", False, True),
    (_fail(429, "x", failure_kind="cooldown"), "cooldown", False, True),
    (_fail(401, "invalid api key"), "auth", False, True),
    (_fail(404, "All relay-c/gemini-x error: Not Found"), "not_found", False, True),
    (_fail(403, "blocked by safety filter"), "content_policy", False, True),
    (_fail(200, "Upstream error (finish_reason=content_filter)"), "content_policy", False, True),
    (_fail(None, "Blocked by safety filter: SAFETY"), "content_policy", False, True),
    (_fail(200, "Upstream error (finish_reason=length)"), "bad_response", False, True),
    (_fail(200, "missing choices"), "bad_response", False, True),
    (_fail(200, "gateway error page (HTTP 400): Requests ending with a model turn are not supported."),
     "bad_response", False, True),
    (_fail(413, "payload"), "too_long", False, False),
    (_fail(400, "This model's maximum context length is 128000 tokens"), "too_long", False, False),
    (_fail(400, "bad request"), "invalid_request", False, False),
    (_fail(422, "unprocessable"), "invalid_request", False, False),
    (_fail(403, "forbidden"), "auth", False, False),
])
def test_decision_table(resp, kind, retry_same, try_next):
    f = classify(resp)
    assert (f.kind, f.retry_same, f.try_next) == (kind, retry_same, try_next)


def test_usable_reply_is_not_a_failure():
    assert classify(ProviderResponse(ok=True, text="hi")) is None
    assert classify(ProviderResponse(ok=True, tool_calls=[ToolCall(id="1", name="t", arguments={})])) is None


def test_former_fallback_cases():
    """Merged from test_fallback_retryable: which primary failures move on to the chain."""
    for code in (401, 402, 404, 429, 500, 503):
        assert classify(_fail(code, "All relay-c/gemini-x error: Not Found")).try_next
    assert classify(_fail(None)).try_next
    assert not classify(_fail(400, "bad request")).try_next
    assert not classify(_fail(403, "forbidden")).try_next
    assert classify(_fail(403, "blocked by safety filter")).try_next


def test_quota_on_400_is_not_retried_on_same_channel():
    f = classify(_fail(400, "provider response failed: quota exhausted"))
    assert f.kind == "daily_quota" and f.retry_same is False and f.try_next is True


def _response(status, headers=None, body=b"{}"):
    return httpx.Response(status, headers=headers or {}, content=body,
                          request=httpx.Request("POST", "https://example.invalid/v1"))


def test_http_meta_from_response():
    resp = _response(429, {"retry-after": "7", "x-request-id": "req-1", "content-type": "application/json"}, b"abc")
    meta = response_meta(resp)
    assert meta == {"status": 429, "retry_after": 7.0, "upstream_request_id": "req-1",
                    "content_type": "application/json", "body_bytes": 3}
    failed = http_failure(resp, "slow down")
    assert failed.status_code == 429 and failed.provider_meta["http"]["retry_after"] == 7.0
    assert classify(failed).retry_after_sec == 7.0


def test_http_meta_caps_header_values():
    meta = response_meta(_response(500, {"x-request-id": "r" * 1000}))
    assert len(meta["upstream_request_id"]) == 200


def test_transport_failure_shape():
    resp = transport_failure(httpx.ReadTimeout("slow"))
    assert resp.status_code == 0 and resp.provider_meta == {"transport_error": "ReadTimeout"}


def test_parse_retry_after_seconds_and_http_date():
    now = 1_800_000_000.0
    assert parse_retry_after("2", now=now) == 2.0
    date = format_datetime(datetime.fromtimestamp(now + 30, tz=timezone.utc), usegmt=True)
    assert parse_retry_after(date, now=now) == 30.0
    assert parse_retry_after("garbage", now=now) is None
    assert parse_retry_after("-5", now=now) == 0.0


def _delay(resp, attempt=1, max_wait=60.0):
    return retry_delay(classify(resp), attempt, initial=1.0, backoff=2.0, max_delay=30.0, max_wait=max_wait)


def test_retry_delay_backoff_and_retry_after():
    assert _delay(_fail(503)) == 1.0
    assert _delay(_fail(503), attempt=3) == 4.0
    assert _delay(_fail(503), attempt=10) == 30.0
    with_header = http_failure(_response(429, {"retry-after": "2"}), "slow")
    assert _delay(with_header) == 2.0
    now = 1_800_000_000.0
    date = format_datetime(datetime.fromtimestamp(now + 12, tz=timezone.utc), usegmt=True)
    meta = {"http": {"retry_after": parse_retry_after(date, now=now)}}
    assert _delay(_fail(429, "", **meta)) == 12.0


def test_retry_delay_beyond_max_wait_gives_up():
    long_wait = http_failure(_response(429, {"retry-after": "3600"}), "slow")
    assert _delay(long_wait, max_wait=60.0) is None


def test_no_delay_for_kinds_not_retried_on_same_channel():
    assert _delay(_fail(402, "Payment Required")) is None
    assert _delay(_fail(400, "bad request")) is None
