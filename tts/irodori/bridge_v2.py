# -*- coding: utf-8 -*-
"""桥的 v2 准备接口（P2）。规格：方案 §3.2。

与旧 `/v1/audio/speech` 的分工：
  - 旧接口一行不改（`prod-copy/bridge.py` 保持只读），v2 是**新增**路径；
  - v2 **不读写**桥的进程级全局 `_ASIDE_DEPTH` / `_ctx_state`：心声剥离已在会话解析层做完，
    这里只做"把已剥好的可说话文本译成日语、按 unit_id 逐项返回"；
  - 翻译模型/提示词/退路**不另选**：默认直接用旧桥的 `to_japanese`（惰性 import）。

修掉的两件事（旧 `to_japanese` 的坑）：
  ① 全局按源句限流，单元内并行翻译也不会把并发倍增；
  ② `"\\n".join(o for o in outs if o)` 会把空译文静默丢掉（听感上就是漏台词）—— v2 里空译文
     一律 `failed(stage=translation)`，绝不伪装成 no_audio。

源句乱序完成后按原顺序组装，任一句空译或失败都不能静默丢句。
"""
import asyncio
import inspect
import os
import re
import sys
import time
from dataclasses import dataclass

from fastapi import FastAPI, Request
from fastapi.responses import JSONResponse, Response

import cue_scope
import emotion_codebook
import intimate_tags
import scene_plan as SP
import tts_engine
import voice_caption
import voice_tags
from json_body import read_json_body    # 非 UTF-8 请求体（GBK）不再 500，见模块注释

KANA = re.compile(r"[\u3040-\u30ff]")
HAN = re.compile(r"[\u4e00-\u9fff]")
LATIN = re.compile(r"[A-Za-z0-9]")
# 中文独有的虚词：出现就基本可断定是中文（旧桥同判据，见 bridge.py:is_japanese）
CN_ONLY = re.compile(r"[的了吗吧呢这]")
# 加宽判据（2026-11-16）：汉字多的日语假名占比常常不到一半（`指揮官、今日はいい天気ですね。`
# 只有 6/13），原来会被判成中文再翻一遍 ⇒ 这句没有字幕。补一条「汉字全在日文字符集里」的路：
# 假名 ≥ JA_MIN_KANA 且占比 ≥ JA_MIN_KANA_RATIO，并且每个汉字都能用 cp932（日文 Shift_JIS）
# 编码。简体专用字（挥/说/们/还/让/对/时……）在 cp932 里编不出来，所以这条路收不进中文；
# 反过来日语用的汉字都在 cp932 里。常量与 `stream_server` 同名同值（那份是逐字照抄的副本）。
JA_MIN_KANA = 2
JA_MIN_KANA_RATIO = 0.25


def han_all_cp932(text: str) -> bool:
    """这段文本里的汉字是不是全都能用日文 Shift_JIS（cp932）编码。

    ponytail: 只用标准库，逐字 `encode("cp932")`；`stream_server` 有一份逐字相同的副本。
    """
    for ch in HAN.findall(text or ""):
        try:
            ch.encode("cp932")
        except UnicodeEncodeError:      # 简体专用字（挥、说、们……）走这里
            return False
    return True
# 可发音内容：字/词/假名/汉字（纯符号段不合成）
SPEAKABLE = re.compile(r"[\w\u3040-\u30ff\u4e00-\u9fff]")
SENT = cue_scope.SENT            # 切句判据的唯一来源（归属侧必须与翻译腿同一套，否则坐标会漂）
ASIDE = re.compile(r"（[^）]*）|\([^)]*\)|【[^】]*】|\[[^\]]*\]|<\|[^|]*\|>")

# ---- 译文全文进日志（2026-10-30）：默认关 ----------------------------------------
# 事故背景：日志只记 `len=` + sha256 ⇒ 「翻译偶尔译错」和「TTS 把上一句尾巴串过来」分不开。
# 公开仓库的用户默认**不落聊天原文**，只有显式 TTS_LOG_TEXT=1/true/yes 才写这一行。
def log_text_on() -> bool:
    return os.environ.get("TTS_LOG_TEXT", "").strip().lower() in ("1", "true", "yes")


def _brain_model() -> str:
    """首腿模型名（脑的 /health 决定的那个）。取不到就不写，绝不因此让翻译失败。

    **只从已加载的模块里取，绝不 `import bridge`**：9881 跑的是 `python bridge.py`，模块名是
    `__main__`，这里 import 会把 bridge.py 再完整导入一份、顶层代码（含 `bridge_v2.install`）重跑
    一遍 —— 与 `install()` 文档里那条警告同一个坑。
    """
    for name in ("bridge", "__main__"):
        fn = getattr(sys.modules.get(name), "brain_route", None)
        if callable(fn):
            try:
                return str((fn() or {}).get("model") or "")
            except Exception:               # noqa: BLE001 - 日志永远不许影响主路
                return ""
    return ""


def _log_translated(req, srcs, outs, emos, via_ex: bool) -> None:
    """一个单元一行：中文原文 → 日语译文 + 首腿模型 + 有没有走退路。"""
    if via_ex:
        # 情绪结构为 None ⇒ to_japanese_ex 没用上 JSON 那次结果，落回了 to_japanese（退路）
        fb = ",".join("no" if e else "yes" for e in emos)
    else:
        fb = "n/a"
    print("[translate-text] unit=%s model=%s fallback=%s zh=%s ja=%s"
          % (getattr(req, "unit_id", "") or "-", _brain_model() or "-", fb,
             " | ".join(srcs), " | ".join(outs)), flush=True)


# ---------------- 纯函数（无状态，可离线测） ----------------
def is_japanese(text: str) -> bool:
    """假名占比够高才算「本来就在说日语」；夹中文虚词一律按中文处理。

    2026-11-16 加宽：汉字多的日语（假名 <0.5）只要假名 ≥2、占比 ≥0.25、且汉字全在 cp932
    里，也算日语 —— 否则会被当中文再翻一遍，译文原样回来，这句就没字幕了。
    同日另一条：只要出现 cp932 编不出来的汉字（简体专用字：挥/说/们/还/让/对……）就是中文，
    先于占比判定 —— 「指挥官说おはよう」正好卡在 4/8=0.5，不然会被日语 TTS 按音读念出来。

    ponytail: 与旧桥 `bridge.py:is_japanese` 判据一致，等价性由 tests 逐条比对；
    落地时由 bridge.py 反向 import 本模块，避免两处判据漂移。`stream_server.looks_japanese`
    是逐字副本（那边要求独立，不跨模块 import），常量同名同值。
    """
    if CN_ONLY.search(text or ""):
        return False
    if not han_all_cp932(text):                         # 简体专用字 ⇒ 中文（硬门）
        return False
    kana = len(KANA.findall(text or ""))
    body = kana + len(HAN.findall(text or "")) + len(LATIN.findall(text or ""))
    if body <= 0:
        return False
    ratio = kana / body
    if ratio >= 0.5:                                    # 现有判据，不动
        return True
    return kana >= JA_MIN_KANA and ratio >= JA_MIN_KANA_RATIO


def pick_speech_slices(text: str):
    """语言选择（无状态纯函数）：有可用日语行就只念日语行，否则整篇当中文待译。

    返回 (mode, lines)。**先按行判断，再规整行内空白** —— 行结构一旦提前压平，双语回复就会
    被当成一段中文去翻译，然后把日语行再念一遍（P2 明确要避免的重复朗读）。
    """
    lines = [" ".join(l.split()) for l in (text or "").splitlines()]
    lines = [l for l in lines if l]
    ja = [l for l in lines if is_japanese(l)]
    if ja:
        return "ja", ja
    return "zh", ([" ".join(lines)] if lines else [])


def split_sentences(text: str):
    return [x.strip() for x in SENT.findall(text or "") if x.strip()]


_WS = re.compile(r"\s+")        # 含全角空格 U+3000（Python 的 \s 在 Unicode 模式下认它）


def same_text(a: str, b: str) -> bool:
    """两段文本**去掉所有空白**后是否完全相同。

    用途（2026-10-28）：`is_japanese` 的判据是"假名占一半"，`指揮官？` 这类纯汉字短句会被
    当成中文送进翻译腿，译文原样回来 —— 那不是一次真翻译，不该带翻译腿编的情绪与声音描述。
    """
    return _WS.sub("", a or "") == _WS.sub("", b or "")


def has_speakable(text: str) -> bool:
    return bool(SPEAKABLE.search(text or ""))


def split_for_translation(text: str):
    """切成送翻译的源句；不可发音的段（「……」）并回上一段（开头就是则并进下一段）。

    `……` 单独送翻译会得到空译文，整个单元就被判 `empty_translation` 失败、只剩字幕没声音
    （「实验做完了吗？……」实测踩到）。并回去时连同中间的终止标点一起带上，译文语气不丢。
    """
    out, pending = [], None
    for m in SENT.finditer(text or ""):
        s, e = m.span()
        if not m.group().strip():
            continue
        if has_speakable(m.group()):
            out.append([s if pending is None else pending, e])
            pending = None
        elif out:
            out[-1][1] = e
        elif pending is None:
            pending = s
    return [text[s:e].strip() for s, e in out]


# 半句保持「没说完」的语调（2026-10-25）：软切/力断/空闲冲刷出来的单元是句子的前半截，合成时若译文以「。」
# 「？」收尾，模型就按句子收尾的语调念完，下一个半句又从头起调。让译文以「、」结尾，念出来是延续的语调。
CONTINUE_TAIL = os.environ.get("ALBION_CONTINUE_TAIL", "1").lower() not in ("0", "false", "no", "off")
_CLOSERS = "」』）)】]\"'”’》〉 "
_FINAL_PUNCT = re.compile(r"[。．.？?！!]+$")


def continues(src: str, reason: str = "") -> bool:
    """这个单元的中文原文是不是「句子没说完」。有切分原因就信它（并排除自带句末标点的），否则只认逗号类结尾。"""
    t = (src or "").rstrip(_CLOSERS)
    if not t or t[-1] in "。！？!?…":
        return False
    if reason in ("soft", "force", "idle"):
        return True
    return t[-1] in "，、；：,;:"


def continue_tail(ja: str) -> str:
    """译文收尾改成「、」：句末的 。？！ 换成 、；已是 、，/ 省略号 / 波浪线 / 符号的保持；光秃秃的补一个 、。"""
    t = (ja or "").rstrip()
    if not t:
        return ja
    if t[-1] in "、，,":
        return t
    if _FINAL_PUNCT.search(t):
        return _FINAL_PUNCT.sub("、", t)
    if not t[-1].isalnum():          # …、〜、♡ 之类的收尾符号保持原样
        return t
    return t + "、"


# 不念的片段（2026-10-25）：URL、文件路径、代码残片。翻译模型遇到它们不翻译，而是自己编一句
# 「はい、指揮官。アルビオンに何かご用ですか？」念出去（实测 /product_id/RJ….html 就是这句）。
# 边界同时止于中日文字与全角标点：别把紧跟其后的「，」「了」一起吃掉；
# 前缀只排除 ASCII 词字符，粘在中文后面的路径（「看/a/b」）也能剥掉，而「和/或」这类不受影响。
_SEG = "[^\\s\\u3000-\\u303f\\u3040-\\u30ff\\u4e00-\\u9fff\\uff00-\\uffef]"
LINK = re.compile(
    r"(?:https?://|www\.)" + _SEG + r"*"                     # URL
    r"|[A-Za-z]:\\" + _SEG + r"*"                            # Windows 路径 X:\…
    r"|(?<![A-Za-z0-9_])~/" + _SEG + r"*"                    # ~/…
    r"|(?<![A-Za-z0-9_])/" + _SEG + r"+"                      # 以 / 开头（至少一个字符）
    r"|(?<![A-Za-z0-9_])" + _SEG + r"+(?:/" + _SEG + r"*){2,}",  # 含两个以上 / 的无空格片段
    re.I)
_ALLNUM = re.compile(r"[\d/]+$")     # 纯数字+斜杠（日期/比例/版本）不是路径，见 strip_links


def strip_links(text: str) -> str:
    """去掉不念的网址/路径/代码残片，空白规整；剩没剩可念的字由 `has_readable` 判。"""
    def repl(m):
        s = m.group(0)
        if _ALLNUM.match(s):          # 「2026/10/24」「1/2/3」：数字间的斜杠不是路径，照念
            return s
        return " "
    return " ".join(LINK.sub(repl, text or "").split())


def has_readable(text: str) -> bool:
    """还有汉字/假名可念（她的回复是中文：只剩拉丁字母的单元只可能是网址/路径/代码残片）。"""
    t = text or ""
    return bool(HAN.search(t) or KANA.search(t))


def aside_only(text: str) -> bool:
    """整段只是括号里的心声（防御：v2 理论上收不到，但契约要能明确回 no_audio(aside)）。"""
    t = (text or "").strip()
    return bool(t) and not has_speakable(ASIDE.sub("", t))


def count_by_order(results, order):
    """把乱序完成的结果按 unit 顺序取出（缺的不拿别人顶替）。"""
    return [results[u] for u in order if u in results]


# ---------------- 契约 ----------------
@dataclass(frozen=True)
class PrepareRequest:
    session_id: str
    generation: int
    unit_id: str
    voice: str
    source_range: tuple
    speech_text: str
    context_before: str = ""
    raw_text: str = ""               # 原始切片（含旁白/括号）；线索只在这里看得见
    # 规划版本（生产壳一定带）：**按版本**定跨句指令这类开关，桥侧环境变量不改写版本化请求
    plan_version: int = None
    cue_scope: bool = None           # 显式布尔（不带就按版本默认 / 构造参数 / 环境）
    cross_sentence: bool = None
    # 本 unit **之前**的原文字符串（壳按 unit.start 切）：跨 unit 的指令延续靠重放它得到，
    # 而不是桥持有会话状态 —— 只取决于文本，与 unit 取回顺序（翻译预取）无关。
    source_prefix: str = ""
    # 网关的切分原因（hard/soft/force/idle/finish）：判断这是不是「句子没说完」的半句；老调用方不带。
    unit_reason: str = ""


@dataclass(frozen=True)
class PrepareResult:
    unit_id: str
    status: str                      # ready | no_audio | failed
    source_unit_id: str = None
    ja_segments: tuple = ()
    reason: str = None               # no_audio: aside | symbols | empty
    stage: str = None                # failed: prepare | translation
    error: str = None
    translated: bool = False
    duration_ms: float = None

    def as_dict(self):
        return {"unit_id": self.unit_id, "status": self.status,
                "source_unit_id": self.source_unit_id,
                "ja_segments": [dict(s) for s in self.ja_segments],
                "reason": self.reason, "stage": self.stage, "error": self.error,
                "translated": self.translated, "duration_ms": self.duration_ms}


# ---- 长日文子段再切（2026-11-07）---------------------------------------------------
# 复现结论：90 字以上的日文块，模型会在「句尾」提前收尾并丢掉最后一整句（跨 5 个 seed、
# 跨 15.2/16.4/17.4 秒三个时长档位都一样，尾静音还有 0.5~1.0s 说明不是被预算挤掉），
# 对应 `inference_runtime` 里 `fixed_target_latent_steps` 那条「long-tail stability」警告。
# 58 字（12 秒）的块复测全部完整 ⇒ 在**生成 ja_segments 的地方**把超过 60 字的子段再切开，
# 9885 已经支持一个单元带多个子段（逐个 sub_index 送渲染），切点放这里不动 9885 的契约。
# 2026-12-17 v5：切段上限按引擎给（`ALBION_TTS_ENGINE`，与 9889 读同一份 local.env）：
#   v4.1 = 60 朗读字（上面实测的上限）；
#   v5   = 120 朗读字（v5 一次能合成 60 秒，少切几刀少一个气口）；
# `ALBION_JA_SEG_MAX` 可显式覆盖（任何引擎都生效；v4.1 不写就还是 60）。
JA_SEG_MAX_V4 = 60
JA_SEG_MAX_V5 = 120


def ja_seg_max(environ=None):
    """这个进程该用的切段上限（朗读字）。非法/非正的覆盖值按引擎默认。"""
    raw = str((os.environ if environ is None else environ)
              .get("ALBION_JA_SEG_MAX", "") or "").strip()
    if raw:
        try:
            n = int(raw)
            if n > 0:
                return n
        except ValueError:
            pass
    return JA_SEG_MAX_V5 if tts_engine.engine_name(environ) == "v5" else JA_SEG_MAX_V4


JA_SEG_MAX = ja_seg_max()
JA_SEG_MIN = 8           # 切出来的碎片低于这个字数就并回相邻段
_JA_SENT_END = "。！？!?"
_JA_COMMA = "、，,"
_JA_TRAIL = "」』）)】〕】\"'”’"      # 句末标点后面这些跟着留在左段


# ---- 亲密句不写自由描述，改走码本锚（2026-11-09 用户听感定档）----------------------
# 起因：亲密句开头那声「哈啊」经自由描述被折成 shy「小さな声で、語尾を消え入るように」，
# 听成了高潮尾声；连规划器明确判成 intimate/strong 的句子也一样，因为 free caption 会整段
# 盖掉规划器选的码本锚（`scene_plan._apply_voice_caption`）。样张实听（6 句 × 现状/强锚/弱锚）
# 用户定 Y：**只有带出一段喘息的强锚合格**，弱锚「柔らかく、優しく囁くように」对带拟声的句子
# 同样不合格（它只是一声「哈啊」的惊呼，没有喘息）。
#
# 所以这一处判断改成：**族是 intimate 时桥不写 `voice_caption`**，让规划器用训练过的码本锚
# （`emotion_codebook.LADDER["intimate"]` = 弱 A_WHISPER / 强 A_BREATHY，cfg 4.5，
# `plan_version=4` 带 `codebook_version=2`）。判据全部复用既有表，不新增词表：
#   * 族：`scene_plan._match`/`STYLE_FAMILY` 折一次，读不出来再用 `emotion_codebook.family_from_hint`；
#   * 拟声：`scene_plan.ONO`（只认词/句边界命中，复用它的 `_ono_hits`）+ 中文叹词；
#   * 档位：有拟声一律强档；没拟声按提示强度走 `emotion_codebook.tier_for`。
# 「有拟声 ⇒ 强锚」还要规划器真的落到强档，所以**同时把提示改成 breathy + 高强度**：
# `family_from_hint` 里 breathy 直接折成 intimate（且不再被高唤醒抢成 bright，
# `emotion_codebook.py:125-130`），档位由 `cue_level` 抬高到 ≥T_PROMOTE。这不是新词表，
# 是把"这句确实在喘"写进提示里。
INTIMATE_FAMILY = "intimate"
INTIMATE_STRONG_HINT = {"phonation": "breathy", "intensity": 0.9}
# 脑在 ACT 里标的阶段（人设约定见 `brain/agent/APPEND_SYSTEM.md`）：steady/fast/peak 一律
# 强锚，slow/after 有拟声才算强锚。2026-11-10 起这是语音侧第一手依据，句面词表退成后备。
INTIMATE_STAGES = ("slow", "steady", "fast", "peak", "after")
INTIMATE_STAGE_STRONG = frozenset(("steady", "fast", "peak"))
# 中文叹词：只在**句首或标点/空白之后**，且后面紧跟语气延长（啊/…/标点）才算——
# 「是啊，我也觉得」里的「啊」、句中的「好舒服啊」都不算。
_ZH_MOAN = re.compile(
    r"(?:^|[。！？!?…，,、\s])[哈啊嗯唔呜哼嗯](?:啊|呀|…|\.{3}|[！!？?，,、。\s]|$)")


# 高潮固定式标记：既给下面的拟声判定（「——っ！」这种整句只有标记、没有独立拟声词）
# 用，也给 `strip_nonclimax_bang` 用（带标记的「！」是表演本身，不能去掉）。
CLIMAX_MARKS = ("——っ", "んんんっ")


def moan_cues(ja_text, zh_text=""):
    """这句里有没有喘息/娇声拟声。返回命中的拟声词列表（空 = 没有）。

    日语侧复用 `scene_plan._ono_hits`（它已经处理了「あったかい」里「あっ」这种假命中）；
    中文侧只有叹词（`_ZH_MOAN`），因为拟声主要出现在译文里。

    高潮固定式（`CLIMAX_MARKS`）单独认（2026-11-09 补）：`scene_plan.ONO` 里没有单独的
    「っ」，中文侧的「——唔！」前面是破折号、`_ZH_MOAN` 也不认，于是「——っ！」整句
    一个拟声都命中不了 —— 可它恰恰是高潮那句。命中词就写标记本身。
    """
    hits = list(SP._ono_hits(ja_text or ""))
    hits.extend(m for m in CLIMAX_MARKS if m in (ja_text or ""))
    if not hits and _ZH_MOAN.search(zh_text or ""):
        hits.append("zh:叹词")
    return hits


def planned_family(emo, ja_text):
    """本单元**规划器那一侧**最可能定的族（桥侧近似，用于判断要不要写自由描述）。

    顺序与 `scene_plan.plan_units_v3` 一致：关键词表命中就听关键词表，读不出来再听提示。
    桥看不到规划器的 prev/上下文滞回，所以这只是**判断要不要写描述**的近似，不是替规划器决策
    ——真正的族/档位仍由规划器算，桥只是不再拿自由描述去盖它。
    """
    style = SP._match(ja_text or "")
    fam = SP.STYLE_FAMILY.get(style or "calm", "neutral")
    if fam == "neutral":
        fam = emotion_codebook.family_from_hint(
            emo, emotion_codebook.CODEBOOK_VERSION_V2) or "neutral"
    return fam


def _prior_text(req):
    """本单元之前的中文正文：`source_prefix`（本轮全部前缀）+ `context_before`（有界的尾巴）。

    2026-11-10：9885 开始发 `context_before`（`stream_server.translate_context`，本轮前缀的
    最后 120 字）。两条重叠时只留一份 —— 拼两遍既啰嗦，也会让 `_ctx_family` 把同一句读两次。
    """
    ctx = getattr(req, "context_before", "") or ""
    sp = getattr(req, "source_prefix", "") or ""
    if ctx and sp:
        if sp.endswith(ctx):
            ctx = ""
        elif ctx.endswith(sp):
            sp = ""
    return ctx + sp


# 中文前文亲密叹词（给 `_ctx_family` 认中文前文用，经 60 天真实回复统计定表）：
# 只保留亲密堆有命中且日常堆接近 0 的写法（去掉日常常见的「嗯嗯」「啊啊」「——唔」及 0 命中的「唔嗯」）；
# 伴随打哈欠/犯困线索时排除裸「哈啊」，避免深夜犯困台词被拉进亲密。
_ZH_CTX_MOAN = re.compile(r"(?:哈啊(?:啊|…|\.{3}|[！!])|啊嗯|嗯啊)")
_ZH_CTX_MOAN_STRONG = re.compile(r"(?:啊嗯|嗯啊)")
_ZH_CTX_YAWN = re.compile(r"哈欠|好困|真困|犯困|打瞌睡|困死了")


def _has_zh_intimate_moan(text) -> bool:
    """明确中文亲密叹词（与 `_ctx_family` 共用，带打哈欠/犯困排除）。"""
    t = text or ""
    if not _ZH_CTX_MOAN.search(t):
        return False
    return not (_ZH_CTX_YAWN.search(t) and not _ZH_CTX_MOAN_STRONG.search(t))


def _ctx_family(context_before):
    """前文的句面族（日语走关键词表；中文额外认明确亲密叹词 `_ZH_CTX_MOAN`）。"""
    ctx = context_before or ""
    fam = SP.STYLE_FAMILY.get(SP._match(ctx) or "calm", "neutral")
    if fam == "neutral" and _has_zh_intimate_moan(ctx):
        return INTIMATE_FAMILY
    return fam


def _has_scene_switch(emo, ja_text, zh_text):
    """本句有没有明确换戏信号（真哭/快哭、愤怒高唤醒负效价、当前句显式切到愤怒 ACT）。"""
    if (voice_caption.sob_of(zh_text, ja_text)
            or voice_caption.paren_cry(zh_text) == "cry"
            or voice_caption.cry_cue(zh_text)):
        return True
    if isinstance(emo, dict):
        va = emo.get("valence")
        ar = emo.get("arousal")
        if (isinstance(va, (int, float)) and not isinstance(va, bool)
                and isinstance(ar, (int, float)) and not isinstance(ar, bool)
                and va <= -0.35 and ar >= 0.6):
            return True
    act_emo = voice_caption.last_act_emotion(zh_text or "")
    if act_emo and act_emo[0] == "angry":
        return True
    return False


def _cry_blocks_intimate_anchor(emo, ja_text, zh_text):
    """哭戏优先：中文有哭的证据 + 情绪负向（valence<=-0.3）⇒ 返回证据名，别走亲密锚（#77）。

    为什么带 valence：74b 起「呜……」开头/「说好不哭」等也算快哭，亲密段里同样常见
    （「呜……好舒服」），只看文字分不开；亲密句的 valence 不会是负的。
    返回 `"sob"` / `"cue"`（`voice_caption.sob_of` / `cry_cue`）或 None。
    """
    va = emo.get("valence") if isinstance(emo, dict) else None
    if isinstance(va, bool) or not isinstance(va, (int, float)) or float(va) > -0.3:
        return None
    z = zh_text or ""
    if voice_caption.sob_of(z, ja_text or ""):
        return "sob"
    if voice_caption.cry_cue(z):
        return "cue"
    return None


# 跨轮兜底（2026-11-09，补 02 号那种「本轮第一句、只有拟声」）：9885 现在不发前文，
# 而本轮第一句连 `source_prefix` 都是空，句面又只能读成 bright —— 只剩「刚才有没有在亲密」
# 这一条线索可依。所以记下**上一次真的走亲密锚**的时刻（不管走的是哪条分支，2026-11-09）。
#
# 窗口 300s → 1800s（2026-11-09 用户第二次报）：上一次句面亲密是 20:32:06，下一轮 20:40:03，
# 隔 8 分钟 —— 用户打字回一轮就把 5 分钟的窗口耗光了，整轮 4 句全被判成 bright/strong cfg=3.0。
#
# shortcut（已知局限）：窗口内**日常的高唤醒句**也会被当成亲密句（「（兴奋）太好了！」这种
# 句面读不出族、只有高 arousal 的句子会被锚到 intimate），30 分钟不再有亲密句后自动恢复。
# 代价换的是「亲密对话中间隔几分钟打字也不会掉档」；按进程全局记，多会话并发时可能串场，
# 要分会话再按 session 记。
INTIMATE_RECENT_S = 1800.0
_last_intimate_at = None        # time.monotonic() 的时刻；None = 本进程还没走过亲密锚


def _intimate_recent(now=None):
    """上一次走亲密锚是否还在 `INTIMATE_RECENT_S` 窗口内。"""
    if _last_intimate_at is None:
        return False
    now = time.monotonic() if now is None else now
    return (now - _last_intimate_at) <= INTIMATE_RECENT_S


def act_intimate_stage(text):
    """源文本里**最后一条** ACT 的 `intimate` 阶段；没有 / 不在白名单 → None。

    非法值当没写（脑写错了不该让这句凭空变亲密，也不该 500），照旧走句面猜测。
    """
    payload = voice_caption.last_act_payload(text)
    if not payload:
        return None
    v = payload.get("intimate")
    if not isinstance(v, str):
        return None
    v = v.strip().lower()
    return v if v in INTIMATE_STAGES else None


def intimate_codebook_anchor(emo, ja_text, zh_text="", context_before="", *,
                             same_turn_intimate=False, unit_id=""):
    """族=intimate 时的码本锚决定。返回 dict 或 None（None = 照旧走自由描述）。

    返回 `{"family", "caption", "cfg", "tier", "hint", "why"}`：
    `caption/cfg` 是规划器**将要**用的码本锚（`plan_version=4` 口径，码本 v2），
    `hint` 是要合进 `emo` 的提示修正（没有就 None）。

    `context_before`（2026-11-09 补局限 1）：句面读不出族的**纯拟声短句**（「はぁっ……！」）
    在句面上永远是 bright/neutral，可它是不是亲密要看刚才在干什么。所以这类句子额外看前文：
    前文的句面族是 intimate ⇒ 按 intimate 强锚处理（`why="ctx+moan:…"`）；
    前文为空（本轮第一句，9885 不发 context_before 时每句都如此）⇒ 再用跨轮兜底
    `_intimate_recent()`（`why="recent+moan:…"`）。

    2026-11-09 第二次放宽（用户报「——っ！」「んんんっ……！！」「はぁぁ……！」「し、子宮口……」
    整轮落 bright/strong cfg=3.0），窗口内（或前文亲密时）再加两条：
      * 有拟声命中就**不再要求** `_is_interjection` —— 「し、子宮口……」这种带台词的句子
        句面读不出族、`_is_interjection` 也判不过，可它确实是亲密对话的一部分；
      * 没有拟声、句面 `SP._match` 读不出（None）、而 `planned_family` 是 bright 的句子，
        也按 `_hint_tier(emo)` 定档走锚（`why="recent+bright"` / `"ctx+bright"`）。
    2026-12-18 同条回复续判（`same_turn_intimate` 或 `ctx_intimate`）：
      * 仅限**同一条回复内**已进亲密（按 `(session_id, generation)` 记录或本轮前文含亲密线索）：
        后续无明确换戏信号、`style is None` 的子段（含 phonation soft / shy / sad）继承亲密锚
        （`why="turn+cont"` / `"ctx+cont"`），不再掉回日常 `voice_caption`；
      * 跨轮 30 分钟窗口 `_intimate_recent()` 条件**不放宽**，不把日常回复拉进亲密。
    窗口**外**的行为保持不变：句面亲密照旧走锚，其余一律 None（还是自由描述）。
    2026-12-18 哭戏优先（#77）：**句面关键词表判出亲密**那一支（无 ACT 阶段、也不在同条回复/
    前文亲密里），若中文原文有哭的证据（`sob_of` / `cry_cue`）且 `emo["valence"] <= -0.3`，
    不走亲密锚（return None）——D12 的「うっ/ん…」是抽泣，原来被 `SP._match` 判成亲密 style
    走了喘息锚、哭戏被念成喘。ACT 阶段那支与 `turn_intimate` 那支不动。
    """
    global _last_intimate_at
    # 脑自己标的阶段排在最前（2026-11-10）：句面可能只有台词、读不出族，可「现在进行到哪一步」
    # 只有她本人知道。`context_before` 是本单元之前的本轮原文、`zh_text` 是 raw_text —— 两者
    # 拼起来才覆盖「ACT 在首单元、后面几个单元只剩前缀」那种情况。没有这个键就一路照旧。
    stage = act_intimate_stage((context_before or "") + (zh_text or ""))
    if stage:
        hits = moan_cues(ja_text, zh_text)
        tier = "strong" if (stage in INTIMATE_STAGE_STRONG or hits) else _hint_tier(
            emo if isinstance(emo, dict) else {})
        ladder = emotion_codebook.ladder(INTIMATE_FAMILY)
        _last_intimate_at = time.monotonic()      # 标记亲密同样续期（跨轮兜底照旧）
        return {
            "family": INTIMATE_FAMILY,
            "caption": ladder[1] if tier == "strong" else ladder[0],
            "cfg": emotion_codebook.cfg_of(INTIMATE_FAMILY),
            "tier": tier,
            "hint": dict(INTIMATE_STRONG_HINT) if hits else None,
            "why": "act:%s" % stage,
        }
    if not isinstance(emo, dict):
        return None                          # 没有情绪依据：桥侧判不出族，照旧（规划器自己走码本）
    # 只认**句面**证据（关键词表判出 intimate）：耳语/气声这种 hint 自述单独成立的句子
    # （普通「（小声）今天好累」）不算——否则会连带改掉日常耳语行的声音描述。
    hits = moan_cues(ja_text, zh_text)
    style = SP._match(ja_text or "")
    ctx_intimate = _ctx_family(context_before) == INTIMATE_FAMILY
    turn_intimate = bool(same_turn_intimate) or ctx_intimate
    if SP.STYLE_FAMILY.get(style or "calm") == INTIMATE_FAMILY:
        # #77 哭戏优先：没有 ACT 阶段、也不在同条回复/前文亲密里时，句面亲密词表（うっ/ん… 等）
        # 可能是抽泣不是喘；中文有哭的证据 + valence 负向 ⇒ 让后面的 voice_caption 按哭描述。
        cry = None if turn_intimate else _cry_blocks_intimate_anchor(emo, ja_text, zh_text)
        if cry:
            print("[voice] unit=%s 哭戏优先，不走亲密锚（style=%s cry=%s valence=%.2f）"
                  % (unit_id or "-", style or "-", cry, float(emo.get("valence"))), flush=True)
            return None
        why = ("moan:%s" % "/".join(hits)) if hits else "hint:%s" % _hint_tier(emo)
    elif turn_intimate:
        near = "ctx" if ctx_intimate else "turn"
        if hits:
            why = "%s+moan:%s" % (near, "/".join(hits))        # 本条回复已在亲密：有声直接强锚
        elif style is None and not _has_scene_switch(emo, ja_text, zh_text):
            why = "%s+cont" % near                            # 同条回复无换戏信号且 style=None：续亲密
        else:
            return None
    elif _intimate_recent():
        # 跨轮 30 分钟窗口条件不放宽：只认 hits 或 (style is None and bright)
        if hits:
            why = "recent+moan:%s" % "/".join(hits)
        elif style is None and planned_family(emo, ja_text) == "bright":
            why = "recent+bright"
        else:
            return None
    else:
        return None                                          # 窗口外：与改动前逐字段一致
    tier = "strong" if hits else _hint_tier(emo)
    ladder = emotion_codebook.ladder(INTIMATE_FAMILY)
    _last_intimate_at = time.monotonic()      # 走了锚就续期（哪条分支都算，2026-11-09）
    if hits:
        hint = dict(INTIMATE_STRONG_HINT)
    elif why.endswith("+cont"):
        # 同条回复续亲密但无拟声：把发声方式设为 breathy，让规划器保持 intimate 族而不掉回 sad/neutral
        hint = {"phonation": "breathy"}
    else:
        hint = None
    return {
        "family": INTIMATE_FAMILY,
        "caption": ladder[1] if tier == "strong" else ladder[0],
        "cfg": emotion_codebook.cfg_of(INTIMATE_FAMILY),
        "tier": tier,
        "hint": hint,
        "why": why,
    }


# 非高潮纯拟声去「！」（2026-11-09，样张结论）：亲密族里「はぁ……！」这种孤立拟声，末尾的
# 「！」会让模型把它当一声惊呼念完（并跟着一段 ~0.9s 的收尾静音）；去掉后是拖着的喘息。
# 高潮固定式（`CLIMAX_MARKS`，定义在上面的拟声判定旁边）必须保留 —— 那个「！」是表演本身
# 的一部分。只改**送去渲染**的日文；字幕走中文源账本（`display.span`），一个字都不动。


def strip_nonclimax_bang(text):
    """亲密纯拟声句末尾的「！」去掉；不是拟声 / 是高潮固定式 / 本来没「！」⇒ 原样返回。"""
    t = (text or "").rstrip()
    if not t.endswith(("！", "!")):
        return text
    body = t.rstrip("！!").rstrip()
    if not body or any(m in body for m in CLIMAX_MARKS):
        return text
    if not SP._is_interjection(body):
        return text
    return body


def _hint_tier(emo):
    """没有拟声时：按提示强度估档（口径同 `emotion_codebook.tier_for` 的冷启动分支）。"""
    v = emo.get("intensity")
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        v = emo.get("arousal")
    if not isinstance(v, (int, float)) or isinstance(v, bool):
        v = 0.45
    return emotion_codebook.tier_for(INTIMATE_FAMILY, float(v))


def _ja_spoken_len(text):
    """朗读字数：空白和标点不算（与 render_queue._spoken_chars 同口径）。"""
    return sum(1 for ch in (text or "") if not ch.isspace() and ch.isalnum())


def _ja_skip_trail(text, end):
    """句末/逗号之后把尾随空格和收尾引号一并算进左段。"""
    while end < len(text) and (text[end].isspace() or text[end] in _JA_TRAIL):
        end += 1
    return end


def _ja_cut_at_sentence_end(text, limit):
    """最靠后的、切完前缀朗读字数不超过 limit 的句末位置；没有返回 None。"""
    best = None
    for i, ch in enumerate(text):
        if ch in _JA_SENT_END:
            end = _ja_skip_trail(text, i + 1)
            if _ja_spoken_len(text[:end]) <= limit:
                best = end
    return best


def _ja_cut_at_comma(text, limit):
    """没有句末可切时：在不超过 limit 的逗号里挑离整段中点最近的那个；没有返回 None。"""
    mid = _ja_spoken_len(text) / 2.0
    best, best_d = None, None
    for i, ch in enumerate(text):
        if ch in _JA_COMMA:
            end = _ja_skip_trail(text, i + 1)
            n = _ja_spoken_len(text[:end])
            if n <= limit:
                d = abs(n - mid)
                if best_d is None or d < best_d:
                    best, best_d = end, d
    return best


def _ja_split_text(text, limit=None):
    """把一段日文切成朗读字数 ≤ limit 的子段：先句末、再逗号、都没有就不切；超长递归再切。"""
    limit = JA_SEG_MAX if limit is None else limit
    if _ja_spoken_len(text) <= limit:
        return [text]
    cut = _ja_cut_at_sentence_end(text, limit)
    if cut is None:
        cut = _ja_cut_at_comma(text, limit)
    if cut is None or cut <= 0 or cut >= len(text):
        return [text]                    # 没有可用标点：不切，交给时长下限兜底
    return _ja_split_text(text[:cut], limit) + _ja_split_text(text[cut:], limit)


def _ja_merge_short(pieces):
    """碎段并回相邻段（规则：每段至少 JA_SEG_MIN 个字）。"""
    out = []
    for p in pieces:
        if out and _ja_spoken_len(p) < JA_SEG_MIN:
            out[-1] += p
        elif out and _ja_spoken_len(out[-1]) < JA_SEG_MIN:
            out[-1] += p
        else:
            out.append(p)
    return out


def _attach_text_tagged(seg, piece, tags):
    """把标签插回子段并校验剥标签后逐字等于 text；不等就不加并打一行日志。"""
    if not tags:
        seg.pop("text_tagged", None)
        return
    tagged = voice_tags.join(piece, tags)
    if voice_tags.strip_tags(tagged) == piece:
        seg["text_tagged"] = tagged
    else:
        seg.pop("text_tagged", None)
        print("[voice-tags] 剥除标签后与 text 不等，跳过 text_tagged (text_len=%d tagged_len=%d)"
              % (len(piece), len(tagged)), flush=True)


def _split_ja_segments(segs, limit=None):
    """把过长的子段切开；其它字段（emotion / voice_caption / …）原样复制，sub_index 重编号。

    只在文本上动刀：字幕走 `display.span`（源中文，一个单元一次），渲染按 `unit_id:sub_index`
    配对，所以切开只让音频更细，不会影响显示。
    """
    limit = JA_SEG_MAX if limit is None else limit
    tags_on = voice_tags.voice_tags_on()
    out = []
    for seg in segs:
        text = seg.get("text") or ""
        emo = seg.get("emotion")
        has_vtags = tags_on and isinstance(emo, dict) and "voice_tags" in emo
        vtags = emo.get("voice_tags") if (has_vtags and not seg.get("intimate")) else None
        clean_emo = {k: v for k, v in emo.items() if k != "voice_tags"} if has_vtags else emo

        def _make_child(piece, ptags):
            child = dict(seg)
            child["text"] = piece
            if has_vtags:
                if clean_emo:
                    child["emotion"] = dict(clean_emo)
                else:
                    child.pop("emotion", None)
            if vtags:
                _attach_text_tagged(child, piece, ptags)
            return child

        if _ja_spoken_len(text) <= limit:
            out.append(_make_child(text, voice_tags.cap_tags(vtags, text=text) if vtags else None))
            continue
        pieces = _ja_merge_short(_ja_split_text(text, limit))
        piece_tags = voice_tags.split_for_pieces(pieces, vtags) if vtags else [None] * len(pieces)
        for piece, ptags in zip(pieces, piece_tags):
            out.append(_make_child(piece, ptags))
    for i, seg in enumerate(out):
        seg["sub_index"] = i
    return out


def _plan_version(v):
    """只认真整数（`True` 是 bool，不是版本号）。"""
    return v if isinstance(v, int) and not isinstance(v, bool) else None


def parse_request(body: dict) -> PrepareRequest:
    return PrepareRequest(
        session_id=str(body["session_id"]), generation=int(body.get("generation", 0)),
        unit_id=str(body["unit_id"]), voice=str(body.get("voice", "albion")),
        source_range=tuple(body.get("source_range") or ()),
        speech_text=str(body.get("speech_text") or ""),
        context_before=str(body.get("context_before") or ""),
        raw_text=str(body.get("raw_text") or ""),
        plan_version=_plan_version(body.get("plan_version")),
        cue_scope=body.get("cue_scope") if isinstance(body.get("cue_scope"), bool) else None,
        cross_sentence=(body.get("cross_sentence")
                        if isinstance(body.get("cross_sentence"), bool) else None),
        source_prefix=str(body.get("source_prefix") or ""),
        unit_reason=str(body.get("unit_reason") or ""))


# ---------------- 服务 ----------------
# 预取深度与窗口（2026-11-10）：9885 的预取深度从写死 1 改成 `ALBION_PREFETCH_DEPTH`（默认 2），
# 桥这边的每会话窗口必须 ≥ 深度+1（"正在处理的那个" + 提前翻译的那几个），否则多出来的预取
# 会被判 `session_window` 直接失败、整句不念。两个环境变量都读同一份，谁也没配就跟默认走。
def _env_int(name, default):
    try:
        return int((os.environ.get(name) or "").strip() or default)
    except ValueError:
        return default


PREFETCH_DEPTH = max(0, _env_int("ALBION_PREFETCH_DEPTH", 2))
# 每会话窗口 = 深度 + 1（当前单元 + 预取的几个）；显式 `ALBION_SESSION_WINDOW` 可覆盖。
DEFAULT_SESSION_WINDOW = max(2, _env_int("ALBION_SESSION_WINDOW", PREFETCH_DEPTH + 1))
# 全局在途翻译数：深度 2 时正好让两个预取并排跑（与改前一样是 2，不给上游加压力）。
DEFAULT_MAX_IN_FLIGHT = max(2, _env_int("ALBION_TRANSLATE_IN_FLIGHT", PREFETCH_DEPTH))


def _accepts_kw(fn, name: str, *, allow_varkw: bool = False) -> bool:
    """检查目标函数是否接受指定关键字参数；`allow_varkw=False` 避免误匹配 Mock(`**kwargs`)。"""
    try:
        params = inspect.signature(fn).parameters
    except (TypeError, ValueError):
        return False
    if name in params:
        return True
    return allow_varkw and any(p.kind == inspect.Parameter.VAR_KEYWORD for p in params.values())


def _accepts_context(fn) -> bool:
    """检查翻译函数是否接受 `context` 关键字参数（兼容只收 1 个位置参数的老测试桩）。"""
    return _accepts_kw(fn, "context", allow_varkw=True)


def _call_translate_ex(fn, seg: str, context: str = "", *, voice_tags=None, unit_id: str = ""):
    """调用 `translate_ex`，按参数签名兼容透传 `context` / `voice_tags` / `unit_id`。"""
    kwargs = {}
    ctx = (context or "").strip()
    if ctx and _accepts_context(fn):
        kwargs["context"] = ctx
    if voice_tags is not None and _accepts_kw(fn, "voice_tags"):
        kwargs["voice_tags"] = voice_tags
    if unit_id and _accepts_kw(fn, "unit_id"):
        kwargs["unit_id"] = unit_id
    return fn(seg, **kwargs) if kwargs else fn(seg)


class PrepareService:
    """全局最多 `max_in_flight` 个源句翻译在途；每会话最多 `session_window` 个单元有人等待。"""

    def __init__(self, translate, translate_ex=None, cues=None, *,
                 max_in_flight=DEFAULT_MAX_IN_FLIGHT, session_window=DEFAULT_SESSION_WINDOW,
                 cue_scope=None, cross_sentence=None, retry_empty=True):
        self._translate = translate                       # 同步可调用 str->str（旧桥 to_japanese 即可）
        self._retry_empty = bool(retry_empty)             # 生产 bridge 内部已按截止时间重试，传 False 避免叠加
        # 可选：str -> [中文源线索]，从**原始切片**抽（旁白/括号在 speech_text 里已被剥离）
        self._cues = cues
        # cue 按源句归属（`ALBION_CUE_SCOPE`，默认关；显式布尔可覆盖环境）。
        # 关 ⇒ 本类行为逐字段等于加它之前那版（cue 只挂首段、标 unknown_first_segment）。
        self._cue_scope = cue_scope
        # 跨句指令（`ALBION_CROSS_SENTENCE`，v4/v5 时代默认关；v6 侧默认开）：
        # 需要 cue 归属先打开（身份是它的前提）；关 ⇒ 与加它之前逐字段相同。
        self._cross = cross_sentence
        self._scope_seq = 0                               # 无 source_range 时的单元号（只用于身份唯一）
        # 可选：str -> (日语, 情绪|None)。给了就用它（同一次调用顺带判情绪），
        # 没给/抛错都退回上面的老路径 —— 译文永远优先。
        self._translate_ex = translate_ex
        self._sem = asyncio.Semaphore(max_in_flight)
        self.max_in_flight = max_in_flight
        self.session_window = session_window
        # 阶段 3d：句末非语言 emoji 的**每条回复 1 个**额度（开关默认关，关着时这张表永远是空的）
        self._emoji_budget = voice_caption.EmojiBudget()
        # 本条回复是否已进亲密（按 (session_id, generation) 有界记录，供同条回复续判，不跨回复污染）
        self._intimate_turns = {}
        self._max_intimate_turns = 64
        self._held = {}                                   # session_id -> set((generation, unit_id))
        self._running = {}                                # (session_id, generation, unit_id) -> Task
        self._waiters = {}                                # 同一 unit 当前仍在等待的请求数
        self._in_flight = 0
        self.stats = {"prepares": 0, "ready": 0, "no_audio": 0, "failed": 0, "peak_in_flight": 0}

    async def prepare(self, req: PrepareRequest) -> PrepareResult:
        t0 = time.perf_counter()
        self.stats["prepares"] += 1
        mode, lines = pick_speech_slices(req.speech_text)      # ← 传原文：行结构是判据的一部分
        text = " ".join(lines)
        if not text:
            return self._done(self._no_audio(req, "empty", t0))
        if not has_speakable(text):
            return self._done(self._no_audio(req, "symbols", t0))
        if aside_only(text):
            return self._done(self._no_audio(req, "aside", t0))
        if not has_readable(strip_links(text)):
            # 纯网址/纯路径/纯代码/英文残片（2026-10-25）：念出来就是噪声，翻译腿还会给它们编一句寒暄。
            # 提前判 no_audio：不占翻译名额，也不至于走空译文重试再报 failed（字幕照常由壳显示）。
            return self._done(self._no_audio(req, "symbols", t0))

        if mode == "ja":
            return self._done(self._ready(req, lines, t0, translated=False))

        key = (req.session_id, req.generation, req.unit_id)
        running = self._running.get(key)
        held = self._held.setdefault(req.session_id, set())
        unit = (req.generation, req.unit_id)
        if unit not in held and len(held) >= self.session_window:
            return self._done(self._failed(req, "prepare", "session_window", t0))
        held.add(unit)
        if running is None:
            running = asyncio.ensure_future(self._translate_unit(req, t0))
            self._running[key] = running
            # 在途登记保留到翻译结束：同 ID 重试仍共享结果，全局线程限流也不提前释放。
            running.add_done_callback(lambda t: self._running.pop(key, None))
        self._waiters[key] = self._waiters.get(key, 0) + 1
        try:
            return self._done(await asyncio.shield(running))
        finally:
            self._waiters[key] -= 1
            if not self._waiters[key]:
                self._waiters.pop(key)
                held.discard(unit)
                if not held:
                    self._held.pop(req.session_id, None)

    def _is_pre_translate_intimate(self, req: PrepareRequest) -> bool:
        """翻译前即能判出的亲密单元（宁漏勿多，绝不误伤日常句）。

        只用翻译前已有的证据：ACT `intimate` 阶段、本句/前文中文亲密叹词（`_ZH_CTX_MOAN`）、
        本条回复已标过的亲密轮状态（`_is_intimate_turn`）。跨轮 30 分钟窗口不用。
        """
        src_text = req.raw_text or req.speech_text
        prior = _prior_text(req)
        if act_intimate_stage(prior + src_text):
            return True
        if _has_scene_switch(None, "", src_text):
            return False
        if _has_zh_intimate_moan(src_text):
            return True
        if _ctx_family(prior) == INTIMATE_FAMILY:
            return True
        return self._is_intimate_turn((req.session_id, req.generation))

    async def _translate_unit(self, req: PrepareRequest, t0) -> PrepareResult:
        """源句并行、全局限流、按源序组装。异常不取消工作线程或提前释放全局翻译名额。"""
        lines = pick_speech_slices(req.speech_text)[1]
        text = " ".join(lines)
        segs = split_for_translation(text)
        # 亲密单元（翻译前即可确认）：`_ready` 会用 `intimate_tags` 覆盖译文标签，跳过标签提示省耗时。
        vtags_arg = False if self._is_pre_translate_intimate(req) else None
        # 单句**送含标点的原文**（与旧桥 bridge.py:191-203 一致：问号/感叹号影响译文语气）；
        # 多句才逐句送（旧桥同样逐句，只是它会把空译文静默丢掉）。
        inputs = [text] if len(segs) <= 1 else segs
        async def tr(seg):
            async with self._sem:
                self._in_flight += 1
                self.stats["peak_in_flight"] = max(self.stats["peak_in_flight"], self._in_flight)
                try:
                    async def once():
                        if self._translate_ex is not None:
                            ja, emo = (await asyncio.to_thread(
                                _call_translate_ex, self._translate_ex, seg, req.context_before,
                                voice_tags=vtags_arg, unit_id=req.unit_id)) or ("", None)
                        else:
                            ja, emo = await asyncio.to_thread(self._translate, seg), None
                        return (ja or "").strip(), emo
                    ja, emo = await once()
                    if not ja and self._retry_empty:
                        ja, emo = await once()
                    return ja, emo
                finally:
                    self._in_flight -= 1
        results = await asyncio.gather(*(tr(seg) for seg in inputs), return_exceptions=True)
        error = next((r for r in results if isinstance(r, BaseException)), None)
        if error is not None:
            return self._failed(req, "translation", type(error).__name__, t0)
        outs, emos = zip(*results) if results else ((), ())
        if any(not o for o in outs):
            return self._failed(req, "translation", "empty_translation", t0)
        if CONTINUE_TAIL and continues(text, req.unit_reason):
            outs = (*outs[:-1], continue_tail(outs[-1]))      # 只动单元最后一段：前面的段是完整句子
        if log_text_on():
            _log_translated(req, inputs, outs, emos, self._translate_ex is not None)
        return self._ready(req, outs, t0, translated=True, emotions=emos)

    # ---- 内部 ----
    def _done(self, res: PrepareResult):
        self.stats[res.status] = self.stats.get(res.status, 0) + 1
        return res

    def _switches(self, req):
        """本请求的两个开关：① cue 按源句归属、② 跨句指令。返回 `(scoped, cross)`。

        **版本隔离**（Sol 第 13 轮第二条）：请求带了 `plan_version`（生产壳一定会带）时，两个开关
        都按**版本**定，与规划器 `scene_plan` 的口径逐条对齐 ——
          * cue 归属：v6 默认开、v4/v5 默认关，`ALBION_CUE_SCOPE` 在两版都能显式改（与
            规划器 `_cue_scope_on(body, default=v6)` 同口径：桥与规划器必须同一套判据，
            否则身份盖不上、规划器只能记 scope_unknown）；
          * 跨句指令：v6 才可能开 —— v4/v5 一律关，**桥侧环境变量不能把它打开**（规划器那边是
            `v6 and _cross_sentence_on(...)`，同理）。于是"把壳切回 v5 就逐字段回退"在任何桥侧
            环境变量下都成立。
        没带版本的旧调用（离线替身 / 直调）才回落到构造参数与环境，行为与加这段之前相同。
        """
        pv = _plan_version(getattr(req, "plan_version", None))
        explicit = getattr(req, "cue_scope", None)
        if isinstance(explicit, bool):
            scoped = explicit
        elif isinstance(self._cue_scope, bool):
            scoped = self._cue_scope
        else:
            scoped = cue_scope.enabled(None, default=(pv >= 6) if pv is not None else False)
        return scoped, self._cross_switch(getattr(req, "cross_sentence", None), pv)

    def _cross_switch(self, explicit, pv):
        """跨句指令的**最终**开关值（与规划器 `v6 and _cross_sentence_on(body)` 同口径）。

        **版本最优先**（Sol 第 14 轮第二条）：`pv < 6` 一律 False —— 在这之前返回，请求显式布尔、
        构造参数、环境变量都改不了它（旧实现先看显式值，`_cross_switch(True, 5) == True` 是个旁路）。
        带了版本且 ≥6 才轮到：显式值 > 构造参数 > 环境（`ALBION_CROSS_SENTENCE=0/false/off/no` 是关）。
        """
        if pv is not None and pv < 6:
            return False                     # v4/v5：跨句一律关
        if isinstance(explicit, bool):
            return explicit
        if isinstance(self._cross, bool):
            return self._cross
        if pv is None:                       # 旧调用（无版本）：看环境，行为不变
            return cue_scope.cross_enabled(None)
        return cue_scope.cross_enabled(None, default=True)    # v6：`ALBION_CROSS_SENTENCE=0` 可关

    def _ready(self, req, lines, t0, translated, emotions=None):
        src_text = req.raw_text or req.speech_text
        # 2026-10-28：只有**真翻译过**的单元才带翻译腿的证据（情绪标量 + 声音描述）。
        # 日语直通（translated=False），以及译文与原文只差空白（`is_japanese` 把纯汉字短句
        # 判成中文时，翻译腿会把原文原样送回来）都按日语直通处理：
        #   * 声音描述：`caption_for` 拿不到情绪标量时几乎全落到 neutral 档，会把规划器按
        #     日语表面线索定的族/档（码本锚 + cfg 4.0/4.5）整片盖掉；
        #   * 情绪标量：翻译腿对这种单元没有真依据（实测同一句连发 3 次给 3 种提示）。
        # cue 不受影响：它来自原文里看得见的括号/emoji，不是翻译腿的产物，日语直通路径同样保留。
        passthrough = not translated or same_text("".join(lines), req.speech_text or src_text)
        cues = self._cues(src_text) if self._cues else None
        raw_scoped, cross = self._switches(req)
        scoped = bool(raw_scoped) and cues is not None
        cross = scoped and bool(cross)                        # 身份是跨句的前提
        # 跨 unit 的指令延续：重放本 unit 之前的源文本（纯函数，与取回顺序无关）
        carried = cue_scope.active_directive(getattr(req, "source_prefix", "") or "") if cross else None
        rows, sdiag = (None, None)
        if scoped:            # 归属按**中文原文的 code point 跨度**做（别拿中文下标当日语下标）
            rows, sdiag = cue_scope.attribute(src_text, cues, len(lines),
                                              unit_key=self._unit_key(req), cross_sentence=cross,
                                              cross_in=carried)
        segs = []
        for i, t in enumerate(lines):
            seg = {"sub_index": i, "text": t}
            emo = (emotions[i] if (not passthrough and emotions and i < len(emotions)) else None)
            if emo is None and passthrough and voice_caption.voice_caption_on():
                # 直通单元没有翻译腿的情绪，但亲密码本锚仍要能落 `hint`/`intimate_anchor`
                # （2026-11-10 直出日语）。空 dict 的语义仍然是"没有情绪"（`if emo:` 为假），
                # 锚真命中时 `_voice_fields` 往里写，下面的 `if emo:` 才把字段挂到段上。
                emo = {}
            if scoped:
                mine = rows[i] if i < len(rows) else []
                emo = dict(emo or {})
                emo["src_scope"] = {"id": sdiag["ids"][i], "basis": sdiag["basis"],
                                    "sentence": (i if sdiag["ids"][i] else None),
                                    "unknown": len(sdiag["unknown"]), "quoted": sdiag["quoted"],
                                    "cross_sentence": sdiag["cross_sentence"]}
                if mine:
                    emo["src"] = mine      # 只带**本子段源句**的线索；判不出归属就不带
            elif cues and i == 0:
                # 现状（开关关时的旧行为，别再当成已解决）：cue 属于原文哪一句需要
                # "中文子句 ↔ 日文子段"的对齐，这里只保证**不向后广播**：cue 只挂首段，
                # 作用域标 unknown。若 cue 其实属于第二句，它会挂错段 —— 打开
                # `ALBION_CUE_SCOPE` 走上面那条按源句归属的路径。
                emo = dict(emo or {})
                emo["src"] = cues          # 线索跟着情绪一起走：退路（老翻译）时也不丢
                emo["src_scope"] = "unknown_first_segment"
            elif cues and i > 0:
                emo = dict(emo or {})
                emo["src_scope"] = "unknown_after_first_segment"
            text, extra = self._voice_fields(req, t, emo, translated=not passthrough)
            seg["text"] = text
            # 情绪字段在 `_voice_fields` **之后**才挂：亲密码本锚可能在那一层刚写进 `emo`
            # （2026-11-10 直通路径，`emo` 进来时是空的）。空 dict 仍然不挂（= 没有情绪依据）。
            if emo:
                seg["emotion"] = emo            # 可缺字段：缺了规划器就只用关键词表，不影响译文
            if extra:
                seg.update(extra)
            segs.append(seg)
        # 长日文子段再切（2026-11-07）：>60 朗读字的子段模型会提前收尾并吞掉最后一句，
        # 在交给 9885 之前切开；emotion/voice_caption 等字段原样复制，sub_index 重编号。
        segs = _split_ja_segments(segs)
        # 亲密段 + 日语直通补标签（2026-12-17/18，ALBION_VOICE_TAGS=1）：
        #   * 亲密句（无论直通还是中译日，只要本句走了亲密锚或 ACT 有 intimate 阶段）：
        #     统一用 `intimate_tags` 按阶段 + 强锚/短拟声规则出标签（覆盖翻译腿的普通语气标签）；
        #   * 非亲密日语直通句：只套声音兜底（ふふ→轻笑、はぁ→叹气），不加语气标签；
        #   * 非亲密中译日句：保持 `_split_ja_segments` 里翻译腿写好的 `text_tagged` 不动。
        # 放在 `_split_ja_segments` 之后：切开后的每个子段按自己的文本重算位置，标签不会漂。
        if voice_tags.voice_tags_on():
            stage = act_intimate_stage(_prior_text(req) + src_text)
            for seg in segs:
                emo_seg = seg.get("emotion") if isinstance(seg.get("emotion"), dict) else {}
                anchor_tier = emo_seg.get("intimate_anchor")
                intimate = bool(seg.get("intimate") or anchor_tier or stage)
                text = seg.get("text") or ""
                if intimate:
                    tags = intimate_tags.tags_for(text, stage, anchor_tier=anchor_tier)
                    _attach_text_tagged(seg, text, tags)
                elif passthrough:
                    tags = voice_tags.apply_sound_fallback(text, [])
                    _attach_text_tagged(seg, text, tags)
        return PrepareResult(unit_id=req.unit_id, status="ready", source_unit_id=req.unit_id,
                             ja_segments=tuple(segs), translated=translated, duration_ms=_ms(t0))

    def _mark_intimate_turn(self, key):
        self._intimate_turns[key] = True
        while len(self._intimate_turns) > self._max_intimate_turns:
            self._intimate_turns.pop(next(iter(self._intimate_turns)))

    def _is_intimate_turn(self, key) -> bool:
        return key in self._intimate_turns

    def _voice_fields(self, req, ja_text, emo, translated=True):
        """阶段 3d：给一个子段加受控声音描述与句末非语言 emoji。返回 `(文本, 附加字段|None)`。

        开关默认**关**（`ALBION_VOICE_CAPTION` / `ALBION_VOICE_EMOJI`）：关着时原样返回、
        附加字段为 None，准备结果逐字段不变。开着时：

          * `voice_caption`：只由 `voice_caption` 的词表拼（声音动作词 + 「少し/とても」前缀），
            没通过校验就**不加** —— 规划器看不到这个字段，自然回原来的码本锚路径；
          * emoji：先剥掉译文里**所有** emoji（模型自己写的位置/个数不受控），再按「每条回复
            最多 1 个」（`EmojiBudget` 按 session+generation 记账）追加一个白名单 emoji。
            台词本身在笑/叹气/打哈欠/真哭才算有，判据看中文原文 + 日语译文；
          * **真哭只判一次**：`sob_of(req.raw_text, ja_text)` 同时喂给 caption 与 emoji，
            两边不会一个说真哭、一个说快哭（😭 只跟真哭走）。

        `translated=False`（2026-10-28）：本子段不是真翻译（日语直通，或译文与原文只差空白）——
        没有翻译腿的情绪依据，**不写** `voice_caption`（写出来几乎全是 neutral 档描述，会把
        规划器按日语表面线索定的族/档整片盖掉）。emoji 不受这条限制，行为与以前一致。
        """
        caption_on = translated and voice_caption.voice_caption_on()
        emoji_on = voice_caption.voice_emoji_on()
        v5_engine = tts_engine.engine_name() == "v5"
        # 亲密码本锚**不依赖翻译腿的情绪**（2026-11-10 直出日语）：亲密段由脑直接写日语，
        # 单元走的是日语直通（`translated=False`）。原来 `caption_on` 把整块都关了 ⇒ 直通时
        # 连 `intimate_codebook_anchor` 都不跑，亲密句只能拿自由描述/规划器自己的判断。
        # 这里把两件事拆开：锚看 `ALBION_VOICE_CAPTION` 开关，**自由描述**仍只在真翻译过时写
        # （直通没有情绪标量，写出来几乎全是 neutral 档，会把族/档整片盖掉）。
        anchor_on = voice_caption.voice_caption_on()
        if not anchor_on and not emoji_on and not v5_engine:
            return ja_text, None
        if not isinstance(emo, dict):
            emo = {}            # 锚要写 hint/intimate_anchor：没有情绪依据时也得有个落点
        zh_text = req.raw_text or req.speech_text
        sob = voice_caption.sob_of(zh_text, ja_text)
        extra = {}
        text = ja_text
        if emoji_on or v5_engine:
            text, stripped = voice_caption.strip_emoji(text)
            if stripped:
                print("[voice] unit=%s 剥掉 %d 个不受控 emoji" % (req.unit_id, stripped),
                      flush=True)
            # v5 未训 emoji（OOV 字节 token 会合成杂音）：只剥不追加；v4.1 照旧追加。
            if emoji_on and not v5_engine:
                pick = voice_caption.pick_emoji(req.raw_text, req.speech_text, ja_text, sob=sob)
                key = (req.session_id, req.generation)
                if pick and self._emoji_budget.take(key):
                    text = text.rstrip() + pick
        if anchor_on:
            # 哭腔延续：把本单元之前的中文原文交给 caption（同一段落最后 2 句里有哭就延续）；
            # `ALBION_VOICE_CARRY=0` 或没有前文时与以前逐字段一致。😭 仍只判本句。
            # 明示「喘」线索不写自由描述：自由描述里 breath→coq 是「鼻にかけて、柔らかく、
            # 甘える」（撒娇），不是喘；留给规划器用训练过的喘息锚
            # `息を荒くして、甘く喘ぐように、近い距離で`（cfg 4.5）。
            # 前文：source_prefix（本单元之前的**全部**原文，一直都有）+ context_before
            # （2026-11-10 起 9885 会发，有界 120 字，是 source_prefix 的尾巴）。
            # `_prior_text` 去重：两条重叠时只留一份，别把同一段前文拼两遍。
            turn_key = (req.session_id, req.generation)
            anchor = intimate_codebook_anchor(
                emo, ja_text, zh_text, context_before=_prior_text(req),
                same_turn_intimate=self._is_intimate_turn(turn_key), unit_id=req.unit_id)
            if anchor:
                self._mark_intimate_turn(turn_key)
                # 亲密句：**不写** `voice_caption`，让规划器的码本锚说了算（见 anchor 的注释）。
                # 有拟声时同时把提示抬成 breathy + 高强度，规划器才会落到强锚而不是弱锚。
                if anchor["hint"]:
                    emo.update(anchor["hint"])
                # 桥的判定要让下游看得见（2026-11-09）：
                #  * `emo["intimate_anchor"]`：规划器 v4 的弱线索闸门不得把 phonation 剥掉
                #    （否则「あっ……！」那种句面读不出族的拟声会被折成 bright/strong，样张 B:1）；
                #  * 段级 `intimate`：9885 用它给句尾气口选 `ALBION_GAP_INTIMATE`（0.3s）。
                emo["intimate_anchor"] = anchor["tier"]
                extra["intimate"] = True
                # 非高潮纯拟声去「！」（只动渲染文本，字幕不受影响）
                text = strip_nonclimax_bang(text)
                print("[voice] unit=%s 亲密句走码本锚 %s/%s（%s）"
                      % (req.unit_id, anchor["family"], anchor["tier"], anchor["why"]), flush=True)
            elif caption_on and not voice_caption.breath_cue_prefers_codebook(emo, ja_text, zh_text):
                caption = voice_caption.caption_for(
                    emo, ja_text, zh_text, prefix=getattr(req, "source_prefix", "") or "")
                if caption:
                    extra["voice_caption"] = caption
        return text, (extra or None)

    def _unit_key(self, req):
        """本单元的源范围（壳侧 `source_range`）——源句身份 `<key>#<句号>` 的前缀。

        有了它，"同一源句的两个子段"共享身份、"不同单元的第 0 句"不会撞号（否则重号会被
        规划器误判成"同一条指令的续片"）。壳没给范围（离线/直调）时退回本进程内的单元序号。
        """
        sr = getattr(req, "source_range", None) or ()
        if len(sr) == 2:
            return "%s-%s" % (sr[0], sr[1])
        self._scope_seq += 1
        return "call%d" % self._scope_seq

    def _no_audio(self, req, reason, t0):
        return PrepareResult(unit_id=req.unit_id, status="no_audio", reason=reason, duration_ms=_ms(t0))

    def _failed(self, req, stage, error, t0):
        return PrepareResult(unit_id=req.unit_id, status="failed", stage=stage, error=error,
                             duration_ms=_ms(t0))


def _ms(t0):
    return round((time.perf_counter() - t0) * 1000.0, 2)


def make_bridge_translator():
    """复用旧桥翻译腿（模型/提示词/退路都不另选）；首次调用才 import，避免循环依赖。"""
    state = {}

    def translate(text: str) -> str:
        if "fn" not in state:
            d = os.environ.get("ALBION_BRIDGE_DIR") or os.path.dirname(os.path.abspath(__file__))  # 默认本目录（tts/irodori）
            if d not in sys.path:
                sys.path.insert(0, d)
            import importlib
            state["fn"] = importlib.import_module("bridge").to_japanese
        return state["fn"](text)

    return translate


def install(app, translate=None, translate_ex=None, cues=None, emotion_degraded=None, **kw):
    """把 v2 路由挂到**已有**的桥 app 上（方案要求不加第四个常驻服务）。

    生产落地只需在 `bridge.py` 末尾加一行：`bridge_v2.install(app, translate=to_japanese)`。
    **要显式传 translate**：bridge.py 支持以脚本方式启动，此时它的模块名是 `__main__`，
    默认的惰性 `import bridge` 会把同一个文件再导入一份（两套模块状态）。端口与旧路由都不动。
    `translate_ex` 可选：给了就用它（翻译同一次调用顺带出情绪结构）。
    `emotion_degraded` 可选：无参可调用，返回情绪翻译主路是否不可用；/v2/health 原样带出（不给就恒为 False）。
    """
    svc = PrepareService(translate or make_bridge_translator(), translate_ex, cues=cues, **kw)
    app.state.prepare_v2 = svc

    @app.post("/v2/prepare")
    async def v2_prepare(request: Request):
        try:
            body = await read_json_body(request)
            req = parse_request(body)
        except Exception as e:
            return JSONResponse({"status": "failed", "stage": "prepare",
                                 "error": "bad_request: %s" % str(e)[:120]}, status_code=400)
        pending = asyncio.create_task(svc.prepare(req))

        async def disconnected():
            # JSON body 已读完，此后 receive 只需等待断开事件，不轮询、不额外占超时窗口。
            while (await request.receive())["type"] != "http.disconnect":
                pass

        watcher = asyncio.create_task(disconnected())
        try:
            done, _ = await asyncio.wait((pending, watcher), return_when=asyncio.FIRST_COMPLETED)
            if pending in done:
                return JSONResponse(pending.result().as_dict())
            return Response(status_code=499)
        finally:
            # 普通 HTTP handler 不会随客户端断开自动取消，主动结束等待才能归还会话名额。
            pending.cancel()
            watcher.cancel()
            await asyncio.gather(pending, watcher, return_exceptions=True)

    @app.get("/v2/health")
    async def v2_health():
        return {"ok": True, "limits": {"max_in_flight": svc.max_in_flight,
                                       "session_window": svc.session_window},
                "stats": svc.stats,
                "emotion_degraded": bool(emotion_degraded and emotion_degraded())}

    return svc


def create_app(translate=None, translate_ex=None, **kw):
    """沙箱自用：独立 app（离线测试与工具用）。生产路径是 install()。"""
    app = FastAPI(title="albion-tts-bridge-v2-sandbox")
    install(app, translate, translate_ex, **kw)
    return app


app = create_app()


if __name__ == "__main__":
    import uvicorn
    uvicorn.run(app, host="127.0.0.1", port=int(os.environ.get("ALBION_V2_PORT", "19883")),
                log_level="warning", access_log=False)

