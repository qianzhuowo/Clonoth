"""QQ replies keep code blocks verbatim: one fence splitter (clonoth_sdk.markdown_code) for layout, emoji and speech."""
from __future__ import annotations

import asyncio
from pathlib import Path

import pytest

import clonoth_qq_behavior as qqb
from _onebot_runtime import load_runtime
from clonoth_sdk.markdown_code import find_fences, split_fences

PY_BLOCK = (
    "```python\n"
    "class Greeter:\n"
    "    def __init__(self, *names, **opts):\n"
    "        # 注释保留 [表情:开心]\n"
    "        self.names = names\n"
    "\n"
    "    def hi(self):\n"
    "        return f\"**{self.names[0]}** _x_ [at:123]\"\n"
    "```"
)


@pytest.fixture
def runtime(monkeypatch: pytest.MonkeyPatch, tmp_path: Path):
    runtime = load_runtime(monkeypatch, tmp_path)

    async def no_faces(*args, **kwargs):
        return []

    monkeypatch.setattr(runtime.emoji_handler, "fetch_custom_face_details", no_faces)
    return runtime


def _segments(runtime, text: str) -> list[dict]:
    return asyncio.run(runtime.emoji_handler.process_emojis(text, None, []))


def _text(segments: list[dict]) -> str:
    return "".join(s["content"] for s in segments if s["type"] == "text")


def test_split_fences_rules() -> None:
    text = "a\n```py\nx\n```\nb\n~~~\n*y*\n~~~~\nc"
    assert split_fences(text) == [("a\n", False), ("```py\nx\n```", True), ("\nb\n", False), ("~~~\n*y*\n~~~~", True), ("\nc", False)]
    assert "".join(p for p, _ in split_fences(text)) == text
    # 关闭行要同字符、不短于开头；未闭合到结尾
    assert split_fences("````\n```\nz") == [("````\n```\nz", True)]
    assert find_fences("```\nx")[0].closed is False
    # 不是围栏：反引号开头行的 info 里有反引号、缩进 4 格
    assert split_fences("```a`b\nx") == [("```a`b\nx", False)]
    assert split_fences("    ```\nx\n    ```") == [("    ```\nx\n    ```", False)]
    assert split_fences("   ```\r\nx\r\n```\r\n") == [("   ```\r\nx\r\n```\r", True), ("\n", False)]


def test_python_block_is_sent_verbatim_and_prose_around_it_is_cleaned(runtime) -> None:
    text = f"看这段 **示例** [表情:开心]：\n{PY_BLOCK}\n\n## 说明\n用 `hi()` 打招呼 [at:123]"
    segments = _segments(runtime, text)
    assert {"type": "text", "content": PY_BLOCK} in segments  # 缩进、空行、* _ #、[表情:]/[at:] 字样都不动
    assert _text(segments) == f"看这段 示例 ：\n{PY_BLOCK}\n\n说明\n用 hi() 打招呼 "
    assert {"type": "at", "qq": "123"} in segments  # 围栏外的 at 照常解析
    assert sum(1 for s in segments if s["type"] == "at") == 1


def test_tilde_and_unclosed_fences_stay_literal(runtime) -> None:
    tilde = "~~~\n  *星号* [at:5]\n~~~"
    assert _text(_segments(runtime, f"前\n{tilde}\n后 *强调*")) == f"前\n{tilde}\n后 强调"
    unclosed = "```js\nconst a = `x`;\n  **b**\n"
    assert _text(_segments(runtime, "代码：\n" + unclosed)) == "代码：\n" + unclosed
    # 两个代码块之间只隔一个换行：换行不丢，块不粘连
    two = "```\na\n```\n```\nb\n```"
    assert _text(_segments(runtime, two)) == two


def test_markers_inside_code_are_not_extracted(runtime) -> None:
    eh = runtime.emoji_handler
    text = "好的 [REACT:76]\n```\nprint('[REACT:1]')\n```"
    assert eh._extract_reactions(text) == ("好的 \n```\nprint('[REACT:1]')\n```", ["76"])
    assert eh.strip_output_markers("**粗** `c`\n```\n**粗**\n```") == "粗 c\n```\n**粗**\n```"


def test_paragraph_split_keeps_tilde_fence_with_blank_lines(runtime) -> None:
    rl = runtime.reply_layout
    text = "intro\n\n~~~\nx = 1\n\ny = 2\n~~~\n\nend"
    assert rl.plan_units(text, qqb.parse({"split": "paragraph"}, strict=True)) == ["intro", "~~~\nx = 1\n\ny = 2\n~~~", "end"]


def test_chunking_prefers_cuts_outside_fences(runtime) -> None:
    rl = runtime.reply_layout
    prose = "说明一句话。\n" * 4
    block = "```\n" + "".join(f"line{i}\n" for i in range(6)) + "```"
    chunks = rl.chunk_text(prose + block, len(prose) + len(block) - 5)
    assert chunks == [prose, block]


def test_chunking_a_long_block_closes_and_reopens_the_fence(runtime) -> None:
    rl = runtime.reply_layout
    body = "".join(f"    value_{i} = compute({i})  # *keep*\n" for i in range(40))
    text = "```python\n" + body + "```"
    chunks = rl.chunk_text(text, 400)
    assert len(chunks) > 1 and all(len(c) <= 400 for c in chunks)
    for chunk in chunks:
        assert split_fences(chunk) == [(chunk, True)] and find_fences(chunk)[0].closed
        assert chunk.startswith("```python\n") and chunk.endswith("\n```")
    inner = "".join(c[len("```python\n"):-len("```")] for c in chunks)
    assert inner == body  # 代码行完整、缩进不变，没有切进某一行中间
