# -*- coding: utf-8 -*-
"""Irodori v5 句内语音标签（纯函数、不依赖网络，开关 ALBION_VOICE_TAGS 默认关）。

设计要点：
  * 白名单只在本模块维护一处，提示词里的标签列表与示例也从它动态生成；
  * 拆分后标签位置用「前面有几个念得出的字（`is_spoken_char`，与 bridge_v2._ja_spoken_len 同口径）」
    记录，标点、空白、emoji 不计数，避免后续改标点/删 emoji/长段切分后下标漂移；
  * `join` 按说话字数插回时把标签放在所管字之前，跳过前句结尾标点与空白，不插进前句句号前；
  * `apply_sound_fallback` 为句首/标点后的笑声、叹气补上白名单声音标签（反问、连喘不补）；
  * 每段最多 3 个标签（语气优先、靠前优先，`<whisper>` 一对算 1 个）。
"""
import os
import re

VOICE_TAGS_ENV = "ALBION_VOICE_TAGS"
MAX_TAGS_PER_SEGMENT = 3

# 白名单：只能在此处增减，提示词列表、示例与校验共用。
# 语气措辞均来自 irodori-tts/references/tags.md，优先选用 albion_v5_labels.json 中出现过的标注。
TONE_TAGS = (
    "[calm, composed]",
    "[cheerful, excited]",
    "[tearful, trembling]",
    "[gentle, breathy]",
    "[shy, hesitant]",
    "[wistful, breathy]",
    "[concerned, urgent]",
    "[pouting, sulky]",
    "[playful, teasing]",
    "[sleepy, breathy]",
)
SOUND_TAGS = (
    "[soft inhalation]",
    "[soft sigh]",
    "[soft breathy giggle]",
)
RANGE_TAGS = (
    ("<whisper>", "</whisper>"),
)

# 仅匹配半角 [...] 与 <...> 标签；全角括号心声（…）/【…】与半角 (...) 不归本模块管。
_TAG_TOKEN_RE = re.compile(r"\[[^\[\]\n]*\]|<[^<>\n]*>")

# 前句收尾标点与闭合引号：插回时越过它们，把标签放到下一句开头字之前。
_TRAIL_PUNCT = frozenset("。．.！？!?、，,;；:：」』）)】〕》〉\"'”’")
# 停顿连接符：若紧跟在前一个念得出的字后面（前面还没遇到句末/逗号标点），也视为前句尾巴。
_PAUSE_PUNCT = frozenset("…—〜~・")

# 笑声 / 叹气兜底触发词（句首或非念得出字符后；反问はあ？与连喘はぁ、はぁ排除）
_SPOKEN_BOUNDARY = r"ぁ-んァ-ヶ一-鿿A-Za-z0-9"
_LAUGH_RE = re.compile(rf"(?:うふふ|ふふ+っ?|くすっ)(?=$|[^{_SPOKEN_BOUNDARY}]|と)")
_SIGH_RE = re.compile(rf"(?:はぁ|はあ|ふぅ|ふう)(?=$|[^{_SPOKEN_BOUNDARY}])")
_SIGH_TAIL_RE = re.compile(r"(?:^|[^{sb}])(?:はぁ|はあ|ふぅ|ふう)$".format(sb=_SPOKEN_BOUNDARY))


def voice_tags_on() -> bool:
    """环境变量 `ALBION_VOICE_TAGS`（默认关）：1/true/yes/on 开，其余关。"""
    v = os.environ.get(VOICE_TAGS_ENV)
    if v is None:
        return False
    return str(v).strip().lower() in ("1", "true", "yes", "on")


def _pick_tag(preferred: str, pool: tuple) -> str:
    if preferred in pool:
        return preferred
    return pool[0] if pool else ""


def prompt_addon() -> str:
    """生成追加在 EMOTION_PROMPT 之后的句内标签说明，所有标签与示例均动态来自当前白名单。"""
    tones = "、".join(TONE_TAGS)
    sounds = "、".join(SOUND_TAGS)
    ranges = "、".join(f"{op}…{cl}" for op, cl in RANGE_TAGS)

    giggle_tag = "[soft breathy giggle]" if "[soft breathy giggle]" in SOUND_TAGS else _pick_tag("", SOUND_TAGS)
    sigh_tag = "[soft sigh]" if "[soft sigh]" in SOUND_TAGS else _pick_tag("", SOUND_TAGS)
    wistful_tag = "[wistful, breathy]" if "[wistful, breathy]" in TONE_TAGS else ""
    tearful_tag = "[tearful, trembling]" if "[tearful, trembling]" in TONE_TAGS else ""
    calm_tag = "[calm, composed]" if "[calm, composed]" in TONE_TAGS else ""
    whisper_pair = RANGE_TAGS[0] if RANGE_TAGS else ("", "")

    sound_rule = "  - 译文里有「ふふ」「はぁ」「ふぅ」这类笑声、叹气：紧挨在前面写对应的声音标签，拟声词照样保留"
    sound_inline = []
    if giggle_tag:
        sound_inline.append(f"{giggle_tag}ふふ")
    if sigh_tag:
        sound_inline.append(f"{sigh_tag}ふぅ")
    if sound_inline:
        sound_rule += "（例如 " + "、".join(sound_inline) + "，两样连用最稳）。\n"
    else:
        sound_rule += "。\n"

    whisper_rule = ""
    if whisper_pair[0] and whisper_pair[1]:
        whisper_rule = (
            f"  - 说悄悄话、怕吵醒别人、让对方别出声：用 {whisper_pair[0]} 和 {whisper_pair[1]} 包住整句"
            "（如果句里有语气标签，放在里面）。\n"
        )

    cry_rule = "  - "
    if tearful_tag:
        cry_rule += f"哭腔标签 {tearful_tag} 只给真的在哭、含泪、声音发抖的内容；"
    else:
        cry_rule += "哭腔只给真的在哭、含泪、声音发抖的内容；"
    sad_alts = [x for x in (wistful_tag, sigh_tag) if x]
    if sad_alts:
        cry_rule += "一般的难过、寂寞用 " + " 或 ".join(sad_alts) + "，不要误标哭腔。\n"
    else:
        cry_rule += "一般的难过、寂寞不要误标哭腔。\n"

    # 示例 1 动态拼装，绝不写死已从白名单拿掉的标签
    if calm_tag and tearful_tag:
        ex1_ja = f"{calm_tag}大丈夫です。{tearful_tag}声が、震えてしまって……。"
        ex1_emo = '"arousal":0.45,"intensity":0.6,"valence":-0.5,"phonation":"soft"'
    elif calm_tag and wistful_tag:
        ex1_ja = f"{calm_tag}大丈夫です。{wistful_tag}少しだけ、寂しいですね。"
        ex1_emo = '"arousal":0.3,"intensity":0.4,"valence":-0.3,"phonation":"soft"'
    elif len(TONE_TAGS) >= 2:
        ex1_ja = f"{TONE_TAGS[0]}大丈夫です。{TONE_TAGS[1]}本当は、少し驚きました。"
        ex1_emo = '"arousal":0.45,"intensity":0.5,"valence":0.0,"phonation":"voiced"'
    elif len(TONE_TAGS) == 1:
        ex1_ja = f"{TONE_TAGS[0]}本当は、少し驚きました。"
        ex1_emo = '"arousal":0.45,"intensity":0.5,"valence":0.0,"phonation":"voiced"'
    else:
        ex1_ja = "大丈夫です。本当は、少し驚きました。"
        ex1_emo = '"arousal":0.3,"intensity":0.4,"valence":0.0,"phonation":"voiced"'

    return (
        "\n· 句内语音标签（直接写进 JSON 的 ja 字段译文里，不要另开带标签的字段）：\n"
        "  - 标签只能从下面列表原样抄，绝不自己编造：\n"
        f"    语气：{tones}\n"
        f"    声音：{sounds}\n"
        f"    范围：{ranges}\n"
        "  - 平静陈述、交代日常事情、或普通的日常叮嘱与礼貌关心（如问候、汇报、提醒）："
        "一个标签都不用写（不要写平静或温柔类标签；只有明确在安抚、心疼或显露明显温柔情绪时才用温柔类标签）。\n"
        "  - 台词真带情绪（高兴、温柔、害羞、难过、担心、闹别扭、调侃、犯困等）：句首写一个语气标签；后半句情绪明显变了，再在变化处写第二个。\n"
        + sound_rule
        + whisper_rule
        + cry_rule
        + "  - 标签不影响其它 JSON 字段：arousal、intensity、valence、phonation 仍按整句真实说话方式如实判断（例如悄悄话句子 phonation 仍填 whispered）。\n"
        + "  - 标签不算译文，不能因此漏译、合并或改写正文。\n"
        + f'  - 示例 1（有情绪/变化）：{{"ja":"{ex1_ja}",{ex1_emo}}}\n'
        + '  - 示例 2（平静日常，不加标签）：{"ja":"お茶をお入れしましたよ、指揮官。","arousal":0.25,"intensity":0.3,"valence":0.2,"phonation":"voiced"}'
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
    tone_set = frozenset(TONE_TAGS)
    sound_set = frozenset(SOUND_TAGS)
    range_open = {op: cl for op, cl in RANGE_TAGS}
    range_close = {cl: op for op, cl in RANGE_TAGS}

    plain_parts = []
    tags = []
    range_stacks: dict[str, list[tuple[int, int]]] = {op: [] for op in range_open}
    spoken_count = 0
    last = 0

    for m in _TAG_TOKEN_RE.finditer(ja):
        chunk = ja[last:m.start()]
        if chunk:
            plain_parts.append(chunk)
            spoken_count += spoken_len(chunk)
        tok = m.group(0)
        last = m.end()
        if tok in tone_set:
            tags.append({"tag": tok, "pos": spoken_count, "kind": "tone"})
        elif tok in sound_set:
            tags.append({"tag": tok, "pos": spoken_count, "kind": "sound"})
        elif tok in range_open:
            range_stacks[tok].append((len(tags), spoken_count))
            tags.append(None)
        elif tok in range_close:
            op = range_close[tok]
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


def apply_sound_fallback(plain: str, tags) -> list[dict]:
    """句首或标点后出现笑声/叹气拟声而紧挨着无声音标签时，补上对应白名单标签。

    规则：
      * 笑声 `ふふ/うふふ/くすっ` → `[soft breathy giggle]`（需在 SOUND_TAGS 中）
      * 叹气 `はぁ/はあ/ふぅ/ふう` → `[soft sigh]`（需在 SOUND_TAGS 中）
      * `はあ？` 这类反问不补；`はぁ、はぁ` 这类连喘不补；耳语不做兜底。
      * 结果仍受 MAX_TAGS_PER_SEGMENT 上限约束（语气优先、靠前优先）。
    """
    out = [dict(t) for t in (tags or [])]
    if not plain:
        return cap_tags(out)
    sound_set = frozenset(SOUND_TAGS)
    giggle_tag = "[soft breathy giggle]" if "[soft breathy giggle]" in sound_set else ""
    sigh_tag = "[soft sigh]" if "[soft sigh]" in sound_set else ""
    if not giggle_tag and not sigh_tag:
        return cap_tags(out)

    sound_positions = {int(t.get("pos", -1)) for t in out if t.get("kind") == "sound"}
    added = []

    if giggle_tag:
        for m in _LAUGH_RE.finditer(plain):
            start = m.start()
            if start > 0 and is_spoken_char(plain[start - 1]):
                continue
            pos = spoken_len(plain[:start])
            if pos in sound_positions:
                continue
            sound_positions.add(pos)
            added.append({"tag": giggle_tag, "pos": pos, "kind": "sound"})

    if sigh_tag:
        for m in _SIGH_RE.finditer(plain):
            start, end = m.start(), m.end()
            if start > 0 and is_spoken_char(plain[start - 1]):
                continue
            # 检查紧跟的标点：含问号（はあ？/はぁ？）属于反问，不补
            j = end
            has_q = False
            while j < len(plain) and not is_spoken_char(plain[j]):
                if plain[j] in ("？", "?"):
                    has_q = True
                j += 1
            if has_q:
                continue
            # 检查前后是否连着又一个叹气拟声词（はぁ、はぁ / はあ、はあ 等连喘），均不补
            if j < len(plain) and _SIGH_RE.match(plain[j:]):
                continue
            k = start - 1
            while k >= 0 and not is_spoken_char(plain[k]):
                k -= 1
            if k >= 0 and _SIGH_TAIL_RE.search(plain[: k + 1]):
                continue
            pos = spoken_len(plain[:start])
            if pos in sound_positions:
                continue
            sound_positions.add(pos)
            added.append({"tag": sigh_tag, "pos": pos, "kind": "sound"})

    if not added:
        return cap_tags(out)

    # 合并并按 pos 排序；同一 pos 处把补上的声音标签放在已有标签之后（紧挨拟声词前面）
    merged = [(int(t.get("pos", 0)), 0, i, t) for i, t in enumerate(out)]
    base_i = len(out)
    for j, t in enumerate(added):
        merged.append((int(t["pos"]), 1, base_i + j, t))
    merged.sort(key=lambda item: (item[0], item[1], item[2]))
    return cap_tags([item[3] for item in merged])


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
    range_open = {op: cl for op, cl in RANGE_TAGS}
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
            cl = range_open.get(op, "")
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
