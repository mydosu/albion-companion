# -*- coding: utf-8 -*-
"""Irodori v5 句内语音标签（纯函数、不依赖网络，开关 ALBION_VOICE_TAGS 默认关）。

设计要点：
  * 白名单只在本模块维护一处，提示词里的标签列表也从它动态生成；
  * 拆分后标签位置用「前面有几个念得出的字（`is_spoken_char`，与 bridge_v2._ja_spoken_len 同口径）」
    记录，标点、空白、emoji 不计数，避免后续改标点/删 emoji/长段切分后下标漂移；
  * `join` 按说话字数插回时把标签放在所管字之前，跳过前句结尾标点与空白，不插进前句句号前；
  * 每段最多 3 个标签（语气优先、靠前优先，`<whisper>` 一对算 1 个）。
"""
import os
import re

VOICE_TAGS_ENV = "ALBION_VOICE_TAGS"
MAX_TAGS_PER_SEGMENT = 3

# 白名单：只能在此处增减，提示词列表与校验共用。
TONE_TAGS = (
    "[calm, composed]",
    "[cheerful, excited]",
    "[tearful, trembling]",
)
SOUND_TAGS = (
    "[soft inhalation]",
    "[soft sigh]",
    "[soft breathy giggle]",
)
RANGE_TAGS = (
    ("<whisper>", "</whisper>"),
)

_TONE_SET = frozenset(TONE_TAGS)
_SOUND_SET = frozenset(SOUND_TAGS)
_RANGE_OPEN = {op: cl for op, cl in RANGE_TAGS}
_RANGE_CLOSE = {cl: op for op, cl in RANGE_TAGS}

# 仅匹配半角 [...] 与 <...> 标签；全角括号心声（…）/【…】与半角 (...) 不归本模块管。
_TAG_TOKEN_RE = re.compile(r"\[[^\[\]\n]*\]|<[^<>\n]*>")

# 前句收尾标点与闭合引号：插回时越过它们，把标签放到下一句开头字之前。
_TRAIL_PUNCT = frozenset("。．.！？!?、，,;；:：」』）)】〕》〉\"'”’")
# 停顿连接符：若紧跟在前一个念得出的字后面（前面还没遇到句末/逗号标点），也视为前句尾巴。
_PAUSE_PUNCT = frozenset("…—〜~・")


def voice_tags_on() -> bool:
    """环境变量 `ALBION_VOICE_TAGS`（默认关）：1/true/yes/on 开，其余关。"""
    v = os.environ.get(VOICE_TAGS_ENV)
    if v is None:
        return False
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def prompt_addon() -> str:
    """生成追加在 EMOTION_PROMPT 之后的句内标签说明，标签列表从白名单生成。"""
    tones = "、".join(TONE_TAGS)
    sounds = "、".join(SOUND_TAGS)
    ranges = "、".join(f"{op}…{cl}" for op, cl in RANGE_TAGS)
    return (
        "\n· 句内语音标签（直接写进 JSON 的 ja 字段译文里，不要另开带标签的字段）：\n"
        "  - 标签只能从下面列表原样抄，白名单外的一律不写：\n"
        f"    语气：{tones}\n"
        f"    声音：{sounds}\n"
        f"    范围：{ranges}\n"
        "  - 写在语气**真的变化**的地方，一句里前后语气不同就写两个；"
        "大多数平常句子一个都不用写；拿不准就不写。\n"
        "  - 标签不算译文，不能因此漏译、合并或改写正文。\n"
        '  - 示例 1（句子中途转哭腔）：{"ja":"[calm, composed]大丈夫です。[tearful, trembling]本当は、寂しかったです。","arousal":0.45,"intensity":0.6,"valence":-0.4,"phonation":"soft"}\n'
        '  - 示例 2（没有标签的平常句）：{"ja":"お茶をお入れしましたよ、指揮官。","arousal":0.25,"intensity":0.3,"valence":0.2,"phonation":"voiced"}'
    )


def is_spoken_char(ch: str) -> bool:
    """是否算「念得出的字」（假名、汉字、字母、数字；标点、空白、emoji 不算）。"""
    return bool(ch) and not ch.isspace() and ch.isalnum()


def spoken_len(text: str) -> int:
    return sum(1 for ch in (text or "") if is_spoken_char(ch))


def split(ja: str) -> tuple[str, list[dict]]:
    """把译文里的白名单标签拆出，返回 `(plain, tags)`。

    白名单外的 `[...]` / `<...>` 一律丢弃；不成对或空跨度的 `<whisper>` 整对丢弃；
    `plain` 里不残留任何半角标签；全角括号心声原样保留。
    """
    if not ja:
        return "", []
    plain_parts = []
    tags = []
    range_stacks: dict[str, list[tuple[int, int]]] = {op: [] for op in _RANGE_OPEN}
    spoken_count = 0
    last = 0

    for m in _TAG_TOKEN_RE.finditer(ja):
        chunk = ja[last:m.start()]
        if chunk:
            plain_parts.append(chunk)
            spoken_count += spoken_len(chunk)
        tok = m.group(0)
        last = m.end()
        if tok in _TONE_SET:
            tags.append({"tag": tok, "pos": spoken_count, "kind": "tone"})
        elif tok in _SOUND_SET:
            tags.append({"tag": tok, "pos": spoken_count, "kind": "sound"})
        elif tok in _RANGE_OPEN:
            range_stacks[tok].append((len(tags), spoken_count))
            tags.append(None)
        elif tok in _RANGE_CLOSE:
            op = _RANGE_CLOSE[tok]
            stack = range_stacks[op]
            if stack:
                slot_idx, start_pos = stack.pop()
                if spoken_count > start_pos:
                    tags[slot_idx] = {
                        "tag": op,
                        "pos": start_pos,
                        "end": spoken_count,
                        "kind": "range",
                    }
        # 其余白名单外 [...] / <...> 直接丢弃

    tail = ja[last:]
    if tail:
        plain_parts.append(tail)
    return "".join(plain_parts), [t for t in tags if t is not None]


def strip_tags(text: str) -> str:
    """剥掉文本里的半角标签（与 `split` 同口径，用于验证剥标签逐字相等）。"""
    return split(text)[0]


def cap_tags(tags, limit: int = MAX_TAGS_PER_SEGMENT) -> list[dict]:
    """每段最多保留 `limit` 个标签：语气标签优先，同级靠前优先；范围标签一对算 1 个。"""
    if not tags or limit <= 0:
        return []
    if len(tags) <= limit:
        return [dict(t) for t in tags]
    indexed = list(enumerate(tags))
    tones = [item for item in indexed if item[1].get("kind") == "tone"]
    others = [item for item in indexed if item[1].get("kind") != "tone"]
    picked = tones[:limit]
    if len(picked) < limit:
        picked.extend(others[: limit - len(picked)])
    picked.sort(key=lambda item: item[0])
    return [dict(item[1]) for item in picked]


def _pos_to_index(text: str, spoken_indices: list[int], pos: int) -> int:
    """把说话字计数 `pos` 映射到 `text` 的字符插入下标。"""
    total = len(spoken_indices)
    if pos <= 0 or total == 0:
        return 0
    if pos >= total:
        idx = spoken_indices[-1] + 1
        while idx < len(text) and (text[idx] in _TRAIL_PUNCT or text[idx] in _PAUSE_PUNCT):
            idx += 1
        return idx
    i_prev = spoken_indices[pos - 1]
    i_next = spoken_indices[pos]
    idx = i_prev + 1
    saw_trail = False
    while idx < i_next:
        ch = text[idx]
        if ch in _TRAIL_PUNCT:
            saw_trail = True
            idx += 1
        elif ch.isspace():
            idx += 1
        elif not saw_trail and ch in _PAUSE_PUNCT:
            idx += 1
        else:
            break
    return idx


def join(text: str, tags) -> str:
    """按说话字计数把标签插回文本（自动按每段上限裁剪）。"""
    if not text or not tags:
        return text or ""
    capped = cap_tags(tags)
    if not capped:
        return text
    spoken_indices = [i for i, ch in enumerate(text) if is_spoken_char(ch)]
    total = len(spoken_indices)
    events = []
    seq = 0
    for t in capped:
        kind = t.get("kind")
        pos = max(0, min(int(t.get("pos", 0)), total))
        idx = _pos_to_index(text, spoken_indices, pos)
        if kind == "range":
            op = t.get("tag", "")
            cl = _RANGE_OPEN.get(op, "")
            if not cl:
                continue
            end = max(pos, min(int(t.get("end", pos)), total))
            if end <= pos:
                continue
            end_idx = _pos_to_index(text, spoken_indices, end)
            events.append((idx, 1, seq, op))
            seq += 1
            events.append((end_idx, 0, seq, cl))
            seq += 1
        else:
            events.append((idx, 1, seq, t["tag"]))
            seq += 1
    if not events:
        return text
    # 同一字符下标处：先关闭上一对范围标签（order=0），再按原顺序开新标签（order=1）。
    events.sort(key=lambda e: (e[0], e[1], e[2]))
    out = []
    prev = 0
    for idx, _, _, tok in events:
        if idx > prev:
            out.append(text[prev:idx])
            prev = idx
        out.append(tok)
    if prev < len(text):
        out.append(text[prev:])
    return "".join(out)


def split_for_pieces(pieces: list[str], tags) -> list[list[dict]]:
    """把长段的标签按说话字数分配到切开后的子段，延续生效中的语气标签并把跨段范围标签各自成对。"""
    if not pieces:
        return []
    if not tags:
        return [[] for _ in pieces]
    out = []
    offset = 0
    active_tone = None
    last_idx = len(pieces) - 1
    for idx, piece in enumerate(pieces):
        plen = spoken_len(piece)
        end = offset + plen
        is_last = idx == last_idx
        local = []
        for t in tags:
            kind = t.get("kind")
            pos = int(t.get("pos", 0))
            if kind == "range":
                t_end = int(t.get("end", pos))
                lo = max(pos, offset)
                hi = min(t_end, end)
                if hi > lo:
                    local.append({
                        "tag": t["tag"],
                        "pos": lo - offset,
                        "end": hi - offset,
                        "kind": "range",
                    })
            else:
                in_piece = (offset <= pos <= end) if is_last else (offset <= pos < end)
                if in_piece:
                    local.append({
                        "tag": t["tag"],
                        "pos": pos - offset,
                        "kind": kind,
                    })
        has_start_tone = any(t.get("kind") == "tone" and t.get("pos", 0) == 0 for t in local)
        if active_tone is not None and not has_start_tone:
            local.insert(0, {"tag": active_tone["tag"], "pos": 0, "kind": "tone"})
        for t in reversed(local):
            if t.get("kind") == "tone":
                active_tone = t
                break
        out.append(cap_tags(local))
        offset = end
    return out
