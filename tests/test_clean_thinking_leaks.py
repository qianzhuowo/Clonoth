"""scripts/clean_thinking_leaks.py: stored replies and group-context Bot lines, any content shape."""
from __future__ import annotations

import asyncio
import json
from pathlib import Path

from scripts import clean_thinking_leaks as ctl

REPLY = "画好啦老大，这次丝滑出图[表情:蹦蹦跳跳][SPLIT]快看看合不合心意~"
IMAGE = {"type": "image_url", "image_url": {"url": "data:image/png;base64,AAAA"}}
# The record compacts the reply to one line and rewrites face markers.
POLLUTED_RECORD = ("【群聊上下文记录】\n[17:14] 甲(U1): 再试试画一张\n"
                   "[17:15] Bot: 🧠 Thought Process: The planner generated the image. Let's use a face."
                   "画好啦老大，这次丝滑出图[表情包: 蹦蹦跳跳] 快看看合不合心意~\n"
                   "[17:16] Bot: 🧠Thinking Process: 1. Understand the User & Context: User: 乙…\n"
                   "[17:17] 甲(U1): 好看")


def _write(root: Path, rows: list[dict]) -> Path:
    path = root / "data" / "conversations" / "s1.jsonl"
    path.parent.mkdir(parents=True)
    path.write_text("".join(json.dumps(r, ensure_ascii=False) + "\n" for r in rows), encoding="utf-8")
    return path


def _rows(path: Path) -> list[dict]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines() if line.strip()]


def test_list_content_is_cleaned_for_user_and_assistant(tmp_path):
    path = _write(tmp_path, [
        {"id": "1", "role": "user", "content": [{"type": "text", "text": POLLUTED_RECORD}, IMAGE]},
        {"id": "2", "role": "assistant", "content": REPLY},  # cleaned by an earlier run
        {"id": "3", "role": "assistant", "content": [{"type": "text", "text": "🧠💭\n好家伙，晚饭手撕鸡"}, IMAGE]},
        {"id": "4", "role": "tool", "content": "思考过程：工具输出不动"},
    ])
    files, items = asyncio.run(ctl.plan(tmp_path, None))
    assert [(i.where, i.action) for i in items] == [
        ("line 3 content[0]", "剥离"),
        ("line 1 群聊上下文 Bot 行（content[0]）", "剥离"),
        ("line 1 群聊上下文 Bot 行（content[0]）", "整行删除"),
    ]
    ctl.apply(tmp_path, files)
    user, reply, assistant, tool = _rows(path)
    assert user["content"][1] == IMAGE
    assert user["content"][0]["text"] == ("【群聊上下文记录】\n[17:14] 甲(U1): 再试试画一张\n"
                                          "[17:15] Bot: 画好啦老大，这次丝滑出图[表情包: 蹦蹦跳跳] 快看看合不合心意~\n"
                                          "[17:17] 甲(U1): 好看")
    assert reply["content"] == REPLY
    assert assistant["content"] == [{"type": "text", "text": "好家伙，晚饭手撕鸡"}, IMAGE]
    assert tool["content"] == "思考过程：工具输出不动"


def test_string_content_and_reruns_find_nothing(tmp_path):
    path = _write(tmp_path, [
        {"id": "1", "role": "user", "content": POLLUTED_RECORD},
        {"id": "2", "role": "assistant", "content": "🧠 **Thought Process:**\n\nplan." + REPLY, "meta": {"reasoning": "r"}},
        {"id": "3", "role": "assistant", "content": "思考过程：\n要点", "tool_calls": [
            {"id": "c", "name": "finish", "arguments": {"text": "正文"}}]},
        {"id": "4", "role": "assistant", "content": "思考一下再告诉你"},
    ])

    async def locate(body):
        return "画好啦老大，这次丝滑出图"
    files, items = asyncio.run(ctl.plan(tmp_path, locate))
    assert [i.action for i in items] == ["剥离", "剥离", "剥离", "整行删除"]
    ctl.apply(tmp_path, files)
    _, located, with_call, plain = _rows(path)
    assert located["content"] == REPLY and located["meta"]["reasoning"] == "r\n\nplan."
    assert with_call["content"] == "" and with_call["meta"]["reasoning"] == "要点"
    assert plain["content"] == "思考一下再告诉你"
    assert asyncio.run(ctl.plan(tmp_path, locate)) == ([], [])


def test_thought_only_message_is_deleted(tmp_path):
    path = _write(tmp_path, [
        {"id": "1", "role": "assistant", "content": [{"type": "text", "text": "思考过程：\n全是思考"}]},
        {"id": "2", "role": "assistant", "content": "下一条"},
        {"id": "3", "role": "assistant", "content": "思维链"},
    ])

    async def locate(body):
        return "NONE"
    files, items = asyncio.run(ctl.plan(tmp_path, locate))
    assert [i.action for i in items] == ["整条删除", "整条删除"]
    ctl.apply(tmp_path, files)
    assert [r["id"] for r in _rows(path)] == ["2"]


def test_compacted_chain_bot_line_is_cut_at_the_stored_reply(tmp_path):
    reply = "草，那个包装袋反光晃眼，我居然看成不锈钢勺子了 [表情:思考失败]"
    path = _write(tmp_path, [
        {"id": "1", "role": "assistant", "content": "思维链\n" + reply},
        {"id": "2", "role": "user", "content": "【群聊上下文记录】\n[12:23] Bot: 思维链 草，那个包装袋反光晃眼，我居然看成不锈钢勺子了 [表情包: 思考失败]\n"
                                              "[12:24] Bot: 思考 一下再说\n"
                                              "[12:25] Bot: 💭得嘞老大，这就开画"},
    ])
    files, items = asyncio.run(ctl.plan(tmp_path, None))
    assert [i.action for i in items] == ["剥离", "剥离", "剥离"]
    ctl.apply(tmp_path, files)
    assistant, user = _rows(path)
    assert assistant["content"] == reply
    assert user["content"].endswith("[12:23] Bot: 草，那个包装袋反光晃眼，我居然看成不锈钢勺子了 [表情包: 思考失败]\n"
                                     "[12:24] Bot: 思考 一下再说\n[12:25] Bot: 得嘞老大，这就开画")
