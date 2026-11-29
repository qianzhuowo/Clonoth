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
