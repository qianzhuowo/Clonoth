"""QQ 表情和输出文本清理工具。

Clonoth 后端可能输出 QQ 表情标记、Discord 表情标记、Reaction 标记或 Markdown。
本模块在发往 QQ 前统一处理这些内容，目的是让 QQ 群只看到可渲染的纯文本
和可发送的自定义/收藏表情图片。
"""
from __future__ import annotations

import json
import logging
import os
import random
import re
import time
from pathlib import Path
from typing import Any, Dict, List

from clonoth_sdk.markdown_code import INLINE_CODE_RE, split_fences

from clonoth_fs import atomic_write_json, atomic_write_text

logger = logging.getLogger(__name__)

# 模型易写的收藏表情标记。兼容旧格式 [QQ_EMOJI:名称]，并新增：
# [表情: 开心] / [emoji: 开心] / [收藏表情: 开心]
_QQ_EMOJI_RE = re.compile(r"\[(?:QQ_EMOJI|表情|emoji|收藏表情)\s*[:：]\s*(.+?)\]", re.IGNORECASE)

# Clonoth 模型输出 [at:QQ号] 格式的 at 标记。QQ 端需要将其
# 转换为 OneBot MessageSegment.at()，否则只会被当作纯文本发送。
# 同时兼容旧的 [CQ:at,qq=xxx] 格式。
#
# 2026-07-14 扩展：模型看到的是匿名别名（UserA/UserAF 等），很容易输出
# [at:UserAF] 而不是真实 QQ 号。旧正则只匹配纯数字，导致这类 @ 标记
# 被当成纯文本原样发出（群里看到 "@UserAF"）。这里允许方括号内为
# 数字或非数字别名/显示名，非数字部分在 process_emojis 里通过
# _at_alias_resolver 反查为真实 QQ 号（后续由 NapCat 渲染为群昵称）。
_AT_RE = re.compile(r"\[at:([^\]]+)\]|\[CQ:at,qq=(\d+)\]")

# at 别名反查回调：由 __init__.py 在导入后注入，输入别名/显示名，返回真实 QQ 号
# 字符串；无法解析时返回 None。默认 None 表示未注入（只识别纯数字 QQ 号）。
_at_alias_resolver: Any = None


def set_at_alias_resolver(resolver: Any) -> None:
    """注入 at 别名 -> 真实 QQ 号 的解析回调。"""
    global _at_alias_resolver
    _at_alias_resolver = resolver


# 一个 [at:...] 标记内多个目标的分隔符：英文逗号、中文逗号、顿号、分号、或连续空白。
# 例如 [at:UserA,UserB、木] 会拆成 ["UserA", "UserB", "张三"]。
_AT_TOKEN_SPLIT_RE = re.compile(r"[,\uFF0C\u3001;\uFF1B]+|\s{2,}")


# 可能表示“@全体成员”的关键字（小写比较）。注意：这些词也可能恰好是某个
# 群友的昵称/别名（如有人就叫 "all"），因此不能直接当全体成员，
# 而是先走用户反查，反查不到时才视为 @全体成员。
_AT_ALL_KEYWORDS = {"all", "at_all", "atall", "全体成员", "@全体成员"}


def _resolve_at_token(token: str) -> str:
    """把 [at:xxx] 里的单个 token 解析为真实 QQ 号字符串。

    解析优先级（2026-07-14 调整）：
    - 纯数字：直接返回（视为真实 QQ 号）。
    - 其余（含 all/全体成员 等关键字）：**先**调用 resolver 按别名/显示名/群昵称
      反查真实用户；命中就 @ 那个人（避免昵称叫 all 的群友被误伤）。
    - 反查不到且 token 是 @全体关键字：返回 "all"，交由上层生成 @全体成员。
    - 其余反查失败：返回空串。
    """
    raw = str(token or "").strip()
    if not raw:
        return ""
    # 兼容模型可能写成 [at:@UserA] 的情况。
    if raw.startswith("@"):
        raw = raw[1:].strip()
    if not raw:
        return ""
    if raw.isdigit():
        return raw
    # 先按用户反查（包括昵称恰好叫 all 的情况）。
    if _at_alias_resolver is not None:
        try:
            resolved = _at_alias_resolver(raw)
        except Exception:
            resolved = None
        if resolved:
            resolved = str(resolved).strip()
            if resolved:
                return resolved
    # 用户反查不到，且确实是 @全体关键字时，才视为 @全体成员。
    if raw.lower() in _AT_ALL_KEYWORDS:
        return "all"
    return ""


def _resolve_at_tokens(raw_token: str) -> List[Dict[str, str]]:
    """把一个 [at:...] 标记内容拆成多个目标并逐个解析。

    2026-07-14 新增：支持“一条消息 @ 多个用户”。一个标记里可写多个
    名字（逗号/顿号/分号分隔），每个名字独立反查真实 QQ 号。

    返回每个子 token 的结果列表，元素为 {"raw": 原始子串, "qq": 解析后 QQ 号或空串}。
    若整个标记不含分隔符，则列表只有一项（完全兼容单个 @）。
    """
    raw = str(raw_token or "").strip()
    if not raw:
        return []
    parts = [p.strip() for p in _AT_TOKEN_SPLIT_RE.split(raw) if p.strip()]
    if not parts:
        parts = [raw]
    return [{"raw": part, "qq": _resolve_at_token(part)} for part in parts]

# Discord 自定义表情在 QQ 无法渲染。这里直接剥离，避免群内出现平台私有格式。
_DC_EMOJI_RE = re.compile(r"<a?:\w+:\d+>")

# [REACT:...] 反应标记。QQ 端现在支持 reaction，由 _extract_reactions 提取后执行。
_REACT_RE = re.compile(r"\[REACT:[^\]]+\]")

# fetch_custom_face_detail 在 NapCat 中会返回 QQ 收藏表情详情。该列表一般不会在一轮
# 回复内频繁变化，因此做一个短 TTL 缓存，避免模型连续输出多个 [表情:...] 时重复拉取。
_CUSTOM_FACE_CACHE_TTL = float(os.environ.get("ONEBOT_CUSTOM_FACE_CACHE_TTL", "60") or "60")
_custom_face_cache: Dict[int, tuple[float, List[Any]]] = {}


def _extract_reactions(text: str) -> tuple[str, List[str]]:
    """从文本中提取 [REACT:emoji_id] 标记，返回 (清理后文本, emoji_id列表)；代码围栏内是字面量。"""
    reactions: List[str] = []

    def _repl(m: re.Match) -> str:
        inner = m.group(0)[7:-1].strip()  # 去掉 [REACT: 和 ]
        if inner:
            reactions.append(inner)
        return ""

    cleaned = "".join(
        piece if is_code else _REACT_RE.sub(_repl, piece) for piece, is_code in split_fences(text)
    ).strip()
    return cleaned, reactions


# Markdown 在 QQ 中不会按预期渲染。以下规则只对代码围栏外的正文做轻量剥离，保留正文内容；
# 围栏（clonoth_sdk.markdown_code）连同 ``` 行原样发送。
_LINK_RE = re.compile(r"\[([^\]]+)\]\(([^)]+)\)")
_BOLD_RE = re.compile(r"\*\*(.*?)\*\*", re.DOTALL)
_UNDERLINE_BOLD_RE = re.compile(r"__(.*?)__", re.DOTALL)
_ITALIC_RE = re.compile(r"(?<!\*)\*(?!\*)(.*?)(?<!\*)\*(?!\*)", re.DOTALL)
_UNDERLINE_ITALIC_RE = re.compile(r"(?<!_)_(?!_)(.*?)(?<!_)_(?!_)", re.DOTALL)
_HEADING_RE = re.compile(r"^[ \t]{0,3}#{1,6}[ \t]*", re.MULTILINE)


def _load_name_lines(path: str) -> List[str]:
    """读取一行一个名称的文本文件；空行和 # 注释会被忽略。"""
    if not path:
        return []
    try:
        content = Path(path).read_text("utf-8")
    except FileNotFoundError:
        return []
    except OSError:
        return []
    names: List[str] = []
    seen: set[str] = set()
    for line in content.splitlines():
        item = line.strip()
        if not item or item.startswith("#"):
            continue
        norm = _normalize_name(item)
        if norm and norm not in seen:
            seen.add(norm)
            names.append(item)
    return names


def load_bqbs(path: str) -> List[str]:
    """读取旧 bqbs.txt 形式的 QQ 收藏表情顺序别名文件。"""
    return _load_name_lines(path)


def load_custom_face_names(path: str) -> List[str]:
    """读取 AI 可见的 QQ 收藏表情名称文件。"""
    return _load_name_lines(path)


def write_custom_face_names(path: str, names: List[str]) -> None:
    """写入 AI 可见的 QQ 收藏表情名称文件。"""
    if not path:
        return
    out: List[str] = []
    seen: set[str] = set()
    for name in names:
        item = str(name or "").strip()
        norm = _normalize_name(item)
        if item and norm and norm not in seen:
            seen.add(norm)
            out.append(item)
    header = [
        "# QQ 收藏表情名称列表。",
        "# 一行一个名称；AI 只会看到并使用这里列出的名称。",
        "# 请用 QQ 命令“同步表情列表”从 NapCat 刷新；无名称表情不会写入。",
        "# 如需给未命名表情命名，请先用“表情详情列表”查序号，再发“命名表情 <序号> <名称>”。",
        "",
    ]
    atomic_write_text(path, "\n".join(header + out) + ("\n" if out else ""))


def load_custom_face_metadata(path: str) -> List[Dict[str, Any]]:
    """读取程序内部使用的 QQ 收藏表情元数据文件。"""
    if not path:
        return []
    try:
        data = json.loads(Path(path).read_text("utf-8"))
    except FileNotFoundError:
        return []
    except Exception:
        return []
    if isinstance(data, dict):
        items = data.get("items") or data.get("faces") or []
    else:
        items = data
    if not isinstance(items, list):
        return []
    result: List[Dict[str, Any]] = []
    for item in items:
        if isinstance(item, dict) and str(item.get("name") or "").strip():
            result.append(dict(item))
    return result


def write_custom_face_metadata(path: str, items: List[Dict[str, Any]]) -> None:
    """写入程序内部使用的 QQ 收藏表情元数据文件。"""
    if not path:
        return
    out: List[Dict[str, Any]] = []
    seen: set[str] = set()
    for item in items:
        if not isinstance(item, dict):
            continue
        name = str(item.get("name") or "").strip()
        norm = _normalize_name(name)
        if not name or not norm or norm in seen:
            continue
        seen.add(norm)
        clean = {k: v for k, v in item.items() if v not in (None, "", [])}
        clean["name"] = name
        out.append(clean)
    payload = {
        "version": 1,
        "description": "QQ 收藏表情内部元数据。AI 不读取本文件；AI 只读取 qq_custom_faces.txt。",
        "items": out,
    }
    atomic_write_json(path, payload, indent=2)


def strip_output_markers(
    text: str,
    *,
    strip_asterisk_styles: bool = True,
    strip_underscore_styles: bool = False,
    strip_markdown_styles: bool | None = None,
) -> str:
    """清理平台专用标记，并按配置选择是否剥离 Markdown 样式。

    默认清理 ``*斜体*`` / ``**粗体**`` 的外层星号，但完整保留下划线。
    单下划线常用于 PUB_CACHE、user_id 等标识符；解析它可能跨越多处标识符
    并误删内容。``strip_markdown_styles`` 仅作为旧调用方的兼容总开关。
    """
    if strip_markdown_styles is not None:
        strip_asterisk_styles = strip_markdown_styles
        strip_underscore_styles = strip_markdown_styles
    return "".join(piece for piece, _is_code in _cleaned_pieces(
        text or "", asterisk=strip_asterisk_styles, underscore=strip_underscore_styles,
    ))


def _cleaned_pieces(text: str, *, asterisk: bool, underscore: bool) -> List[tuple[str, bool]]:
    """按代码围栏切开：正文清理标记，围栏原样；只裁整条回复首尾的正文空白。"""
    pieces = [
        (piece if is_code else _clean_prose(piece, asterisk=asterisk, underscore=underscore), is_code)
        for piece, is_code in split_fences(text)
    ]
    if pieces and not pieces[0][1]:
        pieces[0] = (pieces[0][0].lstrip(), False)
    if pieces and not pieces[-1][1]:
        pieces[-1] = (pieces[-1][0].rstrip(), False)
    return [(piece, is_code) for piece, is_code in pieces if piece]


def _clean_prose(text: str, *, asterisk: bool, underscore: bool) -> str:
    text = _DC_EMOJI_RE.sub("", text)
    text = _REACT_RE.sub("", text)
    text = INLINE_CODE_RE.sub(lambda m: m.group(2), text)
    text = _LINK_RE.sub(lambda m: f"{m.group(1)}（{m.group(2)}）", text)
    if asterisk:
        text = _BOLD_RE.sub(lambda m: m.group(1), text)
        text = _ITALIC_RE.sub(lambda m: m.group(1), text)
    if underscore:
        text = _UNDERLINE_BOLD_RE.sub(lambda m: m.group(1), text)
        text = _UNDERLINE_ITALIC_RE.sub(lambda m: m.group(1), text)
    return _HEADING_RE.sub("", text)


def invalidate_custom_face_cache(bot: Any | None = None) -> None:
    """清空收藏表情详情缓存；添加/删除/改名收藏表情后调用。"""
    if bot is None:
        _custom_face_cache.clear()
        return
    _custom_face_cache.pop(id(bot), None)


def _normalize_name(value: Any) -> str:
    return re.sub(r"\s+", "", str(value or "").strip()).lower()


def _extract_list_payload(data: Any) -> List[Any]:
    """兼容 OneBot/NapCat 可能包一层 data/result/list 的返回结构。"""
    if isinstance(data, list):
        return data
    if isinstance(data, dict):
        for key in ("emojiInfoList", "emoji_info_list", "list", "items", "result", "data"):
            value = data.get(key)
            if isinstance(value, list):
                return value
            if isinstance(value, dict):
                nested = _extract_list_payload(value)
                if nested:
                    return nested
    return []


async def fetch_custom_face_details(bot: Any, count: int = 200, *, force: bool = False) -> List[Any]:
    """获取 NapCat QQ 收藏表情详情列表。

    仅使用 NapCat 的 fetch_custom_face_detail 详情接口，返回带
    emojiId/resId/md5 等字段的详情对象；不再回退旧 fetch_custom_face。
    旧接口只返回图片 URL，缺少命名/删除所需字段，会导致
    命名表情/删除表情 无法执行，因此这里直接放弃回退。

    如果当前 OneBot/NapCat 端不支持该接口，会抛出异常，由上层
    给出“请确认 NapCat 支持 fetch_custom_face_detail”的明确提示。
    """
    key = id(bot)
    now = time.time()
    cached = _custom_face_cache.get(key)
    if not force and cached and now - cached[0] <= _CUSTOM_FACE_CACHE_TTL:
        return list(cached[1])

    detail = await bot.call_api("fetch_custom_face_detail", count=int(count))
    faces = _extract_list_payload(detail)
    _custom_face_cache[key] = (now, faces)
    return list(faces)


def _pick_first_string(data: Any, keys: tuple[str, ...]) -> str:
    if not isinstance(data, dict):
        return ""
    for key in keys:
        value = data.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _custom_face_url(face: Any) -> str:
    """从 fetch_custom_face_detail/fetch_custom_face 返回项中取出可发送图片地址。

    NapCat 的详情字段会随版本变化；这里尽量兼容 url/file/image/originUrl 等常见字段。
    只要取到 HTTP(S)、base64、file:// 或本地路径，OneBot 的 image segment 就可以尝试发送。
    """
    if isinstance(face, str):
        return face
    if not isinstance(face, dict):
        return ""

    direct = _pick_first_string(face, (
        "url", "URL", "image", "file", "path", "emojiPath", "emoji_path",
        "originUrl", "origin_url", "originalUrl", "original_url", "thumbUrl", "thumb_url",
        "cdnUrl", "cdn_url", "downloadUrl", "download_url", "previewUrl", "preview_url",
    ))
    if direct:
        return direct

    # 有些实现会把可发送地址放在嵌套对象里。
    for value in face.values():
        if isinstance(value, dict):
            nested = _custom_face_url(value)
            if nested:
                return nested
    return ""


def _custom_face_field(face: Any, *keys: str) -> str:
    if not isinstance(face, dict):
        return ""
    for key in keys:
        value = face.get(key)
        if value is not None and str(value).strip():
            return str(value).strip()
    return ""


def _custom_face_explicit_name(face: Any, index: int, bqbs: List[str]) -> str:
    """取适合展示给 AI 的显式名称；没有名称时返回空字符串。"""
    if index < len(bqbs):
        return str(bqbs[index] or "").strip()
    if isinstance(face, dict):
        for key in ("desc", "description", "name", "title", "alias"):
            value = str(face.get(key) or "").strip()
            if value:
                return value
    return ""


def custom_face_summary(face: Any, index: int, bqbs: List[str]) -> Dict[str, Any]:
    """收藏表情详情的统一摘要（含未命名项）：base_name 为空表示未命名。"""
    item: Dict[str, Any] = {"base_name": _custom_face_explicit_name(face, index, bqbs), "index": index + 1}
    if isinstance(face, dict):
        item.update({
            "emoji_id": _custom_face_field(face, "emojiId", "emoji_id", "emoId", "emoid"),
            "res_id": _custom_face_field(face, "resId", "res_id", "id"),
            "md5": _custom_face_field(face, "md5", "MD5"),
            "file_name": _custom_face_field(face, "fileName", "file_name"),
            "url": _custom_face_url(face),
        })
    elif isinstance(face, str):
        item["url"] = face
    return item


def custom_face_metadata_item(face: Any, index: int, bqbs: List[str]) -> Dict[str, Any] | None:
    """把已命名收藏表情详情压缩成可持久化的内部元数据；未命名返回 None。

    base_name 是 AI 可见的基础名；name 是内部唯一显示名（同名会加 (1)/(2) 后缀）。
    """
    item = custom_face_summary(face, index, bqbs)
    if not item["base_name"]:
        return None
    item["name"] = item["base_name"]
    return {k: v for k, v in item.items() if v not in (None, "", [])}


def extract_named_custom_face_metadata(faces: List[Any], bqbs: List[str]) -> List[Dict[str, Any]]:
    """从收藏表情详情中提取已命名表情的内部元数据。

    允许同名共存：同名表情全部保留，并给内部显示名加 (1)/(2) 后缀。
    base_name 保持一致，供 AI 用统一名称调用。
    """
    items: List[Dict[str, Any]] = []
    name_counts: Dict[str, int] = {}
    for pos, face in enumerate(faces):
        item = custom_face_metadata_item(face, pos, bqbs)
        if not item:
            continue
        base_name = str(item.get("base_name") or item.get("name") or "").strip()
        norm = _normalize_name(base_name)
        if not norm:
            continue
        count = name_counts.get(norm, 0)
        name_counts[norm] = count + 1
        item["base_name"] = base_name
        item["name"] = base_name if count == 0 else f"{base_name}({count})"
        items.append(item)
    return items


def count_duplicate_face_names(metadata: List[Dict[str, Any]]) -> Dict[str, int]:
    """统计同名（base_name）表情数量，仅返回出现多次的名称。"""
    counts: Dict[str, int] = {}
    for item in metadata or []:
        base = str(item.get("base_name") or item.get("name") or "").strip()
        if base:
            counts[base] = counts.get(base, 0) + 1
    return {name: c for name, c in counts.items() if c > 1}


def _metadata_matches_face(meta: Dict[str, Any], face: Any) -> bool:
    if not isinstance(face, dict):
        return False
    for meta_key, face_keys in (
        ("md5", ("md5", "MD5")),
        ("res_id", ("resId", "res_id", "id")),
        ("emoji_id", ("emojiId", "emoji_id", "emoId", "emoid")),
        ("file_name", ("fileName", "file_name")),
    ):
        expected = str(meta.get(meta_key) or "").strip()
        if not expected:
            continue
        actual = _custom_face_field(face, *face_keys)
        if actual and actual == expected:
            return True
    return False


def _metadata_aliases(meta: Dict[str, Any]) -> List[str]:
    aliases: List[str] = []
    for key in ("name", "base_name", "file_name", "emoji_id", "res_id", "md5"):
        value = str(meta.get(key) or "").strip()
        if not value:
            continue
        aliases.append(value)
        if key == "file_name":
            aliases.append(Path(value).stem)
        if key == "md5" and len(value) >= 8:
            aliases.append(value[:8])
    return aliases


def _metadata_pick_url(entry: Any) -> str:
    """从索引项取可发送 URL；命中同名候选组时随机选一个。"""
    if isinstance(entry, dict) and "__group__" in entry:
        group = [g for g in entry["__group__"] if str(g.get("url") or "").strip()]
        if not group:
            return ""
        return str(random.choice(group).get("url") or "").strip()
    if isinstance(entry, dict):
        return str(entry.get("url") or "").strip()
    return ""


def _metadata_entry_live_url(entry: Any, live_faces: List[Any]) -> str:
    """把元数据索引项解析为可发送 URL：优先按 md5/resId/emojiId 匹配实时详情。

    同名候选组会随机打乱后逐个尝试，直到拿到 URL。实时详情未命中时才用
    元数据里保存的旧 URL（可能已过期）兜底。
    """
    if isinstance(entry, dict) and "__group__" in entry:
        items = [g for g in entry["__group__"] if isinstance(g, dict)]
        random.shuffle(items)
    elif isinstance(entry, dict):
        items = [entry]
    else:
        return ""
    for item in items:
        for face in live_faces or []:
            if _metadata_matches_face(item, face):
                url = _custom_face_url(face)
                if url:
                    return url
                break
    for item in items:
        url = str(item.get("url") or "").strip()
        if url:
            return url
    return ""


def build_metadata_face_index(metadata: List[Dict[str, Any]]) -> Dict[str, Any]:
    """构建“别名 -> 元数据项”的索引，可直接用元数据里的 URL 发送。

    基础名（base_name）会映射到一个候选列表，供发送时在同名表情中随机选择；
    其余唯一别名（name/md5/resId/file_name）仍直接映射到具体项。
    """
    index: Dict[str, Any] = {}
    base_groups: Dict[str, List[Dict[str, Any]]] = {}
    for item in metadata or []:
        if not isinstance(item, dict):
            continue
        base = str(item.get("base_name") or item.get("name") or "").strip()
        if base:
            base_groups.setdefault(_normalize_name(base), []).append(item)
        for alias in _metadata_aliases(item):
            index.setdefault(_normalize_name(alias), item)
    # 基础名映射为候选组，覆盖单项映射，实现同名随机。
    for norm, group in base_groups.items():
        index[norm] = {"__group__": group}
    return index


def _custom_face_aliases(face: Any, index: int, bqbs: List[str], preferred_names: List[str] | None = None) -> List[str]:
    aliases: List[str] = []
    if preferred_names and index < len(preferred_names):
        aliases.append(preferred_names[index])
    explicit = _custom_face_explicit_name(face, index, bqbs)
    if explicit:
        aliases.append(explicit)
    if isinstance(face, dict):
        for key in (
            "desc", "description", "name", "title", "alias", "fileName", "file_name",
            "emojiId", "emoji_id", "emoId", "emoid", "resId", "res_id", "md5",
        ):
            value = face.get(key)
            if value is None:
                continue
            text = str(value).strip()
            if not text:
                continue
            aliases.append(text)
            if key in {"fileName", "file_name"}:
                aliases.append(Path(text).stem)
            if key == "md5" and len(text) >= 8:
                aliases.append(text[:8])
    elif isinstance(face, str):
        aliases.append(Path(face.split("?", 1)[0]).stem)
    aliases.append(str(index + 1))

    # 去重并过滤空值。
    seen: set[str] = set()
    result: List[str] = []
    for alias in aliases:
        clean = str(alias or "").strip()
        norm = _normalize_name(clean)
        if clean and norm not in seen:
            seen.add(norm)
            result.append(clean)
    return result


def build_custom_face_index(
    faces: List[Any],
    bqbs: List[str],
    preferred_names: List[str] | None = None,
    metadata: List[Dict[str, Any]] | None = None,
) -> Dict[str, Any]:
    """构建“别名 -> 表情详情”的索引；元数据 md5/resId 命中的项优先。"""
    index: Dict[str, Any] = {}
    for item in metadata or []:
        for face in faces:
            if _metadata_matches_face(item, face):
                for alias in _metadata_aliases(item):
                    index.setdefault(_normalize_name(alias), face)
                break
    for pos, face in enumerate(faces):
        for alias in _custom_face_aliases(face, pos, bqbs, preferred_names):
            index.setdefault(_normalize_name(alias), face)
    return index


def extract_named_custom_face_names(faces: List[Any], bqbs: List[str]) -> List[str]:
    """从收藏表情详情中提取 AI 可见的基础名；同名去重，只保留一个基础名。"""
    names: List[str] = []
    seen: set[str] = set()
    for item in extract_named_custom_face_metadata(faces, bqbs):
        base = str(item.get("base_name") or item.get("name") or "").strip()
        norm = _normalize_name(base)
        if base and norm and norm not in seen:
            seen.add(norm)
            names.append(base)
    return names


async def list_custom_face_aliases(bot: Any, bqbs: List[str], count: int = 200) -> List[str]:
    """返回当前可供用户管理定位的收藏表情名称/序号。"""
    faces = await fetch_custom_face_details(bot, count=count)
    names: List[str] = []
    seen: set[str] = set()
    for pos, face in enumerate(faces):
        explicit = _custom_face_explicit_name(face, pos, bqbs)
        if explicit:
            display = explicit
        elif isinstance(face, str):
            display = f"未命名#{pos + 1}（仅URL，不可命名）"
        else:
            display = f"未命名#{pos + 1}"
        norm = _normalize_name(display)
        if display and norm not in seen:
            seen.add(norm)
            names.append(display)
    return names


async def resolve_custom_face(bot: Any, name: str, bqbs: List[str], count: int = 200) -> Any | None:
    """按名称、描述、文件名、emojiId/resId/md5 或序号解析收藏表情。"""
    faces = await fetch_custom_face_details(bot, count=count)
    key = _normalize_name(name)
    if not key:
        return None
    index = build_custom_face_index(faces, bqbs)
    return index.get(key)


async def find_custom_faces_by_base_name(
    bot: Any,
    name: str,
    bqbs: List[str],
    count: int = 200,
) -> List[Dict[str, Any]]:
    """按基础名找出全部同名收藏表情，返回带 1-based 序号的候选列表。

    序号与 list_custom_face_aliases / 表情详情列表 的展示序号一致，便于管理员指定。
    每项包含：index(1-based)、face(原始详情)、md5/res_id 等定位字段。
    """
    faces = await fetch_custom_face_details(bot, count=count)
    key = _normalize_name(name)
    if not key:
        return []
    matches: List[Dict[str, Any]] = []
    for pos, face in enumerate(faces):
        base = _custom_face_explicit_name(face, pos, bqbs)
        if base and _normalize_name(base) == key:
            matches.append({
                "index": pos + 1,
                "base_name": base,
                "face": face,
                "md5": _custom_face_field(face, "md5", "MD5") if isinstance(face, dict) else "",
                "res_id": _custom_face_field(face, "resId", "res_id", "id") if isinstance(face, dict) else "",
                "emoji_id": _custom_face_field(face, "emojiId", "emoji_id", "emoId", "emoid") if isinstance(face, dict) else "",
                "file_name": _custom_face_field(face, "fileName", "file_name") if isinstance(face, dict) else "",
            })
    return matches


async def process_emojis(
    text: str,
    bot: Any,
    bqbs: List[str],
    preferred_names: List[str] | None = None,
    metadata: List[Dict[str, Any]] | None = None,
    *,
    strip_asterisk_styles: bool = True,
    strip_underscore_styles: bool = False,
    strip_markdown_styles: bool | None = None,
) -> List[Dict[str, Any]]:
    """处理文本中的 QQ 收藏表情标记，返回可发送的消息段描述。

    处理方式如下：
    1. 代码围栏原样作为文本段（缩进、空行、* _ #、[表情:..] / [at:..] 字样都不动）；
       围栏外先移除 Discord 表情、Reaction 标记和 Markdown 标记。
    2. 围栏外遇到 [表情:name] / [emoji:name] / [QQ_EMOJI:name] / [at:..] 时拆分文本。
    3. 通过 NapCat fetch_custom_face_detail 获取收藏表情详情，并按别名索引取图。

    返回 dict 而不是直接返回 MessageSegment，是为了让该模块保持轻量，避免
    在工具层直接依赖 NoneBot2 的消息段实现。
    """
    if strip_markdown_styles is not None:
        strip_asterisk_styles = strip_markdown_styles
        strip_underscore_styles = strip_markdown_styles
    pieces = _cleaned_pieces(text or "", asterisk=strip_asterisk_styles, underscore=strip_underscore_styles)
    segments: List[Dict[str, Any]] = []
    # 元数据只负责“名称 -> md5/resId”定位；真正发送用的 URL 优先取 NapCat
    # 实时详情（fetch_custom_face_details 自带短 TTL 缓存）。元数据里保存的
    # URL 带 rkey，会过期，只在实时详情拉取失败或未命中时兜底使用。
    meta_index: Dict[str, Any] = build_metadata_face_index(metadata) if metadata else {}
    live_faces: List[Any] | None = None

    async def _load_live_faces() -> List[Any]:
        nonlocal live_faces
        if live_faces is None:
            try:
                live_faces = await fetch_custom_face_details(bot)
            except Exception as exc:
                logger.warning("fetch_custom_face_detail failed, fallback to metadata url: %s", exc)
                live_faces = []
        return live_faces

    # 有代码块时围栏之间的换行也是排版的一部分，空白正文不丢。
    keep_blank = any(is_code for _piece, is_code in pieces)
    for piece, is_code in pieces:
        if is_code:
            segments.append({"type": "text", "content": piece})
        else:
            await _prose_segments(
                piece, segments, _load_live_faces, meta_index, bqbs, preferred_names, metadata,
                keep_blank=keep_blank,
            )
    return segments


async def _prose_segments(
    text: str,
    segments: List[Dict[str, Any]],
    load_live_faces: Any,
    meta_index: Dict[str, Any],
    bqbs: List[str],
    preferred_names: List[str] | None,
    metadata: List[Dict[str, Any]] | None,
    *,
    keep_blank: bool,
) -> None:
    """围栏外的一段正文：按 [表情:..] / [at:..] 拆成文本、at、图片段，追加到 segments。"""
    live_index: Dict[str, Any] | None = None
    last_end = 0
    # 合并 QQ 收藏表情和 at 标记，按位置排序统一处理。
    emoji_matches = [(m.start(), m.end(), "emoji", m) for m in _QQ_EMOJI_RE.finditer(text)]
    at_matches = [(m.start(), m.end(), "at", m) for m in _AT_RE.finditer(text)]
    all_matches = sorted(emoji_matches + at_matches, key=lambda x: x[0])

    for start, end, match_type, match in all_matches:
        before = text[last_end:start]
        if before if keep_blank else before.strip():
            segments.append({"type": "text", "content": before})

        if match_type == "at":
            # group(1) 匹配 [at:xxx]（xxx 可能是 QQ 号/别名/显示名，也可以是多个
            # 名字用逗号/顿号/分号分隔）；group(2) 匹配旧格式 [CQ:at,qq=xxx]（仅数字）。
            raw_token = match.group(1)
            if raw_token is not None:
                # 支持一个标记 @ 多人：逐个拆分、解析、生成多个 at 段。
                resolved_list = _resolve_at_tokens(raw_token)
                for idx, item in enumerate(resolved_list):
                    qq_id = item.get("qq") or ""
                    if qq_id:
                        segments.append({"type": "at", "qq": qq_id})
                    else:
                        # 单个名字无法解析时保留可读文本，避免静默丢失。
                        fallback = str(item.get("raw") or "").strip()
                        if fallback:
                            segments.append({"type": "text", "content": f"@{fallback}"})
                    # 多个 @ 之间补一个空格，避免在部分客户端粘连成一块。
                    if idx < len(resolved_list) - 1:
                        segments.append({"type": "text", "content": " "})
            else:
                qq_id = str(match.group(2) or "").strip()
                if qq_id:
                    segments.append({"type": "at", "qq": qq_id})
            last_end = end
            continue

        name = match.group(1).strip()
        if name:
            key = _normalize_name(name)
            meta_entry = meta_index.get(key)
            url = _metadata_entry_live_url(meta_entry, await load_live_faces()) if meta_entry else ""
            if not url:
                # 元数据未命中（或命中但实时/元数据都没有 URL）：按实时详情别名索引查找，
                # 兼容名称文件与收藏列表短暂不一致、或直接用序号/md5 调用的情况。
                if live_index is None:
                    live_index = build_custom_face_index(
                        await load_live_faces(), bqbs, preferred_names, metadata,
                    )
                face = live_index.get(key)
                url = _custom_face_url(face) if face is not None else ""
            if url:
                # 标记 emoji=True：这是 QQ 收藏表情，发送时走 image 表情子类型
                # （sub_type=1），让客户端按小图/贴纸渲染，而不是普通大图。
                segments.append({"type": "image", "url": url, "emoji": True, "name": name})
            else:
                # 未命中（模型臆造/沿用已删除的表情名）或取不到可发送地址：去掉标记，
                # 不把 "[表情:名称]" 当文字发进群；记警告供排查。
                logger.warning("QQ custom face not sent: name=%r (not in favourites or no url)", name)

        last_end = end

    after = text[last_end:]
    if after if keep_blank else after.strip():
        segments.append({"type": "text", "content": after})
