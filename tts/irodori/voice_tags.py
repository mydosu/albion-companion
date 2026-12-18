# -*- coding: utf-8 -*-
"""Irodori v5 句内语音标签（纯函数、不依赖网络，开关 ALBION_VOICE_TAGS 默认关）。

设计要点：
  * 白名单只在本模块维护一处，提示词里的标签列表与示例也从它动态生成；
  * 拆分后标签位置用「前面有几个念得出的字（`is_spoken_char`，与 bridge_v2._ja_spoken_len 同口径）」
    记录，标点、空白、emoji 不计数，避免后续改标点/删 emoji/长段切分后下标漂移；
  * `join` 按说话字数插回时把标签放在所管字之前，跳过前句结尾标点与空白，不插进前句句号前；
  * `apply_sound_fallback` 为句首/标点后的笑声、叹气补上白名单声音标签（反问、连喘不补）；
  * 每段标签上限按预计时长（念得出的字数 ÷ `SPEECH_CHARS_PER_SEC`）：
    `< 5s` 2 个、`5–10s` 3 个、`10–15s` 4 个、`> 15s` 5 个（未传文本时 `cap_tags` 兜底用 3）；
    语气优先、靠前优先，范围标签（`<whisper>` / `<soft>` / `<slow>`）一对算 1 个。
"""
import os
import re

VOICE_TAGS_ENV = "ALBION_VOICE_TAGS"
MAX_TAGS_PER_SEGMENT = 3
# 实测语速（朗读字/秒）：取自 D:\AI\Wife\tests\output\tts-v5-tune-20261217\render.jsonl 中
# combo == "B0" 全部 84 条样音（14 句 × 6 种子）与 v5_tune_lines.json 的 ja_plain 对算的
# 各句字速中位数（3.5852 字/秒）。
SPEECH_CHARS_PER_SEC = 3.585

# 白名单：只能在此处增减，提示词列表、示例与校验共用。
# 语气与声音词均按 D:\AI\Wife\tts\irodori-v5\docs\tags.csv 一级词（tier=1）选用。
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
    "[strained, hesitant]",
    "[flustered, hesitant]",
    "[surprised, breathy]",
    "[exasperated, scolding]",
    "[gentle, earnest]",
    "[relaxed, warm]",
    "[tender, breathy]",
)
SOUND_TAGS = (
    "[soft inhalation]",
    "[soft sigh]",
    "[soft breathy giggle]",
    "[shaky inhale]",
    "[sniffle]",
    "[sharp gasp]",
    "[quick gasp]",
    "[soft breathy exhale]",
    "[choked sob]",
)
RANGE_TAGS = (
    ("<whisper>", "</whisper>"),
    ("<soft>", "</soft>"),
    ("<slow>", "</slow>"),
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


def _has_range(open_tag: str) -> tuple[str, str]:
    for op, cl in RANGE_TAGS:
        if op == open_tag:
            return op, cl
    return "", ""


def prompt_addon() -> str:
    """生成追加在 EMOTION_PROMPT 之后的句内标签说明，所有标签与示例均动态来自当前白名单。"""
    tones = "、".join(TONE_TAGS)
    sounds = "、".join(SOUND_TAGS)
    ranges = "、".join(f"{op}…{cl}" for op, cl in RANGE_TAGS)

    tone_set = frozenset(TONE_TAGS)
    sound_set = frozenset(SOUND_TAGS)

    giggle_tag = "[soft breathy giggle]" if "[soft breathy giggle]" in sound_set else _pick_tag("", SOUND_TAGS)
    sigh_tag = "[soft sigh]" if "[soft sigh]" in sound_set else _pick_tag("", SOUND_TAGS)
    inhale_tag = "[soft inhalation]" if "[soft inhalation]" in sound_set else _pick_tag("", SOUND_TAGS)
    quick_gasp = "[quick gasp]" if "[quick gasp]" in sound_set else _pick_tag("", SOUND_TAGS)
    sharp_gasp = "[sharp gasp]" if "[sharp gasp]" in sound_set else ""
    shaky_inhale = "[shaky inhale]" if "[shaky inhale]" in sound_set else ""
    sniffle_tag = "[sniffle]" if "[sniffle]" in sound_set else ""
    exhale_tag = "[soft breathy exhale]" if "[soft breathy exhale]" in sound_set else _pick_tag("", SOUND_TAGS)

    calm_tag = "[calm, composed]" if "[calm, composed]" in tone_set else ""
    cheerful_tag = "[cheerful, excited]" if "[cheerful, excited]" in tone_set else ""
    tearful_tag = "[tearful, trembling]" if "[tearful, trembling]" in tone_set else ""
    gentle_tag = "[gentle, breathy]" if "[gentle, breathy]" in tone_set else ""
    shy_tag = "[shy, hesitant]" if "[shy, hesitant]" in tone_set else ""
    wistful_tag = "[wistful, breathy]" if "[wistful, breathy]" in tone_set else ""
    concerned_tag = "[concerned, urgent]" if "[concerned, urgent]" in tone_set else ""
    sulky_tag = "[pouting, sulky]" if "[pouting, sulky]" in tone_set else ""
    sleepy_tag = "[sleepy, breathy]" if "[sleepy, breathy]" in tone_set else ""
    strained_tag = "[strained, hesitant]" if "[strained, hesitant]" in tone_set else ""
    flustered_tag = "[flustered, hesitant]" if "[flustered, hesitant]" in tone_set else ""
    surprised_tag = "[surprised, breathy]" if "[surprised, breathy]" in tone_set else ""
    exasperated_tag = "[exasperated, scolding]" if "[exasperated, scolding]" in tone_set else ""
    relaxed_tag = "[relaxed, warm]" if "[relaxed, warm]" in tone_set else ""

    whisper_pair = _has_range("<whisper>") or (RANGE_TAGS[0] if RANGE_TAGS else ("", ""))
    soft_pair = _has_range("<soft>")
    slow_pair = _has_range("<slow>")

    plain_rule = (
        "  - 平静陈述、交代日常事情、或普通的日常叮嘱与礼貌关心（如问候、汇报、提醒）："
        "一个标签都不用写（不要写平静或温柔类标签"
        + (f"，也不要加 {soft_pair[0]}" if soft_pair[0] else "")
        + "；只有明确在安抚、心疼或显露明显温柔情绪时才用温柔类标签）。\n"
    )

    single_hints = []
    if shy_tag:
        single_hints.append(f"单纯害羞用 {shy_tag}")
    if sulky_tag:
        single_hints.append(f"撒娇闹别扭用 {sulky_tag}")
    if exasperated_tag:
        single_hints.append(f"责备数落用 {exasperated_tag}")
    single_rule = (
        "  - 整句维持同一种明显情绪（高兴、温柔、害羞、难过、担心、闹别扭、调侃、犯困等）："
        "只在句首写一个语气标签，不要硬凑渐变"
        + ("（" + "、".join(single_hints) + "）" if single_hints else "")
        + "。\n"
    )

    grad_hints = []
    if strained_tag and tearful_tag:
        s1 = f"{shaky_inhale} 配 {strained_tag}" if shaky_inhale else strained_tag
        s2 = f"{sniffle_tag} 配 {tearful_tag}" if sniffle_tag else tearful_tag
        grad_hints.append(f"强撑忍住的过渡用 {s1}，快哭时再垫 {s2}")
    elif strained_tag:
        grad_hints.append(f"强撑/忍住的过渡用 {strained_tag}")
    if flustered_tag and shy_tag:
        g_tok = quick_gasp or sharp_gasp
        s_f = f"{g_tok} 配 {flustered_tag}" if g_tok else flustered_tag
        grad_hints.append(f"慌张转害羞可先 {s_f} 再转 {shy_tag}")
    if surprised_tag and (concerned_tag or cheerful_tag):
        g_tok = sharp_gasp or quick_gasp
        s_p = f"{g_tok} 配 {surprised_tag}" if g_tok else surprised_tag
        grad_hints.append(f"吃惊转折可垫 {s_p}")
    if relaxed_tag or gentle_tag:
        ex_tok = exhale_tag or sigh_tag
        dst = " / ".join(x for x in (relaxed_tag, gentle_tag) if x)
        s_r = f"{ex_tok} 接 {dst}" if ex_tok else dst
        grad_hints.append(f"缓和心软可用 {s_r}")

    grad_rule = (
        "  - 情绪在句中发生明显转变（例如强撑→快哭、开心→害羞、责备/不满→心软、平静→吃惊/担心/惊喜、调侃→认真、自责→放松）："
        "不要一步跳过！要用 2–3 个一步比一步深的语气标签，并在每个转折处紧挨着新语气前面垫一个呼吸/声音标签"
        "（写成「起始语气…转折声音+过渡语气…声音+落点语气…」"
        + ("；" + "；".join(grad_hints) if grad_hints else "")
        + "）。\n"
    )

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
    if soft_pair[0] and soft_pair[1]:
        slow_part = (
            f"；句尾需要放慢拖长时，可在里面再用 {slow_pair[0]} 和 {slow_pair[1]} 包住那一小段"
            if slow_pair[0] and slow_pair[1] else ""
        )
        whisper_rule += (
            f"  - 犯困、精疲力竭、深夜温柔轻哄等明显放轻声音的轻声台词："
            f"用 {soft_pair[0]} 和 {soft_pair[1]} 包住整句（语气标签放在里面{slow_part}）。\n"
        )
    elif slow_pair[0] and slow_pair[1]:
        whisper_rule += f"  - 句尾明显放慢拖长时，可用 {slow_pair[0]} 和 {slow_pair[1]} 包住那一小段。\n"

    cry_toks = [x for x in (shaky_inhale, tearful_tag, sniffle_tag) if x]
    cry_use = ("用 " + "、".join(cry_toks)) if cry_toks else "用哭腔标签"
    cry_rule = f"  - 真的在哭、含泪发抖，或强忍眼泪/说好不哭/哽咽不甘心也算哭腔（{cry_use}，不必等嚎哭）；"
    sad_alts = [x for x in (wistful_tag, sigh_tag) if x]
    if sad_alts:
        cry_rule += "一般难过寂寞用 " + " 或 ".join(sad_alts) + "。\n"
    else:
        cry_rule += "一般难过寂寞别用哭腔。\n"

    # 示例 1（情绪渐变，自写非哭腔示例）：全部标签动态检查白名单，绝不写死已移除的标签
    if cheerful_tag and flustered_tag and shy_tag:
        ex1_ja = (
            f"{cheerful_tag}今日の焼き菓子、自信作なんですよ！"
            f"{quick_gasp}{flustered_tag}えっ、そんなにじっと見られたら……"
            f"{exhale_tag}{shy_tag}なんだか、急に恥ずかしくなってきました。"
        )
        ex1_emo = '"arousal":0.6,"intensity":0.65,"valence":0.25,"phonation":"soft"'
    elif exasperated_tag and concerned_tag and gentle_tag:
        ex1_ja = (
            f"{exasperated_tag}もう、少しは休んでと言いましたのに！"
            f"{sharp_gasp}{concerned_tag}……えっ、肩がこんなに張って。"
            f"{sigh_tag}{gentle_tag}今すぐ温かいお茶を淹れますから、座ってくださいね。"
        )
        ex1_emo = '"arousal":0.5,"intensity":0.6,"valence":0.1,"phonation":"soft"'
    elif calm_tag and concerned_tag:
        ex1_ja = f"{calm_tag}本日の巡回報告は以上です。{inhale_tag}{concerned_tag}……ただ、少し顔色が優れませんね。"
        ex1_emo = '"arousal":0.45,"intensity":0.55,"valence":-0.15,"phonation":"voiced"'
    elif len(TONE_TAGS) >= 3:
        ex1_ja = (
            f"{TONE_TAGS[0]}本日の報告は以上です。"
            f"{inhale_tag}{TONE_TAGS[1]}えっ、本当ですか？"
            f"{exhale_tag}{TONE_TAGS[2]}……それは、とても嬉しいですね。"
        )
        ex1_emo = '"arousal":0.5,"intensity":0.55,"valence":0.2,"phonation":"voiced"'
    elif len(TONE_TAGS) == 2:
        ex1_ja = f"{TONE_TAGS[0]}大丈夫です。{inhale_tag}{TONE_TAGS[1]}本当は、少し驚きました。"
        ex1_emo = '"arousal":0.45,"intensity":0.5,"valence":0.0,"phonation":"voiced"'
    elif len(TONE_TAGS) == 1:
        ex1_ja = f"{TONE_TAGS[0]}本当は、少し驚きました。"
        ex1_emo = '"arousal":0.45,"intensity":0.5,"valence":0.0,"phonation":"voiced"'
    else:
        ex1_ja = "大丈夫です。本当は、少し驚きました。"
        ex1_emo = '"arousal":0.3,"intensity":0.4,"valence":0.0,"phonation":"voiced"'

    soft_ex_line = ""
    soft_tone = sleepy_tag or gentle_tag or (TONE_TAGS[0] if TONE_TAGS else "")
    if soft_pair[0] and soft_pair[1] and soft_tone:
        if slow_pair[0] and slow_pair[1]:
            ex_soft_ja = (
                f"{soft_pair[0]}{soft_tone}もうこんな時間ですね、指揮官……"
                f"{inhale_tag}{slow_pair[0]}無理をせず、少し目を閉じましょうか。{slow_pair[1]}{soft_pair[1]}"
            )
        else:
            ex_soft_ja = f"{soft_pair[0]}{soft_tone}もうこんな時間ですね、指揮官……{inhale_tag}少し目を閉じましょうか。{soft_pair[1]}"
        soft_ex_line = (
            f'  - 示例 2（轻声放慢）：{{"ja":"{ex_soft_ja}","arousal":0.2,"intensity":0.35,"valence":0.15,"phonation":"soft"}}\n'
        )

    plain_ex_num = "3" if soft_ex_line else "2"
    return (
        "\n· 句内语音标签（直接写进 JSON 的 ja 字段译文里，不要另开带标签的字段）：\n"
        "  - 标签只能从下面列表原样抄，绝不自己编造：\n"
        f"    语气：{tones}\n"
        f"    声音：{sounds}\n"
        f"    范围：{ranges}\n"
        + plain_rule
        + single_rule
        + grad_rule
        + sound_rule
        + whisper_rule
        + cry_rule
        + "  - 标签不影响其它 JSON 字段：arousal、intensity、valence、phonation 仍按整句真实说话方式如实判断（例如悄悄话句子 phonation 仍填 whispered）。\n"
        + "  - 标签不算译文，不能因此漏译、合并或改写正文。\n"
        + f'  - 示例 1（情绪渐变，多步递进）：{{"ja":"{ex1_ja}",{ex1_emo}}}\n'
        + soft_ex_line
        + f'  - 示例 {plain_ex_num}（平静日常，不加标签）：{{"ja":"お茶をお入れしましたよ、指揮官。","arousal":0.25,"intensity":0.3,"valence":0.2,"phonation":"voiced"}}'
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


def tag_limit_for_text(text: str) -> int:
    """按预计时长（念得出的字数 ÷ SPEECH_CHARS_PER_SEC）定本段标签上限。

    < 5 s → 2 个、5–10 s → 3 个、10–15 s → 4 个、> 15 s → 5 个。
    """
    sec = spoken_len(text) / SPEECH_CHARS_PER_SEC
    if sec < 5.0:
        return 2
    if sec <= 10.0:
        return 3
    if sec <= 15.0:
        return 4
    return 5


def cap_tags(tags, limit: int | None = None, *, text: str | None = None) -> list[dict]:
    """每段最多保留 `limit` 个标签（未传 `limit` 时若给 `text` 则按预计时长定档，否则用 `MAX_TAGS_PER_SEGMENT`）。

    语气标签优先，同级靠前优先；范围标签一对算 1 个。
    """
    if limit is None:
        limit = tag_limit_for_text(text) if text is not None else MAX_TAGS_PER_SEGMENT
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
      * 只负责补全，不做每段数量裁剪（上限裁剪由下游切段与 `join` 按子段执行）。
    """
    out = [dict(t) for t in (tags or [])]
    if not plain:
        return out
    sound_set = frozenset(SOUND_TAGS)
    giggle_tag = "[soft breathy giggle]" if "[soft breathy giggle]" in sound_set else ""
    sigh_tag = "[soft sigh]" if "[soft sigh]" in sound_set else ""
    if not giggle_tag and not sigh_tag:
        return out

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
        return out

    # 合并并按 pos 排序；同一 pos 处把补上的声音标签放在已有标签之后（紧挨拟声词前面）
    merged = [(int(t.get("pos", 0)), 0, i, t) for i, t in enumerate(out)]
    base_i = len(out)
    for j, t in enumerate(added):
        merged.append((int(t["pos"]), 1, base_i + j, t))
    merged.sort(key=lambda item: (item[0], item[1], item[2]))
    return [item[3] for item in merged]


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


def join(text: str, tags, limit: int | None = None) -> str:
    """按说话字计数把标签插回文本（自动按预计时长上限裁剪）。"""
    if not text or not tags:
        return text or ""
    capped = cap_tags(tags, limit=limit, text=text)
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
            open_seq = seq
            events.append((idx, 1, open_seq, op))
            seq += 1
            # 同一结束位置先关后开的标签（-open_seq），保持 <soft>...<slow>...</slow></soft> 正确嵌套。
            events.append((end_idx, 0, -open_seq, cl))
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
        out.append(cap_tags(local, text=piece))
        offset = end
    return out
