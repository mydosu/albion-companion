# -*- coding: utf-8 -*-
"""亲密段日语直通的句内标签规则（纯函数、不调模型、不增加延迟）。

她的亲密段多是**日语直通**（不经翻译腿），句子里没有模型写进来的标签。
`ALBION_VOICE_TAGS=1` 时由这里按「源文本 ACT 的 `intimate` 阶段」+ 句内拟声词出标签，
`bridge_v2._attach_text_tagged()` 负责插回并校验「剥掉标签逐字等于原文」。

表只放抽象的映射（措辞取自 v5 的 `docs/tags.csv` 一级词）：
  * `STAGE_TONE_TAGS`：阶段 → 句首语气标签；`STAGE_RANGE_TAGS`：阶段 → 整句音域标签；
    弱阶段（slow）偏耳语/气声，peak 偏喘，after 偏放松余韵；
  * `MOAN_RULES`：拟声词 → 句内声音标签。匹配要求前后不粘着念得出的字，
    排除「はっきり」「ふふん」「ふうせん」「あっという間」这类普通词，也不标反问。

每段最多保留几个标签**不在这里定**：一律交给 `voice_tags.cap_tags()`（`voice_tags.join` 会调）。
"""
import re

import voice_tags

# 没有 ACT 阶段、只是走了亲密锚时用的中性阶段。
DEFAULT_STAGE = "steady"

# 阶段 → 句首语气标签（tags.csv 一级词）。
STAGE_TONE_TAGS = {
    "slow": "[hushed, breathy]",          # 弱阶段：耳语、气声
    "steady": "[gentle, breathy]",
    "fast": "[breathless, breathy]",
    "peak": "[panting, breathy]",         # 高潮：偏喘
    "after": "[relaxed, breathy]",        # 余韵：放松
}

# 阶段 → 整句音域标签（只有弱阶段压成耳语；其余阶段不加）。
STAGE_RANGE_TAGS = {
    "slow": ("<whisper>", "</whisper>"),
}

# 拟声词 → 声音标签（措辞均来自 tags.csv tier 1）。顺序即优先级。
MOAN_RULES = (
    (r"(?:は[ぁあ]+っ?)+", "[soft breathy exhalation]"),
    (r"(?:はっ)+", "[quick breathy gasp]"),
    (r"ん+っ+", "[soft nasal moan]"),
    (r"あっ+|あぁ+っ?|ああっ+", "[soft gasp]"),
    (r"ふ[ぅう]+", "[soft breathy sigh]"),
    (r"うふふ+|ふふ+っ?|くすっ", "[soft breathy giggle]"),
)
_MOAN_RES = tuple((re.compile(p), tag) for p, tag in MOAN_RULES)


def normalize_stage(stage):
    """非法 / 空阶段落到 `DEFAULT_STAGE`（与 bridge_v2 把非法 ACT 值当没写同口径）。"""
    s = (stage or "").strip().lower()
    return s if s in STAGE_TONE_TAGS else DEFAULT_STAGE


def _before_is_boundary(text, start):
    return start == 0 or not voice_tags.is_spoken_char(text[start - 1])


def _after_is_boundary(text, end):
    """拟声词后面必须是结尾或非念得出的字符；紧跟的标点里出现问号算反问，不标。"""
    if end >= len(text):
        return True
    if voice_tags.is_spoken_char(text[end]):
        return False
    j = end
    while j < len(text) and not voice_tags.is_spoken_char(text[j]):
        if text[j] in ("？", "?"):
            return False
        j += 1
    return True


def moan_spans(plain):
    """返回 `[(拟声词, 位置, 声音标签)]`；位置按念得出的字数计（与 voice_tags 同口径）。"""
    if not plain:
        return []
    found = []
    seen = set()
    for regex, tag in _MOAN_RES:
        for m in regex.finditer(plain):
            start, end = m.span()
            if (start, end) in seen:
                continue
            if not _before_is_boundary(plain, start) or not _after_is_boundary(plain, end):
                continue
            seen.add((start, end))
            pos = voice_tags.spoken_len(plain[:start])
            found.append((m.group(0), pos, tag))
    found.sort(key=lambda item: (item[1], item[0]))
    return found


def moan_tags(plain):
    """句内拟声词的声音标签（不做数量裁剪）。"""
    return [{"tag": tag, "pos": pos, "kind": "sound"}
            for _word, pos, tag in moan_spans(plain)]


def onset_tags(plain, stage=None):
    """句首语气标签 +（弱阶段的）整句音域标签；没有可念的字就不出。"""
    if not plain or voice_tags.spoken_len(plain) <= 0:
        return []
    stage = normalize_stage(stage)
    tags = [{"tag": STAGE_TONE_TAGS[stage], "pos": 0, "kind": "tone"}]
    pair = STAGE_RANGE_TAGS.get(stage)
    if pair:
        tags.append({"tag": pair[0], "pos": 0,
                     "end": voice_tags.spoken_len(plain), "kind": "range"})
    return tags


def tags_for(plain, stage=None):
    """亲密句的全部标签：句首语气/音域 + 句中拟声词声音标签。

    不裁剪——上限交给 `voice_tags.cap_tags()`（`voice_tags.join` 内调用）。
    """
    if not plain:
        return []
    out = onset_tags(plain, stage)
    if not out:
        return []
    out.extend(moan_tags(plain))
    return out
