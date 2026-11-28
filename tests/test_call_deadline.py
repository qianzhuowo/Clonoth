"""engine.inference.call_deadline: pure clock tests."""
from __future__ import annotations

from engine.inference.call_deadline import CallDeadline
from providers.failure import classify


class Clock:
    def __init__(self):
        self.t = 100.0

    def __call__(self):
        return self.t


def test_first_output_timeout():
    clock = Clock()
    d = CallDeadline(first_output_sec=10, stall_sec=5, whole_sec=0, clock=clock)
    clock.t += 9.9
    assert d.expired() is None
    clock.t += 0.1
    assert d.expired() == "first_output"


def test_stall_after_output_and_touch_restarts():
    clock = Clock()
    d = CallDeadline(first_output_sec=10, stall_sec=5, whole_sec=0, clock=clock)
    clock.t += 8
    d.touch()
    clock.t += 4
    assert d.expired() is None          # first-output limit no longer applies
    d.touch()
    clock.t += 4.9
    assert d.expired() is None
    clock.t += 0.1
    assert d.expired() == "stall"


def test_whole_call_limit():
    clock = Clock()
    d = CallDeadline(first_output_sec=0, stall_sec=0, whole_sec=30, clock=clock)
    d.touch()
    clock.t += 30
    assert d.expired() == "total"


def test_zero_switches_limits_off():
    clock = Clock()
    d = CallDeadline(first_output_sec=0, stall_sec=0, whole_sec=0, clock=clock)
    clock.t += 10_000
    assert d.expired() is None
    d.touch()
    clock.t += 10_000
    assert d.expired() is None


def test_failure_response_is_a_deadline_failure():
    d = CallDeadline(first_output_sec=180, stall_sec=120, whole_sec=0, clock=Clock())
    resp = d.failure_response("first_output")
    assert not resp.ok and resp.status_code == 0
    assert resp.provider_meta == {"failure_kind": "deadline", "deadline_kind": "first_output", "deadline_sec": 180}
    f = classify(resp)
    assert (f.kind, f.retry_same, f.try_next) == ("deadline", True, True)
