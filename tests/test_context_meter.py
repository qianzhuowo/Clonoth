from engine.context_window.meter import IMAGE_TOKENS, context_policy, estimate, message_tokens, text_tokens


def test_ascii_and_non_ascii_weights():
    assert text_tokens("a" * 300) == 100
    assert text_tokens("中" * 20) == 30
    assert text_tokens("ab中") == 1


def test_counts_tool_calls_images_and_skips_private_fields():
    plain = {"role": "assistant", "content": "x" * 30}
    with_meta = dict(plain, _meta={"usage": {"completion_tokens": 900}, "metadata": {"raw_parts": "y" * 9000}})
    assert message_tokens(with_meta) == message_tokens(plain)
    with_calls = dict(plain, tool_calls=[{"id": "c1", "function": {"name": "read_file", "arguments": "{}"}}])
    assert message_tokens(with_calls) > message_tokens(plain)
    image = {"role": "user", "content": [{"type": "image_url", "image_url": {"url": "data:" + "A" * 100000}}]}
    assert IMAGE_TOKENS <= message_tokens(image) < IMAGE_TOKENS + 20
    assert message_tokens({"tool_calls": [{"value": object()}]}) > 0


def test_message_objects_and_dicts_agree():
    from engine.conversation_store import Message

    stored = Message(id="m1", role="tool", content="result " * 50, tool_call_id="c1", name="grep",
                     meta={"usage": {"prompt_tokens": 1}}, source_task_id="t1")
    as_dict = {"role": "tool", "content": "result " * 50, "tool_call_id": "c1", "name": "grep",
               "_meta": {"source_task_id": "t1"}}
    assert message_tokens(stored) == message_tokens(as_dict)


def test_tools_are_counted_and_cache_tracks_in_place_edits():
    messages = [{"role": "user", "content": "hello " * 100}, {"role": "tool", "content": "z" * 3000}]
    tools = [{"type": "function", "function": {"name": "read_file", "parameters": {"type": "object"}}}]
    cache: dict = {}
    first = estimate(messages, cache=cache)
    assert first == estimate(messages) and len(cache) == 2
    assert estimate(messages, tools) > first
    messages[1]["content"] = "z" * 30
    assert estimate(messages, cache=cache) == estimate(messages) < first


def test_policy_defaults_come_from_runtime_defaults():
    policy = context_policy({})
    assert policy.compact_threshold == 256000 and policy.compact_keep_recent == 6
    assert context_policy({"engine": {"compact": {"threshold_tokens": 1000}}}).compact_threshold == 1000


# ---------------------------------------------------------------------------
#  Calibration
# ---------------------------------------------------------------------------

def test_calibration_uses_p90_or_latest_with_margin_and_clamps():
    from engine.context_window import meter

    assert meter.calibrated("s", 1000) == 1150  # cold
    for actual in [1000] * 8 + [2000]:
        meter.observe("s", 1000, actual)
    assert meter.calibrated("s", 1000) == int(1000 * 2.0 * 1.08)  # latest
    meter.observe("s", 1000, 1200)
    assert meter.calibrated("s", 1000) == int(1000 * 2.0 * 1.08)  # P90 of ten (2.0) > latest 1.2
    meter.observe("t", 1000, 900)
    assert meter.calibrated("t", 1000) == int(1000 * 0.9 * 1.08)
    meter.observe("u", 1000, 100_000)
    assert meter.calibrated("u", 1000) == int(1000 * 5.0 * 1.08)
    meter.observe("v", 100, 400)  # below 500 actual tokens: not a sample
    assert meter.calibrated("v", 1000) == 1150


def test_calibration_keeps_at_most_64_scopes_lru():
    from engine.context_window import meter

    for i in range(65):
        meter.observe(f"s{i}", 1000, 2000)
    assert "s0" not in meter._samples and len(meter._samples) == 64
    meter.observe("s1", 1000, 2000)
    meter.observe("new", 1000, 2000)
    assert "s1" in meter._samples and "s2" not in meter._samples


def test_restore_seeds_from_latest_same_scope_assistant_context():
    from engine.context_window import meter

    history = [
        {"role": "assistant", "content": "a", "_meta": {"context": {"est": 1000, "scope": "ch/m"},
                                                       "usage": {"prompt_tokens": 3000}}},
        {"role": "assistant", "content": "b", "_meta": {"context": {"est": 1000, "scope": "ch/m"},
                                                       "usage": {"prompt_tokens": 2000}}},
        {"role": "assistant", "content": "c", "_meta": {"context": {"est": 1000, "scope": "other/m"},
                                                       "usage": {"prompt_tokens": 4000}}},
    ]
    meter.restore("ch/m", history)
    assert list(meter._samples["ch/m"]) == [2.0]
    meter.restore("ch/m", history)  # already seeded: no second sample
    assert list(meter._samples["ch/m"]) == [2.0]
    stale = [{"role": "assistant", "content": "x", "_meta": {"context": {"est": 1000, "scope": "z/m"},
                                                             "usage": {"prompt_tokens": 2000, "_compacted_stale": True}}}]
    meter.restore("z/m", stale)
    assert "z/m" not in meter._samples


def test_llm_call_samples_successful_requests_and_records_request_context(tmp_path):
    import asyncio

    from engine.context_window import meter
    from engine.inference import llm_call
    from providers.base import ProviderResponse
    from test_llm_call_retry import FakeProvider, make_state

    provider = FakeProvider([ProviderResponse(ok=True, text="ok", status_code=200, usage={"prompt_tokens": 5000})])
    provider.cooldown_scope = "ch/m"
    ls = make_state(tmp_path, provider, messages=[{"role": "user", "content": "x" * 6000}])
    resp = asyncio.run(llm_call._call_llm_with_retry(ls, 0))
    assert resp.ok
    request = ls.plugin_data["context"]["request"]
    assert request["scope"] == "ch/m" and request["est"] > 1900
    assert list(meter._samples["ch/m"]) == [5000 / request["est"]]
