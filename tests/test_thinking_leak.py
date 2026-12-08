"""Leaked thinking in the visible reply is moved to reasoning; normal replies are untouched.

Samples are production replies (abridged, face names neutralised), one per shape.
"""
from __future__ import annotations

import asyncio

import pytest

from providers.base import ProviderResponse, ToolCall

from engine.thinking_leak import (
    LOCATE_PROMPT, apply_snippet, clean_response, find_leak, provider_locator, split_text,
)

GATEWAY = "\u09bf\u09b0thinking\nLet's follow the formatting rules!</body>\u8001\u5927\uff0c\u7ed3\u8bba\u662f\u8fd9\u6837"

# Bare marker line, then the reply (89 of 97 production samples).
MARKER_ONLY = "🧠💭\n好家伙，昨天晚饭手撕鸡今天早饭小笼包[表情:指指点点][SPLIT]二少这是要把食堂吃穿"
# Header line alone, then the reply (seq 6943).
LEAK_6943 = "思考过程\n阿巴阿巴，玛卡巴卡[表情:打招呼][SPLIT]老大晚上好呀，这是在测试我有没有睡着吗~"
# Thought and reply on the same line (seq 7376).
LEAK_7376 = ("思考过程：\n老大说“今天抽卡快到大保底了”。这是日常闲聊/抽卡吐槽。\n用亲近活泼的语气安慰老大，"
             "用 `[SPLIT]` 分段，穿插1~2个可用表情（比如 `摸摸头`、`抽卡嘛重在参与` 等）。摸摸老大，先别慌，"
             "大保底在手说明马上就能稳稳接回家了 [表情:摸摸头][SPLIT]老大这是在抽哪个池子呀 [表情:抽卡嘛重在参与]")
REPLY_7376 = "摸摸老大，先别慌，大保底在手说明马上就能稳稳接回家了 [表情:摸摸头][SPLIT]老大这是在抽哪个池子呀 [表情:抽卡嘛重在参与]"
# English thought paragraph running into the reply.
SAME_LINE_EN = ("🧠 **Thought Process:**\n\nThe planner generated the image. Let's make sure I use `[表情:...]` "
                "(e.g. `[表情:加油好耶]`).画好啦老大，这次丝滑出图[表情:蹦蹦跳跳][SPLIT]快看看合不合心意~")
# Numbered plan with a draft, then the final reply with no separator (the draft repeats its opening).
DRAFT_THEN_REPLY = ("🧠Thinking Process:\n\n1.  **Understand the User:**\n    *   Message: munching sounds.\n\n"
                    "3.  **Drafting:**\n    早啊二少！不是，你昨天一盒肠粉吃半小时[表情:惊讶]早啊二少！不是，你昨天一盒肠粉吃了半小时都剩个尾巴[表情:惊讶]")
# Header with the thought inline, a blank line, then the reply.
INLINE_THEN_BLANK = "思考: Let's immediately reply without leaking any thought text!\n\n呜，我错了我错了老大[表情:被敲打]"
# The whole text is thinking; the reply is in the finish call.
THOUGHT_WITH_FINISH = "思考过程：\n老大问：“什么是lite版本”\n这是一个软件常识问题。\n要点：\n1. **先给结论**\n\n直接调用 `finish` 工具回复老大。"

# The words in mid-text or without a colon are ordinary replies.
CLEAN = (
    "思维链很重要，但别发给我",
    "思维过程（草稿）我就不发了",
    "老大，思维链：就是一步步推理",
    "原来是炸酱面，是我眼拙 [表情:思考失败][SPLIT]不过二少你自己说全炫完了",
    "[表情:思考失败]刚才那下没转过来",
    "思考一下再告诉你",
    "思考过程不用发给你看啦",
    "老大，思考过程：没有",
    "Thinking about it, the answer is 42.",
    "脑子转不过来了 🧠",
    "Overthinking\n</body> is fine",
    "\u95ed\u5408\u6807\u7b7e\u5199\u5728\u6700\u540e\uff1a</body></html>",
    "```html\n<body>\n</body>\n```",
    "thinking about it, </body> closes the body",
)


def _run(coro):
    return asyncio.run(coro)


def _snippet(answer):
    async def locate(body):
        return answer
    return locate


# ── deterministic shapes ──

def test_gateway_shape_is_split_at_body_marker():
    assert _run(split_text(GATEWAY)) == ("Let's follow the formatting rules!", "\u8001\u5927\uff0c\u7ed3\u8bba\u662f\u8fd9\u6837")


def test_old_tag_shape_and_marker_inside_code():
    assert _run(split_text("<thinking>\nplan\n</thinking>\n\nanswer")) == ("plan", "answer")
    text = "\u09bf\u09b0thinking\nThe user asks about `</body>` and\n```\n</body>\n```\nok</body>Real answer"
    thought, reply = _run(split_text(text))
    assert reply == "Real answer" and "`</body>`" in thought
    assert _run(split_text("<thinking>\nstill planning")) == ("still planning", "")


def test_bare_marker_line_is_dropped_without_a_locator():
    assert _run(split_text(MARKER_ONLY)) == ("", MARKER_ONLY.split("\n", 1)[1])
    assert _run(split_text("  💭 **\n\n正文")) == ("", "正文")


def test_marker_glued_to_the_text():
    # Production after 416e9d2: the marker sits right before the reply, or before a
    # plan written next to a tool call.
    assert _run(split_text("💭当然记得你这个拟态火腿泡面啦 [表情:打招呼]")) == ("", "当然记得你这个拟态火腿泡面啦 [表情:打招呼]")
    assert _run(split_text("🧠 明智之举！")) == ("", "明智之举！")
    assert _run(split_text("💭调用 search_web 搜一下。", has_calls=True)) == ("调用 search_web 搜一下。", "")


def test_text_next_to_tool_calls_is_all_thought():
    assert _run(split_text(THOUGHT_WITH_FINISH, has_calls=True)) == (THOUGHT_WITH_FINISH.split("\n", 1)[1], "")


@pytest.mark.parametrize("text", CLEAN)
def test_ordinary_replies_are_untouched(text):
    assert find_leak(text) is None and find_leak(text, has_calls=True) is None


# ── shapes without a reliable boundary: the locator names the start, the host cuts ──

@pytest.mark.parametrize("text,answer,reply", [
    (LEAK_7376, "摸摸老大，先别慌，大保底在手", REPLY_7376),
    (LEAK_6943, "阿巴阿巴，玛卡巴卡", LEAK_6943.split("\n", 1)[1]),
    (SAME_LINE_EN, "画好啦老大，这次丝滑出图", "画好啦老大，这次丝滑出图[表情:蹦蹦跳跳][SPLIT]快看看合不合心意~"),
    (DRAFT_THEN_REPLY, "早啊二少！不是，你昨天一盒肠粉吃", "早啊二少！不是，你昨天一盒肠粉吃了半小时都剩个尾巴[表情:惊讶]"),
    (INLINE_THEN_BLANK, "“呜，我错了我错了老大”", "呜，我错了我错了老大[表情:被敲打]"),
])
def test_locator_snippet_cuts_only_the_prefix(text, answer, reply):
    thought, got = _run(split_text(text, locate=_snippet(answer)))
    assert got == reply and text.endswith(got)
    assert (thought == "") == (text is LEAK_6943)  # 6943 has nothing but the header


@pytest.mark.parametrize("answer", [
    "摸摸老大，大保底稳了",          # rewritten, not in the text
    "",                              # nothing
    "老",                            # too short to trust
    None,                            # call failed
])
def test_unusable_locator_answer_removes_only_the_header(answer):
    assert _run(split_text(LEAK_7376, locate=_snippet(answer))) == ("", LEAK_7376.split("\n", 1)[1])


def test_locator_none_means_all_thought_and_errors_fall_back():
    assert _run(split_text(LEAK_7376, locate=_snippet("NONE")))[1] == ""

    async def broken(body):
        raise RuntimeError("down")
    assert _run(split_text(LEAK_6943, locate=broken)) == ("", LEAK_6943.split("\n", 1)[1])
    assert _run(split_text(LEAK_6943)) == ("", LEAK_6943.split("\n", 1)[1])


def test_apply_snippet_takes_the_last_occurrence():
    leak = find_leak(DRAFT_THEN_REPLY)
    thought, reply = apply_snippet(leak, "早啊二少！")
    assert reply.startswith("早啊二少！不是，你昨天一盒肠粉吃了") and "Drafting" in thought


# 思维 headers (production, after e880910): alone on a line, with a parenthetical, inline.
CHAIN_LINE = "思维链\n草，那个包装袋反光晃眼，我居然看成不锈钢勺子了 [表情:思考失败]"
NOTE_HEADER = ("思维过程（不要写进正文）：群友说看见你的脑子了，现在只在思考块里思考。\n\n"
               "回复内容：直接吐槽。不准看快闭眼 [表情:红温了]")
SELF_REMINDER = ("思维过程：注意模型自带思考块，不要在回复正文开头再写“思维过程：”了！直接输出回复正文！"
                 "哼哼，少搁这儿跟我争宠套近乎 [表情:得意]")


def test_chain_headers():
    assert _run(split_text(CHAIN_LINE)) == ("", CHAIN_LINE.split("\n", 1)[1])
    assert _run(split_text("思维链")) == ("", "")
    thought, reply = _run(split_text(NOTE_HEADER, locate=_snippet("不准看快闭眼")))
    assert reply == "不准看快闭眼 [表情:红温了]" and thought.startswith("群友说")
    thought, reply = _run(split_text(SELF_REMINDER, locate=_snippet("哼哼，少搁这儿")))
    assert reply == "哼哼，少搁这儿跟我争宠套近乎 [表情:得意]" and "模型自带思考块" in thought


def test_inline_header_whose_reply_starts_at_the_colon_is_kept():
    text = "思维链：就是让模型一步步推理再作答"
    assert _run(split_text(text, locate=_snippet("就是让模型一步步"))) is None


# Production 2026-12 (gateway relay): header word + space, "thought"
# relay line, "思考中…" header. None has a separator: the locator names the reply.
SPACED = ("思考过程 Let's reply cleanly to UserR without outputting any \"思考过程...\" in the text!]]>\n"
          "[at:UserR] 你要的紫色主题出炉啦[SPLIT]这波够顶了吧")
THOUGHT_RELAY = ("\uc9c0\uc5b4thought\n Let's make sure no internal thought text is leaked!"
                 "怪不得前几天二少你又是额头冒痘[表情:摸摸头]")
THINKING_NOW = "思考中... 用户纠正说是火腿扒。搞笑认错。草，我一眼瞄到大脆鸡扒[表情:思考失败]"


@pytest.mark.parametrize("text,answer,reply", [
    (SPACED, "[at:UserR] 你要的紫色", "[at:UserR] 你要的紫色主题出炉啦[SPLIT]这波够顶了吧"),
    (THOUGHT_RELAY, "怪不得前几天二少", "怪不得前几天二少你又是额头冒痘[表情:摸摸头]"),
    (THINKING_NOW, "草，我一眼瞄到", "草，我一眼瞄到大脆鸡扒[表情:思考失败]"),
    ("大脑飞速旋转思考中... 选第二张！", "选第二张！", "选第二张！"),
])
def test_spaced_relay_and_ellipsis_headers(text, answer, reply):
    thought, got = _run(split_text(text, locate=_snippet(answer)))
    assert got == reply and text.endswith(got)
    # without a locator only the header goes, never the reply
    assert _run(split_text(text))[1].endswith(reply)


@pytest.mark.parametrize("text", [
    "思考一下 再告诉你", "思考... 我想想", "Thinking about it, the answer is 42.",
    "thought so", "思维链很重要",
])
def test_new_shapes_leave_ordinary_replies(text):
    assert find_leak(text) is None


# ── one response: text and reply tool texts, into reasoning ──

def test_clean_response_moves_thought_into_reasoning():
    resp = ProviderResponse(ok=True, text=GATEWAY, reasoning="native")
    assert _run(clean_response(resp)) is True
    assert resp.text == "\u8001\u5927\uff0c\u7ed3\u8bba\u662f\u8fd9\u6837"
    assert resp.reasoning == "native\n\nLet's follow the formatting rules!"
    assert resp.provider_meta["_leaked_thinking_moved"] is True

    plain = ProviderResponse(ok=True, text="hello")
    assert _run(clean_response(plain)) is False and plain.text == "hello" and plain.reasoning is None


def test_clean_response_text_with_finish_and_finish_text():
    finish = ToolCall(id="c1", name="finish", arguments={"text": LEAK_7376})
    resp = ProviderResponse(ok=True, text=THOUGHT_WITH_FINISH, tool_calls=[finish])
    assert _run(clean_response(resp, locate=_snippet("摸摸老大，先别慌"))) is True
    assert resp.text == ""
    assert resp.tool_calls[0].arguments["text"] == REPLY_7376
    assert "lite版本" in resp.reasoning and "抽卡吐槽" in resp.reasoning


def test_provider_locator_is_one_plain_call_with_usage():
    class FakeProvider:
        def __init__(self):
            self.calls = []

        async def chat(self, messages, tools=None):
            self.calls.append((messages, tools))
            return ProviderResponse(ok=True, text="摸摸老大，先别慌", usage={"total_tokens": 7})

    provider, usage = FakeProvider(), []
    resp = ProviderResponse(ok=True, text=LEAK_7376)
    assert _run(clean_response(resp, locate=provider_locator(provider, usage.append))) is True
    assert resp.text == REPLY_7376
    (messages, tools), = provider.calls
    assert tools is None and messages[0]["content"] == LOCATE_PROMPT
    assert messages[1]["content"] == LEAK_7376.split("\n", 1)[1]
    assert usage == [{"total_tokens": 7}]


def test_deterministic_shapes_never_call_the_locator():
    async def must_not(body):
        raise AssertionError("locator called")
    for text in (MARKER_ONLY, GATEWAY, *CLEAN):
        _run(clean_response(ProviderResponse(ok=True, text=text), locate=must_not))
