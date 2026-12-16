# -*- coding: utf-8 -*-
"""12 句场景台词盲听：现在的声音（生产 v4.1）对 v5 + 标签（2026-12-16，任务 #63）。

两组：
  O = 现在的声音。**走生产真实链路**，不是旧脚本那种「场景 + normal 档」的写死描述：
      ① 情绪：`bridge.to_japanese_ex(zh)` 真调一次翻译，只留情绪字段，译文丢掉换成我们的
         `ja_plain`（念的字两边必须一样），结果缓存在 `emotion_zh.json`，重跑不再调用；
      ② 情绪先验：每条回复开头那条 `<|ACT:{"emotion":"…"}|>`（生产里壳原样送进 9885，只当
         control 块、不进 speech_text）按句写进 `raw_text`——`voice_caption.caption_for` 用它
         顶掉 phonation/标量得出的**弱判断**，不给它哭的句子会被 breathy 折成「鼻にかけて…」；
      ③ 明示线索：哭的两句各自带中文括号动作（L01「（强忍着不哭）」= 快哭、L02「（抽泣）」= 真哭），
         也只在 `raw_text` 里；台词数据与页面上显示的中文一个字都不动；
      ④ 描述 / emoji / 切段 / 规划：`bridge_v2.PrepareService.prepare` + `scene_plan.plan_units_v3`，
         开关值全部从 `tts/irodori`、`tts/stream` 的启动 bat 和 `config/local.env` 读（不打印任何 key）；
      ⑤ 发给 :9889 的 units 与 `stream_server.render_unit` 逐字段相同（text/family/caption/cfg/
         tier/level/codebook_version/caption_mode），一个子段一个 `/v2/render` 请求。
  N = v5：`ja_tagged` 整句一次合成，`style_en` 作 Style caption，音色来源 `--ref-embed`
      （不给就用 #51 那 6 条参考音），其余参数全用上游默认（40 步、cfg-scale-tag 5、speaker 5、style 5）。

过关（两组同一规则，依次试 44、45、46，取第一条过的，不挑好听的）：
  * ASR 回读没有漏字或多字、没有念出标签；
  * 按 ≥0.3 s 静音把每条切成段，**每段**单独看 F0 中位 ≥ 260 Hz（短于 0.5 s、或有声比例 < 0.15
    的段——耳语/气声——跳过 F0）；
  * **每段**（≥1 s、不是耳语句）对原声平均声纹的相似度 ≥ 0.6（`v5_ab_measure` / `v5_tag_swap_measure`
    那把尺子）；
  * 三个种子都不过就用 44 并在 `decisions.json` 里标红。**所有试过的 wav 都留着。**

气口整形（两组同一套，见 `shape_keep_breath`）：按生产 `gap_shaper` 的首尾定长，但**被裁掉的那一侧
只要峰值高于 −45 dBFS 就不裁**（句首吸气、句尾叹气、抽鼻子都很轻，不能连它们一起切），并逐条记录
裁了多少秒、被裁侧峰值。响度：有声帧 RMS → −20 dBFS、峰值 ≤ −1 dBFS，不裁剪不变速；耳语句用本组
其余 11 条增益的中位数。

生产链路里**没走**的步骤（详见 `--plan-only` 末尾打印与报告）：
  * 没有起 :9881 桥和 :9885 流式网关（本单不许起服务）——桥的 prepare 与规划器都是纯 CPU，
    这里直接调同一份代码，HTTP 只是搬运；
  * 没有复现壳侧（9885）按 token 预算把一整个回复切成多个 unit：每句台词各自是一个 unit，
    段数由 `split_for_translation` + `PrepareService` 的 60 朗读字规则决定；
  * 没有复现翻译腿逐源句的**分句粒度**：译文是我们定稿的 `ja_plain`，把它按中文源句数在日文
    句界上切开（切点取最接近按字数等分的那一处，拼回去与 `ja_plain` 逐字节相同），让每个
    翻译子段和生产的段数、段间气口一致；
  * 语音整形：生产的 `gap_shaper` 在 9885 侧对每个子段做，这里对**两组**用同一套规则
    （同一句的两条必须是同一种处理），但不许切掉呼吸/抽泣（`shape_keep_breath`），再按壳侧
    0.10 s 叠段间间隔；
  * 响度：两组都做同一套「有声帧 RMS 归一到 -20 dBFS、峰值不超 -1 dBFS」，不裁剪、不变速；
    耳语句（`WHISPER_LINES`）用它所在那一组其余 11 条的增益中位数，免得把耳语拉成喊。

用法（两条渲染命令分两个 venv，因为 v5 要 CUDA 而 ASR 在 ear 的 venv 里）：
    # 0) 不用显卡：自检 + 规划表（第一次会自动补 12 次翻译的情绪缓存）
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_scene_ab.py --selftest
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_scene_ab.py --plan-only

    # 1) O 组：现在的声音（要 :9889 在生产上起着；不要与 v5 同时占显存）
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_scene_ab.py --render-o

    # 2) N 组：v5 + 标签（要显卡；--ref-embed 给训练好的音色嵌入，不给就用 6 条参考音）
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_scene_ab.py --render-n \
        --ref-embed tts/irodori-v5/outputs/albion_si/checkpoint_0001000.speaker.safetensors

    # 3) 出盲听页（不用显卡）
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_scene_ab.py --page

产物：
    tests/output/tts-v5-scene-20261216/
        emotion_zh.json      12 句的情绪（真翻译一次，缓存）
        plan_o.json          O 组最终发给 :9889 的 units（caption/cfg/family/切段/情绪）
        o/<id>_seed<种子>.wav   O 组每一次尝试（整形+拼接后；raw/ 里是逐子段原样）
        n/<id>_seed<种子>.wav   N 组每一次尝试
        decisions.json       每条选中的种子、试了几次、每次为什么淘汰
    tests/output/listen-scene-20261216/index.html + q??_A/B.wav   盲听页（A/B 已打乱）
    tests/output/tts-v5-scene-20261216/scene_key.json             答案（在页面目录外面）
"""
from __future__ import annotations

import argparse
import asyncio
import copy
import datetime
import io
import json
import os
import random
import re
import subprocess
import sys
import tempfile
import time
import urllib.request
import wave
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]                       # D:\AI\Wife
TESTS = ROOT / "tests"
TTS = ROOT / "tts"
EVAL_DIR = HERE.parent
PROD_IRODORI = TTS / "irodori"               # 生产 v4.1 的桥与规划器（只读引用）
STREAM = TTS / "stream"                      # 生产气口整形（gap_shaper）
V5 = TTS / "irodori-v5"
REF_DIR = TTS / "ref_audio" / "albion"
DATA = TESTS / "tts" / "data" / "v5_scene_lines.json"
OUT = TESTS / "output" / "tts-v5-scene-20261216"
PAGE = TESTS / "output" / "listen-scene-20261216"
EAR_PY = ROOT / "ear" / ".venv" / "Scripts" / "python.exe"
DEFAULT_SERVER = os.environ.get("ALBION_IRODORI_URL", "http://127.0.0.1:9889")
DEFAULT_CKPT = V5 / "checkpoints" / "v5-Small" / "model.safetensors"

SEEDS = (44, 45, 46)
# #51 的 6 条参考音（不给 --ref-embed 时用）
REF_WAVS = ("004.wav", "016.wav", "019.wav", "021.wav", "022.wav", "071.wav")
F0_MIN = 260.0                  # 段内 F0 中位低于这个数 = 男声漂移，不合格
F0_SKIP_VOICED = 0.15           # 有声比例低于这个（耳语/气声）⇒ 这段没有稳定音高，只查 ASR
# 旧脚本（v5_ab_measure.asr_readback）只报「漏字」，没有显式阈值；按它自己的生产臂实测噪声
# （v4.1 漏字均值 1.4、最多 5，多数是「指揮官」听成「敷館」这类同形词）定 2 字，多字同口径。
ASR_MAX_MISSING = 2
ASR_MAX_EXTRA = 2
SHUFFLE_SEED = 20261216         # A/B 顺序的固定随机种子
SHELL_SEG_GAP_S = 0.10          # 壳侧段间固定间隔（生产 9885 之外由桌面壳叠的那一段）
TARGET_RMS_DBFS = -20.0
PEAK_CEIL_DBFS = -1.0
WHISPER_LINES = ("L10",)        # 耳语：响度不按有声帧 RMS 拉平
FORBIDDEN_PAGE_WORDS = ("v4", "v5", "old", "new")

_TAG = re.compile(r"\[[^\[\]]*\]")
_SCOPED = re.compile(r"</?(?:soft|whisper|slow|fast|forceful|emphasis|stress)>")
_ANGLE = re.compile(r"</?[a-zA-Z][^<>]*>")


# ---------------------------------------------------------------- 生产环境（不打印 key）

def load_local_env(path: Path = ROOT / "config" / "local.env") -> int:
    """照 `launch/load_env.bat` 的规则读本机配置：`KEY=VALUE`、`#` 开头跳过、真实环境变量优先。"""
    n = 0
    if not path.is_file():
        return 0
    for raw in path.read_text(encoding="utf-8", errors="replace").splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        key, val = line.split("=", 1)
        key = key.strip()
        if key and os.environ.get(key) is None:
            os.environ[key] = val
            n += 1
    return n


_BAT_SET = re.compile(
    r'^\s*(?:if\s+not\s+defined\s+([A-Za-z_][A-Za-z0-9_]*)\s+)?set\s+"?'
    r'([A-Za-z_][A-Za-z0-9_]*)=([^"\r\n]*)"?\s*$', re.I)


def apply_bat_defaults(bats) -> list[str]:
    """把启动 bat 里的开关**默认值**补进环境（已有的真实环境变量不动）。

    读法就是 bat 自己的写法：`set "X=Y"` 与 `if not defined X set "X=Y"`。
    返回值只给**开关名**，绝不返回值（bat 里也有 key 类变量，一个都不打印）。
    """
    seen = []
    for bat in bats:
        if not Path(bat).is_file():
            continue
        for line in Path(bat).read_text(encoding="utf-8", errors="replace").splitlines():
            m = _BAT_SET.match(line)
            if not m:
                continue
            key, val = m.group(2), m.group(3).strip()
            if not key or os.environ.get(key) is not None:
                continue
            os.environ[key] = val
            seen.append(key)
    return seen


def production_env() -> dict:
    """生产那一套环境：local.env + 三个启动 bat 的默认开关。必须在 import 桥模块**之前**调用。"""
    if ENV_BOOT:
        return ENV_BOOT
    loaded = load_local_env()
    bats = [PROD_IRODORI / "start_bridge.bat", PROD_IRODORI / "start_backend.bat",
            STREAM / "start_stream.bat"]
    names = apply_bat_defaults(bats)
    # 生产里由 start_all.bat 定的两件事（引擎选择与静默），这里只补引擎，免得误读 gsv 配置
    os.environ.setdefault("ALBION_TTS_ENGINE", "irodori")
    os.environ.setdefault("PYTHONIOENCODING", "utf-8")
    ENV_BOOT.update({"local_env_keys": loaded, "bat_defaults": sorted(set(names))})
    return ENV_BOOT


PROD = {}
ENV_BOOT = {}


def prod():
    """延迟 import 生产模块（必须在 production_env() 之后）。"""
    if not PROD:
        for p in (str(PROD_IRODORI), str(STREAM), str(EVAL_DIR)):
            if p not in sys.path:
                sys.path.insert(0, p)
        import bridge                       # noqa: F401  翻译腿（to_japanese_ex）
        import bridge_v2                    # noqa: F401  prepare
        import scene_plan                   # noqa: F401  规划器
        import voice_caption                # noqa: F401  描述/emoji
        import render_queue                 # noqa: F401  单元校验（自检用）
        import gap_shaper                   # noqa: F401  气口整形
        import emotion_codebook             # noqa: F401
        import v5_ab                        # noqa: F401  strip_tags / HTTP / GpuSampler
        PROD.update(bridge=bridge, bridge_v2=bridge_v2, scene_plan=scene_plan,
                    voice_caption=voice_caption, render_queue=render_queue,
                    gap_shaper=gap_shaper, codebook=emotion_codebook, v5_ab=v5_ab)
    return PROD


def env_snapshot() -> dict:
    """给报告用的开关快照（只有开关名和值，不含任何 key/token）。"""
    keys = ("ALBION_PLAN_VERSION", "ALBION_VOICE_CAPTION", "ALBION_VOICE_EMOJI",
            "ALBION_WEAK_DELIVERY", "ALBION_CUE_SCOPE", "ALBION_CROSS_SENTENCE",
            "ALBION_REFUSAL_GUARD", "ALBION_EMOTION_MODE", "ALBION_EMOTION_POLICY",
            "ALBION_GAP_LEAD", "ALBION_GAP_SENTENCE", "ALBION_GAP_ELLIPSIS",
            "ALBION_GAP_INTIMATE", "ALBION_GAP_SHAPE", "ALBION_PREFETCH_DEPTH",
            "ALBION_TTS_ENGINE", "TTS_TRANSLATE_ROUTE_PROVIDER", "TTS_TRANSLATE_MODEL")
    return {k: os.environ.get(k) for k in keys if os.environ.get(k) is not None}


# ---------------------------------------------------------------- 文本工具

def strip_tags(text: str) -> str:
    """去标签（[..] 与七个 scoped 标签）；口径与旧脚本 `v5_ab.strip_tags` 完全相同。"""
    return prod()["v5_ab"].strip_tags(text)


def strip_emoji(text: str) -> str:
    return prod()["voice_caption"].strip_emoji(text)[0]


def spoken_len(text: str) -> int:
    """朗读字数（空白与标点不算）—— 与 `bridge_v2._ja_spoken_len` 同口径。"""
    return prod()["bridge_v2"]._ja_spoken_len(text)


def _boundaries(text: str, chars: str) -> list[int]:
    """`chars` 里任一字符之后的位置：连同**同一串**标点（`！？`、`……`）与收尾引号一起算进左段。"""
    out = []
    for i, ch in enumerate(text):
        if ch in chars:
            j = i + 1
            while j < len(text) and (text[j] in "？！!?…" or text[j].isspace()
                                     or text[j] in "」』）)】"):
                j += 1
            out.append(j)
    return sorted(set(p for p in out if 0 < p < len(text)))


def ja_pieces(zh: str, ja: str) -> list[str]:
    """按生产的分句粒度切 `ja`：段数 = `split_for_translation(zh)` 的段数。

    生产里每个翻译子段各自整段送去渲染，段间有 0.7 s 句子气口 + 0.1 s 壳间隔；这里要的是
    **同样的段数与同样的字**：切点落在日文句界（不够就用逗号），取最接近按中文源句字数
    等分的那一处。拼回去与 `ja` 逐字节相同（`--selftest` 检查）。
    """
    B = prod()["bridge_v2"]
    n = len(B.split_for_translation(zh))
    if n <= 1:
        return [ja]
    bounds = _boundaries(ja, "。！？!?")
    if len(bounds) < n - 1:
        bounds = sorted(set(bounds) | set(_boundaries(ja, "、，")))
    if len(bounds) < n - 1:
        return [ja]                      # 没有可用的切点：整句一段（段数少于生产，如实记着）
    total = spoken_len(ja)
    zh_lens = [max(1, spoken_len(z)) for z in B.split_for_translation(zh)]
    ztot = float(sum(zh_lens))
    pieces, prev, cum = [], 0, 0
    for i in range(n - 1):
        cum += zh_lens[i]
        target = total * cum / ztot
        cands = [b for b in bounds if b > prev]
        if len(cands) < n - 1 - i:
            break
        best = min(cands[:len(cands) - (n - 2 - i)],
                   key=lambda b: abs(spoken_len(ja[:b]) - target))
        pieces.append(ja[prev:best])
        prev = best
    pieces.append(ja[prev:])
    pieces = [p for p in pieces if p.strip()]
    return pieces or [ja]


# ---------------------------------------------------------------- 12 句与情绪缓存

def load_lines(path: Path = DATA) -> list[dict]:
    data = json.loads(path.read_text(encoding="utf-8"))
    if isinstance(data, dict):
        data = data.get("lines") or data.get("sentences") or []
    return data


def emotion_path() -> Path:
    return OUT / "emotion_zh.json"


def load_emotions() -> dict:
    p = emotion_path()
    if not p.is_file():
        return {}
    got = json.loads(p.read_text(encoding="utf-8"))
    return got.get("lines", {}) if isinstance(got, dict) else {}


def build_emotions(lines, refresh: bool = False) -> dict:
    """真调 `bridge.to_japanese_ex(zh)`，只留情绪字段（译文丢掉，两边念的字必须一样）。"""
    B = prod()["bridge"]
    cached = {} if refresh else load_emotions()
    todo = [l for l in lines if l["id"] not in cached]
    OUT.mkdir(parents=True, exist_ok=True)
    for line in todo:
        t0 = time.time()
        ja, emo = B.to_japanese_ex(line["zh"])
        if not emo:
            print("[plan] %s 翻译腿没给情绪字段（译文长度 %d），这一句按「没有情绪」规划"
                  % (line["id"], len(ja or "")), flush=True)
        cached[line["id"]] = {"emotion": emo, "elapsed_s": round(time.time() - t0, 2),
                              "fields": sorted((emo or {}).keys())}
        print("[plan] %s 情绪 %s（%.1fs）" % (
            line["id"], ",".join(sorted((emo or {}).keys())) or "无", time.time() - t0), flush=True)
        emotion_path().write_text(json.dumps(
            {"note": "to_japanese_ex(zh) 只留情绪；译文丢弃", "lines": cached},
            ensure_ascii=False, indent=1), encoding="utf-8")
    return cached


# ---------------------------------------------------------------- O 组：生产链路

# ---------------------------------------------------------------- O 组的 ACT 与明示线索
# 生产里她每条回复开头都带 `<|ACT:{"emotion":"…"}|>`（壳 2026-10-27 起原样送进 9885；服务端只当
# `control` 块：不进 speech_text、不进字幕）。桥只在**单元的原文**里看得到它 ——
# `stream_server.render_unit` 发的是 `raw_text = full[unit.start:unit.end]`，第一段的
# `unit.start` 就是 0，所以 ACT 落在第一段的 `raw_text` 里（后续段才轮到 `source_prefix`）。
# 规划器与 `voice_caption.caption_for` 用它顶掉 phonation/标量得出的**弱判断**
# （`ALBION_VOICE_ACT` 默认开，voice_caption.py:69-84 / 579-690）。不给它，哭的句子就会被
# 「breathy」折成「鼻にかけて、柔らかく、甘える」，那不是现在的声音。
ACT_EMOTION = {
    "L01": "sad", "L02": "sad", "L03": "happy", "L04": "happy",
    "L05": "awkward", "L06": "awkward", "L07": "angry", "L08": "surprised",
    "L09": "neutral", "L10": "neutral", "L11": "happy", "L12": "neutral",
}

# v4.1（生产）的哭只认中文括号里的**明示动作**（`voice_caption.sob_of` / `paren_cry`）：
# 没有任何线索时，「哭」的句子只会被翻译腿的 breathy 折成撒娇式描述。这两条只加进 O 组的
# `raw_text`（生产里这段中文原文本来就带着她的动作注记），**不进 speech_text**、不改台词数据、
# 不改页面上显示的中文：
#   L02（抽泣）        → paren_cry 判 "sob"：真哭描述 + 😭
#   L01（强忍着不哭）  → paren_cry 判 "cry"：快哭/哽咽（憋着没哭出来不算真哭）
RAW_CUE = {"L01": "（强忍着不哭）", "L02": "（抽泣）"}


def act_block(line_id: str) -> str:
    return '<|ACT:{"emotion":"%s"}|>' % ACT_EMOTION[line_id]


def raw_text_of(line: dict) -> str:
    """生产里这一段的中文原文：ACT（control 块）+ 动作注记 + 台词。`speech_text` 里两者都没有。"""
    lid = line["id"]
    return act_block(lid) + RAW_CUE.get(lid, "") + line["zh"]


def prepare_line(line: dict, emotion) -> tuple[list[dict], dict]:
    """`bridge_v2.PrepareService.prepare` 真实跑一遍，得到与生产同形的 ja_segments。"""
    P = prod()
    B, bridge = P["bridge_v2"], P["bridge"]
    # 跨轮兜底（`_intimate_recent`）是**进程级全局**：12 句互不相干的台词挤在一个进程里，
    # 上一题的亲密判定会泄漏到下一题（生产里这是已知 shortcut，只影响同一个进程的连续回复）。
    # 每题都是独立的一次回复 ⇒ 每题从「本进程还没走过亲密锚」开始，判定只依赖本题证据。
    B._last_intimate_at = None
    zh, ja = line["zh"], line["ja_plain"]
    raw = raw_text_of(line)              # ACT + 动作注记 + 台词（只有它会进 raw_text）
    segs = B.split_for_translation(zh)
    pieces = ja_pieces(zh, ja)
    if len(pieces) != len(segs):
        # 段数对不上时退回「整段一个翻译子段」，字不变，只是段数比生产少
        segs, pieces = [zh], [ja]
    mapping = {segs[i]: (pieces[i], copy.deepcopy(emotion)) for i in range(len(segs))}

    def translate_ex(text):
        got = mapping.get(text)
        if got is None:                  # 生产里这是翻译腿返回空 → failed；这里当成脚本错误
            raise RuntimeError("翻译子段不在映射里：%r" % (text,))
        return got

    svc = B.PrepareService(translate=None, translate_ex=translate_ex,
                           cues=bridge.zh_source_cues, retry_empty=False,
                           cue_scope=False, cross_sentence=False)
    req = B.PrepareRequest(session_id="scene-%s" % line["id"], generation=1,
                           unit_id=line["id"], voice="albion",
                           source_range=(0, len(raw)),
                           speech_text=zh,          # 只有台词：ACT 与（…）都不在里面
                           context_before="", raw_text=raw,
                           plan_version=int(os.environ.get("ALBION_PLAN_VERSION") or 4),
                           source_prefix="", unit_reason="finish")
    res = asyncio.run(svc.prepare(req))
    if res.status != "ready":
        raise RuntimeError("%s prepare %s %s" % (line["id"], res.status,
                                                 res.reason or res.error))
    segs_out = [dict(s) for s in res.ja_segments]
    return segs_out, {"translated": res.translated, "raw_text": raw,
                      "zh_segments": len(segs), "ja_segments": len(segs_out)}


def plan_line(line: dict, segments: list[dict]) -> list[dict]:
    """`/v2/plan` 的同一份代码：开关按 `plan_version` 与生产环境解析，逐子段带 prev/上下文。"""
    SP = prod()["scene_plan"]
    pv = int(os.environ.get("ALBION_PLAN_VERSION") or 4)
    body = {}                            # 生产里这些开关从请求体读；这里请求体为空 ⇒ 全按环境
    extra = {
        "plan_version": pv,
        "allow_neutral_whisper": pv >= SP.PLAN_VERSION_V4,
        "weak_delivery": pv >= SP.PLAN_VERSION_V4 and SP._weak_delivery_on(body),
        "cue_scope": pv >= SP.PLAN_VERSION_V4 and SP._cue_scope_on(
            body, default=(pv >= SP.PLAN_VERSION_V6)),
        "refusal_guard": pv >= SP.PLAN_VERSION_V5 and SP._refusal_guard_on(body),
        "hint_phonation": pv >= SP.PLAN_VERSION_V6 and SP._hint_phonation_on(body),
        "cross_sentence": pv >= SP.PLAN_VERSION_V6 and SP._cross_sentence_on(body),
        "ja_stage_cue": pv >= SP.PLAN_VERSION_V6 and SP._ja_stage_cue_on(body),
        "level_rebase": pv >= SP.PLAN_VERSION_V6 and SP._level_rebase_on(body),
        "voice_caption": SP._voice_caption_on(body),
    }
    units, prev, ctx = [], None, ""
    for i, seg in enumerate(segments):
        unit = {"unit_id": "%s:%d" % (line["id"], i), "text": seg["text"],
                "emotion": seg.get("emotion"), "advance": True}
        if seg.get("voice_caption"):
            unit["voice_caption"] = seg["voice_caption"]
        recs, state = SP.plan_units_v3([unit], ctx, prev=prev, **extra)
        rec = dict(recs[0])
        if pv >= SP.PLAN_VERSION_V4:
            # `/v2/plan` 端点在这一层追加码本号（不在 plan_units_v3 里）；v4 必须显式带
            rec["codebook_version"] = prod()["codebook"].CODEBOOK_VERSION_V2
        prev = state
        ctx = (ctx + " " + seg["text"])[-400:]
        # 与 `stream_server.render_unit` 发出去的 u_body 逐字段相同（外加听测的 seed）
        ub = {"unit_id": unit["unit_id"], "sub_index": i, "text": seg["text"],
              "family": rec.get("family", "neutral"), "caption": rec.get("caption", ""),
              "cfg": rec.get("cfg", 3.0), "scene_id": rec.get("scene_id", 1)}
        for k in ("tier", "level", "codebook_version", "caption_mode"):
            if rec.get(k) is not None:
                ub[k] = rec[k]
        ub["_plan"] = {"plan_version": rec.get("plan_version", 2),
                       "reason": rec.get("reason", ""), "style": rec.get("style"),
                       "diagnostics": rec.get("diagnostics")}
        ub["_seg"] = {"text_in": seg["text"], "voice_caption": seg.get("voice_caption"),
                      "emotion": seg.get("emotion"), "intimate": seg.get("intimate")}
        units.append(ub)
    return units


def build_o_units(lines, emotions) -> list[dict]:
    out = []
    for line in lines:
        emo = ((emotions.get(line["id"]) or {}).get("emotion"))
        segments, meta = prepare_line(line, emo)
        units = plan_line(line, segments)
        out.append({"id": line["id"], "line": line, "segments": segments,
                    "units": units, "prepare": meta})
    return out


def o_rows(plans) -> list[dict]:
    """报告用的 12 句 O 组表格（caption/cfg/family/段数/情绪字段）。"""
    rows = []
    for p in plans:
        caps, fams, cfgs = [], [], []
        for u in p["units"]:
            if u["caption"] not in caps:
                caps.append(u["caption"])
            if u["family"] not in fams:
                fams.append(u["family"])
            if u["cfg"] not in cfgs:
                cfgs.append(u["cfg"])
        emo = (p["segments"][0].get("emotion") or {}) if p["segments"] else {}
        rows.append({
            "id": p["id"], "family": "/".join(fams), "cfg": "/".join(str(c) for c in cfgs),
            "caption": " ｜ ".join(caps), "segments": len(p["units"]),
            "caption_mode": "/".join(sorted({str(u.get("caption_mode")) for u in p["units"]})),
            "tier": "/".join(sorted({str(u.get("tier")) for u in p["units"]})),
            "scene_id": "/".join(sorted({str(u.get("scene_id")) for u in p["units"]})),
            "emotion": emo, "emoji": "".join(
                ch for u in p["units"] for ch in u["text"] if ch not in strip_emoji(u["text"])),
            "texts": [u["text"] for u in p["units"]],
        })
    return rows


# ---------------------------------------------------------------- 音频工具

def read_wav(path) -> tuple[np.ndarray, int]:
    import soundfile as sf
    src = path if hasattr(path, "read") else str(path)
    y, sr = sf.read(src, dtype="float32", always_2d=False)
    if getattr(y, "ndim", 1) > 1:
        y = y.mean(axis=1)
    return np.asarray(y, dtype="float32"), int(sr)


def write_wav(path, y: np.ndarray, sr: int) -> None:
    import soundfile as sf
    Path(path).parent.mkdir(parents=True, exist_ok=True)
    sf.write(str(path), np.asarray(y, dtype="float32"), int(sr), subtype="PCM_16")


def _wav16_bytes(y: np.ndarray, sr: int) -> bytes:
    import soundfile as sf
    buf = io.BytesIO()
    sf.write(buf, np.asarray(y, dtype="float32"), int(sr), format="WAV", subtype="PCM_16")
    return buf.getvalue()


BREATH_FLOOR_DBFS = -45.0       # 要裁掉的那一侧里只要还有比这更响的东西（吸气/抽泣/叹气），就不裁


def _db(x: float) -> float:
    return 20.0 * np.log10(max(float(x), 1e-12))


def shape_keep_breath(wav_bytes: bytes, kind: str) -> tuple[bytes, dict]:
    """生产 `gap_shaper.shape` 的规则，但**不切掉呼吸/抽泣**。

    生产会做两件事：首静音定长成 `LEAD_S`、尾静音定长成 `TAIL_S[kind]`（并做收尾淡出）。
    台词里有句首吸气、句尾叹气、抽鼻子，声音很轻（−40 dBFS 上下），按生产的裁剪会连它们一起
    切掉。规则（两组同一套）：**被裁掉的那一侧如果峰值高于 −45 dBFS，那一侧就原样保留**
    （不补静音、也不做淡出）；两侧都干净时逐字节等于生产 `gap_shaper.shape` 的输出。
    """
    GS = prod()["gap_shaper"]
    tail_s = GS.TAIL_S.get(kind, 0.0)
    if not GS.ENABLED or tail_s <= 0 or wav_bytes[:4] != b"RIFF":
        return wav_bytes, {"kind": kind, "shaped": False}
    try:
        with wave.open(io.BytesIO(wav_bytes), "rb") as w:
            params = w.getparams()
            raw = w.readframes(w.getnframes())
        if params.sampwidth != 2 or not raw:
            return wav_bytes, {"kind": kind, "shaped": False}
        ch, sr = params.nchannels, params.framerate
        pcm = np.frombuffer(raw, dtype="<i2").reshape(-1, ch)
        mono = np.abs(pcm.astype("float32")).max(axis=1) / 32768.0
        peak = float(mono.max())
        if peak <= 0:
            return wav_bytes, {"kind": kind, "shaped": False}
        thr = max(peak * 10 ** (-GS.VOICED_DB / 20.0), 10 ** (GS.FLOOR_DB / 20.0))
        win = max(1, int(0.01 * sr))
        frames = len(mono) // win
        if frames == 0:
            return wav_bytes, {"kind": kind, "shaped": False}
        loud = mono[:frames * win].reshape(frames, win).max(axis=1) > thr
        idx = np.flatnonzero(loud)
        if len(idx) == 0:
            return wav_bytes, {"kind": kind, "shaped": False}
        onset = int(idx[0]) * win
        tail_thr = max(peak * 10 ** (-GS.TAIL_DB / 20.0), 10 ** (GS.TAIL_FLOOR_DB / 20.0))
        tail_loud = mono[:frames * win].reshape(frames, win).max(axis=1) > tail_thr
        tail_idx = np.flatnonzero(tail_loud)
        last_voiced = int(tail_idx[-1]) if len(tail_idx) else int(idx[-1])
        end = min(len(pcm), (last_voiced + 1) * win + int(GS.TAIL_KEEP_S * sr))
        head_cut = max(0, onset - int(GS.LEAD_S * sr))
        head_peak = float(np.abs(pcm[:head_cut]).max()) / 32768.0 if head_cut > 0 else 0.0
        tail_peak = float(np.abs(pcm[end:]).max()) / 32768.0 if end < len(pcm) else 0.0
        keep_head = _db(head_peak) > BREATH_FLOOR_DBFS
        keep_tail = _db(tail_peak) > BREATH_FLOOR_DBFS
        if keep_head and keep_tail and end >= len(pcm):
            return wav_bytes, {"kind": kind, "shaped": False,
                               "head_kept": True, "tail_kept": True,
                               "head_cut_s": 0.0, "head_peak_db": round(float(_db(head_peak)), 1),
                               "tail_cut_s": 0.0, "tail_peak_db": round(float(_db(tail_peak)), 1)}
        head = pcm[:head_cut] if keep_head else np.zeros(
            (max(0, int(GS.LEAD_S * sr) - onset), ch), dtype="<i2")
        body = np.concatenate([head, pcm[head_cut:end]])
        tail = np.zeros((0, ch), dtype="<i2") if keep_tail else np.zeros(
            (int(tail_s * sr), ch), dtype="<i2")
        if not keep_tail:
            GS._fade_out(body, peak, sr)        # 生产只在要接静音时才淡出
        out = io.BytesIO()
        with wave.open(out, "wb") as w:
            w.setparams(params)
            w.writeframes(np.concatenate([body, tail]).tobytes())
        return out.getvalue(), {
            "kind": kind, "shaped": True, "head_kept": bool(keep_head),
            "tail_kept": bool(keep_tail),
            "head_cut_s": round(head_cut / float(sr), 3),
            "head_peak_db": round(float(_db(head_peak)), 1),
            "tail_cut_s": round(max(0, len(pcm) - end) / float(sr), 3),
            "tail_peak_db": round(float(_db(tail_peak)), 1)}
    except Exception:       # noqa: BLE001 - 整形失败不许影响出声
        return wav_bytes, {"kind": kind, "shaped": False}


def join_shaped(paths, tail_text: str) -> tuple[np.ndarray, int, list[dict]]:
    """逐子段按生产规则整形（但不切掉呼吸），再按壳侧间隔拼起来。

    气口类别与 9885 同一套判据：非末段 = `sentence`，末段 = `tail_kind(单元原文)`；
    `tail_text` 传**中文源句**（生产就是这么判的），两组同一句因此得到同一种收尾。
    """
    GS = prod()["gap_shaper"]
    chunks, sr, info = [], None, []
    for i, p in enumerate(paths):
        y, s = read_wav(p)
        sr = s if sr is None else sr
        if s != sr:
            raise RuntimeError("子段采样率不一致：%s=%d vs %d" % (p, s, sr))
        kind = "sentence" if i < len(paths) - 1 else GS.tail_kind(tail_text, "finish")
        raw = _wav16_bytes(y, sr)
        shaped, sinfo = shape_keep_breath(raw, kind)
        yy, _ = read_wav(io.BytesIO(shaped))
        sinfo.update({"file": Path(p).name, "seconds": round(len(yy) / sr, 3)})
        info.append(sinfo)
        chunks.append(yy)
    if not chunks:
        raise RuntimeError("没有子段")
    gap = np.zeros(int(round(SHELL_SEG_GAP_S * sr)), dtype=np.float32)
    out = chunks[0]
    for c in chunks[1:]:
        out = np.concatenate([out, gap, c])
    return out, int(sr), info


def voiced_rms_db(y: np.ndarray, sr: int) -> float:
    """有声帧 RMS（dBFS）：20 ms 帧，高于峰值 -35 dB 的帧算有声。"""
    win = max(1, int(0.02 * sr))
    n = len(y) // win
    if n <= 0:
        return -120.0
    frames = np.asarray(y[:n * win]).reshape(n, win)
    rms = np.sqrt((frames ** 2).mean(axis=1))
    peak = float(rms.max())
    if peak <= 0:
        return -120.0
    sel = rms[rms > peak * 10 ** (-35 / 20.0)]
    val = float(np.sqrt((sel ** 2).mean())) if sel.size else float(np.sqrt((rms ** 2).mean()))
    return 20.0 * np.log10(val + 1e-12)


def apply_gain(y: np.ndarray, gain_db: float) -> np.ndarray:
    return y * (10.0 ** (gain_db / 20.0))


def peak_db(y: np.ndarray) -> float:
    p = float(np.abs(y).max()) if y.size else 0.0
    return 20.0 * np.log10(p + 1e-12)


# ---------------------------------------------------------------- 判过关（ASR + 分段 F0 + 音色）

CHUNK_MIN_GAP_S = 0.3           # 这么长的静音就算一段的边界（≥0.3 s 的停顿）
CHUNK_MIN_S = 0.5               # 短于这个的段不判 F0（切出来的气口碎片）
SIM_MIN = 0.6                   # 任一段对「原声平均声纹」的余弦低于这个 ⇒ 不过关
SIM_MIN_CHUNK_S = 1.0           # 短于 1 秒的段不判相似度（CAM++ 在这个长度上不可信）
SIM_SKIP_LINES = ("L10",)       # 耳语不判相似度（没有稳定音高/发声，那把尺子在这里没意义）

# 「原声平均声纹」用除参考音外的全部阿尔比恩原声（与 v5_ab_measure / v5_tag_swap_measure 同一把尺子）
_CAM = {}


def cam_center():
    """CAM++ 模型 + 原声平均声纹（懒加载，只有在要判相似度时才付这个代价）。"""
    if not _CAM:
        sys.path.insert(0, str(EVAL_DIR))
        import v5_ab_measure as M
        cam, cam_bin = M.load_campplus()
        refs = set(REF_WAVS)
        embs = [M.cam_embed(cam, q) for q in sorted(M.REF_DIR.glob("*.wav"))
                if q.name not in refs]
        center = np.mean(embs, axis=0)
        _CAM.update(cam=cam, center=center / (np.linalg.norm(center) + 1e-9),
                    bin=cam_bin, n=len(embs))
        print("[judge] CAM++ 就绪：原声 %d 条的平均声纹" % len(embs), flush=True)
    return _CAM["cam"], _CAM["center"]


def split_by_silence(y: np.ndarray, sr: int, min_gap: float = CHUNK_MIN_GAP_S):
    """按 ≥`min_gap` 秒的静音切段，返回 [(t0, t1), …]（只保留有声音的段）。"""
    win = max(1, int(0.01 * sr))
    n = len(y) // win
    if n <= 0:
        return []
    frames = np.abs(y[:n * win]).reshape(n, win).max(axis=1)
    peak = float(frames.max())
    if peak <= 0:
        return []
    thr = max(peak * 10 ** (-40 / 20.0), 10 ** (-55 / 20.0))
    loud = frames > thr
    idx = np.flatnonzero(loud)
    if not len(idx):
        return []
    spans, start, gap_run = [], int(idx[0]), 0
    for i in range(int(idx[0]), n):
        if loud[i]:
            gap_run = 0
            continue
        gap_run += 1
        if gap_run * 0.01 >= min_gap:               # 静音够长：在这里断
            spans.append((start * win / float(sr), (i - gap_run + 1) * win / float(sr)))
            nxt = np.flatnonzero(loud[i:])
            if not len(nxt):
                return [sp for sp in spans if sp[1] > sp[0]]
            start, gap_run = i + int(nxt[0]), 0
    spans.append((start * win / float(sr), (int(idx[-1]) + 1) * win / float(sr)))
    return [(a, b) for a, b in spans if b - a > 0.05]


def measure_wav(path, plain_ja: str, asr_model=None, want_sim: bool = True) -> dict:
    """一条样音的全部数字：ASR 回读 + 按静音分段后的每段 F0/相似度。

    F0 与相似度都在 16 kHz 单声道上算（与 `v5_ab_measure.py` 同一口径）。
    """
    sys.path.insert(0, str(EVAL_DIR))
    import librosa
    import v5_ab_measure as M
    out = {"wav": str(path)}
    if asr_model is not None:
        try:
            got = M.asr_readback(asr_model, path, plain_ja)
            got["extra"] = int(got["asr_chars"] - got["matched"])
        except Exception as e:                              # 单条失败不打断整批
            got = {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}
        out["asr"] = got
    y, sr = librosa.load(str(path), sr=M._SR, mono=True)
    y = np.asarray(y, dtype="float32")
    spans = split_by_silence(y, sr)
    cam = center = None
    if want_sim and spans:
        cam, center = cam_center()
    chunks = []
    for t0, t1 in spans:
        seg = y[int(round(t0 * sr)):int(round(t1 * sr))]
        if seg.size < int(0.05 * sr):
            continue
        f0, vflag, rms_db, hop_s, dur = M.frame_features(
            _temp_wav(seg, sr))
        thr = float(np.max(rms_db) - 30.0)
        voiced = vflag & (rms_db > thr)
        speech = rms_db > thr
        med = float(np.nanmedian(f0[voiced])) if voiced.any() else None
        item = {"t0": round(t0, 2), "t1": round(t1, 2),
                "dur": round(len(seg) / float(sr), 2),
                "f0_median": None if med is None else round(med, 1),
                "voiced_ratio": round(float(voiced.sum()) / max(1, int(speech.sum())), 3)}
        if cam is not None and item["dur"] >= SIM_MIN_CHUNK_S:
            import v5_tag_swap_measure as TS
            emb = TS._cam_embed_wave(cam, seg)
            item["sim"] = None if emb is None else round(M.cosine(emb, center), 3)
        chunks.append(item)
    out["chunks"] = chunks
    return out


def _temp_wav(y: np.ndarray, sr: int) -> str:
    """把一段波形落到临时文件（`frame_features` 吃路径）。"""
    import tempfile
    fd, name = tempfile.mkstemp(prefix="scene_chunk_", suffix=".wav")
    os.close(fd)
    write_wav(name, y, sr)
    _TEMP_FILES.append(name)
    return name


_TEMP_FILES: list[str] = []


def cleanup_temp_files() -> None:
    while _TEMP_FILES:
        try:
            os.remove(_TEMP_FILES.pop())
        except OSError:
            pass


def _judge_batch_main(in_path: str, out_path: str) -> int:
    """子进程口：用 ear 的 venv（faster-whisper + funasr 都在）跑一批测量，结果写 json。"""
    sys.path.insert(0, str(EVAL_DIR))
    from faster_whisper import WhisperModel
    payload = json.loads(Path(in_path).read_text(encoding="utf-8"))
    model = WhisperModel(payload.get("model") or "small", device="cpu", compute_type="int8",
                         cpu_threads=8)
    out = {}
    for it in payload["items"]:
        try:
            out[it["wav"]] = measure_wav(it["wav"], it["text"], asr_model=model,
                                         want_sim=bool(it.get("want_sim", True)))
        except Exception as e:
            out[it["wav"]] = {"wav": it["wav"], "chunks": [],
                              "asr": {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}}
    cleanup_temp_files()
    Path(out_path).write_text(json.dumps(out, ensure_ascii=False), encoding="utf-8")
    return 0


def _asr_line(got: dict) -> str:
    """一行回读摘要（出错就报错，别把 None 当成 0）。"""
    if got.get("error"):
        return "失败 %s" % got["error"][:120]
    return "漏 %s 多 %s（recall %s，英文 %s）" % (
        got.get("missing"), got.get("extra"), got.get("recall"),
        ",".join(got.get("english") or []) or "无")


class Judge:
    """一次把一条样音量全（ASR + 分段 F0 + 相似度）。

    这些都要 faster-whisper / funasr，只有 ear 的 venv 里齐；在 v5 的 venv 里跑渲染时转一手
    子进程，模型（whisper + CAM++）在子进程里只加载一次，一批量完。
    """

    def __init__(self, ear_python: Path = EAR_PY, whisper: str = "small"):
        self.ear_python = Path(ear_python)
        self.whisper = whisper
        self.local = None
        try:
            from faster_whisper import WhisperModel
            import funasr                                     # noqa: F401
            self.local = WhisperModel(whisper, device="cpu", compute_type="int8", cpu_threads=8)
            print("[judge] faster-whisper + funasr 在本进程里", flush=True)
        except Exception:
            if not self.ear_python.is_file():
                raise SystemExit("[judge] 这个 python 没有 faster-whisper/funasr，也找不到 %s"
                                 % self.ear_python)
            print("[judge] 本进程缺 ASR/CAM++，测量走 %s" % self.ear_python, flush=True)

    def measure(self, items: list[dict]) -> dict:
        """items = [{"wav","text","want_sim"}] → {wav: {"asr":…, "chunks":[…]}}"""
        if not items:
            return {}
        out = {}
        if self.local is not None:
            for it in items:
                got = measure_wav(it["wav"], it["text"], asr_model=self.local,
                                  want_sim=bool(it.get("want_sim", True)))
                out[it["wav"]] = got
                print("[judge] 量 %-24s %s" % (Path(it["wav"]).name,
                                               _asr_line(got.get("asr") or {})), flush=True)
        else:
            with tempfile.TemporaryDirectory(prefix="scene_judge_") as td:
                fin, fout = Path(td) / "in.json", Path(td) / "out.json"
                fin.write_text(json.dumps({"model": self.whisper, "items": items},
                                          ensure_ascii=False), encoding="utf-8")
                r = subprocess.run([str(self.ear_python), str(HERE), "--judge-batch",
                                    str(fin), str(fout)], capture_output=True,
                                   encoding="utf-8", errors="replace")
                if r.returncode != 0 or not fout.is_file():
                    raise RuntimeError("测量子进程失败：%s %s"
                                       % (r.returncode, (r.stderr or "")[-400:]))
                out = json.loads(fout.read_text(encoding="utf-8"))
            for k, v in out.items():
                print("[judge] 量 %-24s %s" % (Path(k).name, _asr_line(v.get("asr") or {})),
                      flush=True)
        return out


def judge_verdict(meas: dict, line_id: str = "") -> dict:
    """一条样音过关吗？返回 {'passed', 'why', 'asr', 'chunks'}

    过关 = ① ASR 回读没有漏字/多字、没有念出标签；② **每一段**（按 ≥0.3 s 静音切开）F0 中位
    不低于 260 Hz（短于 0.5 s、或有声比例 < 0.15 的段——耳语/气声——跳过 F0）；
    ③ **每一段**（≥1 s、不是耳语句）对原声平均声纹的相似度不低于 0.6。
    """
    asr = meas.get("asr") or {}
    chunks = meas.get("chunks") or []
    why = []
    if asr.get("error"):
        why.append("回读失败：%s" % asr["error"])
    else:
        if int(asr.get("missing") or 0) > ASR_MAX_MISSING:
            why.append("漏字 %s > %d" % (asr.get("missing"), ASR_MAX_MISSING))
        if int(asr.get("extra") or 0) > ASR_MAX_EXTRA:
            why.append("多字 %s > %d" % (asr.get("extra"), ASR_MAX_EXTRA))
        words = [w for w in (asr.get("english") or []) if w not in ("ok", "mm", "hmm")]
        if words:
            why.append("念出英文/标签：%s" % ",".join(words))
        if "<" in (asr.get("asr") or "") or ">" in (asr.get("asr") or ""):
            why.append("回读里出现了尖括号")
    if not chunks:
        why.append("切不出一段有声的（整条都是静音/噪声）")
    for c in chunks:
        tag = "%s-%ss" % (c["t0"], c["t1"])
        if c["dur"] < CHUNK_MIN_S:
            c["f0_skipped"] = "too_short"
        elif c["f0_median"] is None or c["voiced_ratio"] < F0_SKIP_VOICED:
            c["f0_skipped"] = "no_pitch"       # 耳语等：只看 ASR/相似度
        elif c["f0_median"] < F0_MIN:
            why.append("%s F0 中位 %.1f < %.0f Hz" % (tag, c["f0_median"], F0_MIN))
        if "sim" in c:
            if c["sim"] is None:
                c["sim_skipped"] = "no_embed"
            elif line_id in SIM_SKIP_LINES:
                c["sim_skipped"] = "whisper_line"
            elif c["sim"] < SIM_MIN:
                why.append("%s 音色相似度 %.3f < %.2f" % (tag, c["sim"], SIM_MIN))
        else:
            c["sim_skipped"] = "too_short"
    return {"passed": not why, "why": why, "asr": asr, "chunks": chunks}


# ---------------------------------------------------------------- 渲染

def _http_post(url, body, timeout=30):
    return prod()["v5_ab"]._http_post(url, body, timeout=timeout)


def _render_sse(url, body, timeout=180):
    """读 `/v2/render` 的 SSE：返回 (音频字节, 事件计数, 失败原因, 是否收到 done)。

    比旧脚本的 `_post_sse` 多记两件事：`unit.failed` 的原因（否则只看到「没有 audio_chunk」）
    和是否读到 `done`（生产 9885 也要求看到 done 才算完整）。
    """
    import base64
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    audio, events, failed, done = b"", {}, None, False
    with urllib.request.urlopen(req, timeout=timeout) as r:
        name = None
        for raw in r:
            line = raw.decode("utf-8", "ignore").rstrip("\r\n")
            if line.startswith("event:"):
                name = line[6:].strip()
                events[name] = events.get(name, 0) + 1
            elif line.startswith("data:") and name:
                try:
                    payload = json.loads(line[5:].strip())
                except Exception:
                    payload = {}
                if name == "audio_chunk":
                    audio += base64.b64decode(payload.get("audio_base64") or "")
                elif name == "unit.failed":
                    failed = payload.get("error") or "unit.failed"
                elif name == "done":
                    done = True
                    if payload.get("failed"):
                        failed = failed or "render 内部失败 %s 段" % payload["failed"]
    return audio, events, failed, done


def render_o_attempt(line: dict, units: list[dict], seed: int, raw_dir: Path,
                     server: str) -> tuple[list[Path], dict]:
    """一个 unit 一个 `/v2/render`（与生产 9885 的调法相同：open → N 次 render → close）。"""
    base = server.rstrip("/")
    opened = json.loads(_http_post(base + "/v2/render/open", {"voice": "albion"}))
    addr = {"session_id": opened["session_id"], "generation": opened["generation"]}
    files, timings = [], []
    try:
        for i, u in enumerate(units):
            ub = {k: v for k, v in u.items() if not k.startswith("_")}
            ub["seed"] = int(seed)
            body = dict(addr, plan_version=u["_plan"].get("plan_version", 2),
                        voice="albion", format="wav", units=[ub])
            t0 = time.perf_counter()
            blob, events, failed, done = _render_sse(base + "/v2/render", body)
            el = time.perf_counter() - t0
            if failed or not blob or not events.get("audio_chunk"):
                raise RuntimeError("render 没给出音频（failed=%r events=%s done=%s）"
                                   % (failed, events, done))
            path = raw_dir / ("%s_seed%d_s%d.wav" % (line["id"], seed, i))
            path.write_bytes(blob)
            files.append(path)
            timings.append({"sub_index": i, "seconds_http": round(el, 2),
                            "bytes": len(blob)})
    finally:
        try:
            _http_post(base + "/v2/render/close", addr)
        except Exception:
            pass
    return files, {"sub_index_timings": timings, "session": opened.get("session_id")}


def v5_runtime(args):
    sys.path.insert(0, str(V5))
    import torch
    if not torch.cuda.is_available():
        raise SystemExit("[N] 这个 python 看不到 CUDA：要用 tts/irodori-v5/.venv，并且没有别的进程占满显存")
    from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey
    key = RuntimeKey(checkpoint=str(Path(args.checkpoint).resolve()),
                     model_device="cuda", codec_device=args.codec_device,
                     model_precision="bf16", codec_precision="bf16")
    t0 = time.perf_counter()
    runtime = InferenceRuntime.from_key(key)
    torch.cuda.reset_peak_memory_stats()
    print("[n] v5 加载 %.1fs，加载后 allocated %.0f MB" % (
        time.perf_counter() - t0, torch.cuda.memory_allocated() / 2**20), flush=True)
    return runtime


def render_n_attempt(runtime, line: dict, seed: int, path: Path, args) -> dict:
    from irodori_tts.inference_runtime import SamplingRequest, save_wav
    kwargs = {"text": line["ja_tagged"], "style_caption": line["style_en"], "seed": int(seed)}
    if args.ref_embed:
        kwargs["ref_embed"] = str(Path(args.ref_embed).resolve())
    else:
        kwargs["ref_wavs"] = [str(REF_DIR / n) for n in REF_WAVS]
    req = SamplingRequest(**kwargs)
    t0 = time.perf_counter()
    res = runtime.synthesize(req, log_fn=None)
    el = time.perf_counter() - t0
    path.parent.mkdir(parents=True, exist_ok=True)
    save_wav(str(path), res.audio, res.sample_rate)
    return {"seconds_audio": round(float(res.audio.shape[-1]) / float(res.sample_rate), 3),
            "seconds_wall": round(el, 2), "sample_rate": int(res.sample_rate),
            "used_seed": int(res.used_seed),
            "cfg_scale_tag": req.cfg_scale_tag, "cfg_scale_speaker": req.cfg_scale_speaker,
            "cfg_scale_style": req.cfg_scale_style, "num_steps": req.num_steps,
            "speaker_source": kwargs.get("ref_embed") or "ref_wavs"}


def _needs_try(entry, seed) -> bool:
    """这一条在这一颗种子上海要不要试：已过关、或这颗种子已经试过（含渲染失败）就不再试。"""
    if entry and entry.get("chosen") is not None:
        return False
    if not entry:
        return True
    return seed not in {a.get("seed") for a in entry.get("attempts") or []}


def _settle(entry) -> None:
    """三颗种子都试完还没过关时的收尾：44 优先（那一次得真有文件），否则最小的可用种子。

    三颗全渲染失败 ⇒ `chosen` 留 None 并标 `all_failed`（`run_render` 末尾会明确打印、返回非 0）。
    """
    if entry.get("chosen") is not None:
        return
    attempts = entry.get("attempts") or []
    if not set(SEEDS) <= {a.get("seed") for a in attempts}:
        return                                   # 还有种子没试，轮不到收尾
    usable = sorted(a["seed"] for a in attempts if not a.get("failed") and a.get("file"))
    entry["chosen"] = SEEDS[0] if SEEDS[0] in usable else (usable[0] if usable else None)
    entry["fallback_red"] = True                 # 三个都不过：无论用哪颗都标红
    if entry["chosen"] is None:
        entry["all_failed"] = True


def run_seeds(lines, entries, render_one, judge_round, seeds=SEEDS, log=print) -> dict:
    """三颗种子按「第一颗过关就停」推进；`render_one` / `judge_round` 可注入（自检用假的）。

    * 待试 = `chosen` 还是 None、且这颗种子**没试过**的句子（中断重跑接着试，不重复记 attempts）；
    * 渲染失败也算试过（进 attempts 的 `failed`），并且走到同一个收尾判断；
    * `render_one(line, seed)` → att（含 `joined`/`seg_paths`，失败就抛异常）；
    * `judge_round(todo, seed, atts)` → {line_id: verdict}（verdict 至少含 `passed`/`why`）。
    """
    for seed in seeds:
        todo = [l for l in lines if _needs_try(entries.get(l["id"]), seed)]
        if not todo:
            continue
        log("seed %d：%d 条待试" % (seed, len(todo)))
        atts, failures = {}, {}
        for line in todo:
            try:
                atts[line["id"]] = render_one(line, seed)
            except Exception as e:               # 单条失败不打断整轮
                failures[line["id"]] = "%s: %s" % (type(e).__name__, str(e)[:300])
                log("%s seed%d 渲染失败 %s" % (line["id"], seed, e))
        ok_lines = [l for l in todo if l["id"] in atts]
        verdicts = judge_round(ok_lines, seed, atts) if ok_lines else {}
        for line in todo:
            entry = entries.setdefault(line["id"], {"id": line["id"], "attempts": [],
                                                    "chosen": None})
            if line["id"] in failures:
                entry["attempts"].append({"seed": seed, "failed": failures[line["id"]]})
                continue
            att = atts[line["id"]]
            got = verdicts.get(line["id"]) or {"passed": False, "why": ["没有判定结果"]}
            att.update({"passed": got["passed"], "why": got.get("why") or []})
            entry["attempts"].append(att)
            if got["passed"] and entry.get("chosen") is None:
                entry["chosen"] = seed
            log("%s seed%d %s%s" % (line["id"], seed, "过关" if got["passed"] else "淘汰",
                                    "" if got["passed"] else "：" + "；".join(got.get("why") or [])))
        for line in todo:
            _settle(entries[line["id"]])
    for entry in entries.values():
        _settle(entry)
    return entries


def run_render(group: str, lines, args) -> int:
    OUT.mkdir(parents=True, exist_ok=True)
    out_dir = OUT / group.lower()
    raw_dir = out_dir / "raw"
    raw_dir.mkdir(parents=True, exist_ok=True)
    decisions_path = OUT / "decisions.json"
    decisions = {}
    if decisions_path.is_file():
        decisions = json.loads(decisions_path.read_text(encoding="utf-8"))
    decisions.setdefault(group, {})
    plans = build_o_units(lines, build_emotions(lines)) if group == "O" else None
    judge = None
    runtime = None
    meta_extra = {}
    if group == "O":
        try:                                    # 先确认 :9889 在生产上起着，别把 12 条全记成失败
            opened = json.loads(_http_post(args.server.rstrip("/") + "/v2/render/open",
                                           {"voice": "albion"}))
            _http_post(args.server.rstrip("/") + "/v2/render/close",
                       {"session_id": opened["session_id"], "generation": opened["generation"]})
            print("[O] %s 可用（render open/close 通过）" % args.server, flush=True)
        except Exception as e:
            print("[O] 连不上 %s：%s\n    渲染这一单要先在生产上起 :9889（本脚本不起服务）"
                  % (args.server, e), file=sys.stderr)
            return 3
    if group == "N":
        if not args.ref_embed and not all((REF_DIR / n).is_file() for n in REF_WAVS):
            print("[N] 参考音不全：%s" % (REF_DIR,), file=sys.stderr)
            return 3
        runtime = v5_runtime(args)
        meta_extra["v5_ref"] = (str(Path(args.ref_embed)) if args.ref_embed else list(REF_WAVS))
        meta_extra["v5_checkpoint"] = str(Path(args.checkpoint))
    def render_one(line, seed):
        """一条 × 一颗种子：渲染 → 拼接整形 → 落盘，返回写进 attempts 的记录。"""
        joined = out_dir / ("%s_seed%d.wav" % (line["id"], seed))
        att = {"seed": seed, "seed_id": line["id"], "file": str(joined.relative_to(OUT)),
               "joined": str(joined)}
        if group == "O":
            plan = next(p for p in plans if p["id"] == line["id"])
            if joined.is_file() and not args.force:          # 断点续跑：文件在就不重渲
                seg_paths = sorted(raw_dir.glob("%s_seed%d_s*.wav" % (line["id"], seed)))
                att["reused"] = True
                if not seg_paths:
                    seg_paths = [joined]
            else:
                seg_paths, timing = render_o_attempt(line, plan["units"], seed, raw_dir,
                                                     args.server)
                y, sr, info = join_shaped(seg_paths, line["zh"])
                write_wav(joined, y, sr)
                att.update(timing, join=info, seconds_audio=round(len(y) / sr, 3))
        else:
            raw = raw_dir / ("%s_seed%d.wav" % (line["id"], seed))
            if joined.is_file() and not args.force:
                att["reused"] = True
            else:
                att.update(render_n_attempt(runtime, line, seed, raw, args))
                y, sr, info = join_shaped([raw], line["zh"])
                write_wav(joined, y, sr)
                att.update(join=info, seconds_audio=round(len(y) / sr, 3))
            seg_paths = [raw if raw.is_file() else joined]
        att["seg_paths"] = [str(q) for q in seg_paths]
        return att

    def judge_round(todo, seed, atts):
        """一轮的判定：一条样音量一次（ASR + 分段 F0 + 相似度）。"""
        if judge_box["j"] is None:
            judge_box["j"] = Judge(Path(args.ear_python), args.whisper)
        items = [{"wav": atts[l["id"]]["joined"], "text": l["ja_plain"],
                  "want_sim": l["id"] not in SIM_SKIP_LINES} for l in todo]
        meas_all = judge_box["j"].measure(items)
        cleanup_temp_files()                     # 分段量化时的临时 wav 别攒着
        out = {}
        for line in todo:
            att = atts[line["id"]]
            got = judge_verdict(meas_all.get(att["joined"]) or
                                {"asr": {"error": "没有测量结果"}, "chunks": []}, line["id"])
            att.update({"passed": got["passed"], "why": got["why"],
                        "asr_missing": (got["asr"] or {}).get("missing"),
                        "asr_extra": (got["asr"] or {}).get("extra"),
                        "asr": (got["asr"] or {}).get("asr"),
                        "asr_english": (got["asr"] or {}).get("english"),
                        "chunks": got["chunks"]})
            out[line["id"]] = got
        return out

    judge_box = {"j": None}
    if args.force:
        decisions[group] = {}                # 从头来：清掉本组旧判定（wav 也重渲）
    try:
        run_seeds(lines, decisions[group], render_one, judge_round,
                  log=lambda m: print("[%s] %s" % (group, m), flush=True))
        decisions_path.write_text(json.dumps(decisions, ensure_ascii=False, indent=1),
                                  encoding="utf-8")
    finally:
        cleanup_temp_files()
        if runtime is not None:
            try:
                meta_extra["v5_torch_peak_mb"] = round(
                    sys.modules["torch"].cuda.max_memory_allocated() / 2**20, 1)
                meta_extra["gpu_used_mb_at_end"] = _gpu_used_mb()
                runtime.unload()
            except Exception:
                pass
    write_render_meta(group, meta_extra)
    entries = decisions[group]
    print("\n[%s] %d 条：%s" % (group, len(entries), ", ".join(
        "%s=seed%s%s" % (k, entries[k].get("chosen"), "*红" if entries[k].get("fallback_red") else "")
        for k in sorted(entries))))
    red = [k for k, v in entries.items() if v.get("fallback_red")]
    if red:
        print("[%s] 三个种子都不过（用能用的最小种子，标红）：%s" % (group, ",".join(red)))
    dead = [k for k, v in entries.items() if v.get("all_failed") or v.get("chosen") is None]
    if dead:
        print("[%s] 三次渲染全失败，没有可用音频：%s" % (group, ",".join(dead)), file=sys.stderr)
        return 4
    return 0


def _gpu_used_mb():
    """整卡已用显存（MB）；查不到返回 None（只记数字，不影响出声）。"""
    try:
        out = subprocess.run(["nvidia-smi", "--query-gpu=memory.used",
                              "--format=csv,noheader,nounits"],
                             capture_output=True, text=True, timeout=10)
        vals = [int(x.strip()) for x in out.stdout.splitlines() if x.strip().isdigit()]
        return max(vals) if vals else None
    except Exception:
        return None


def write_render_meta(group: str, extra: dict) -> None:
    p = OUT / "render_meta.json"
    meta = json.loads(p.read_text(encoding="utf-8")) if p.is_file() else {}
    meta.setdefault("environment", {})
    meta["environment"].update({"python": sys.executable, "script": str(HERE),
                                "env": env_snapshot(), "at": _now()})
    meta.setdefault("groups", {})[group] = extra
    p.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")


def _now() -> str:
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


# ---------------------------------------------------------------- 盲听页

def ab_flags(n: int = 12) -> list[bool]:
    """固定的 A/B 打乱：一半对一半，同一份数据永远得到同一结果（`--selftest` 复现检查）。"""
    rng = random.Random(SHUFFLE_SEED)
    flags = [True] * (n // 2) + [False] * (n - n // 2)
    rng.shuffle(flags)
    return flags


def _page_html(items) -> str:
    """items = [{"q": 1, "id": "L01", "scene":…, "zh":…, "ja":…, "a": 文件名, "b": 文件名}]"""
    CSS = ("body{font:16px/1.6 system-ui,'Microsoft YaHei',sans-serif;max-width:700px;"
           "margin:28px auto;padding:0 16px;color:#222;background:#fbfbfb}"
           "h1{font-size:20px}fieldset{border:1px solid #ddd;border-radius:8px;"
           "margin:0 0 18px;padding:12px 16px;background:#fff}"
           "legend{font-weight:600;padding:0 6px}.scene{color:#555;margin:2px 0 8px}"
           ".zh{margin:2px 0 4px}.ja{color:#333;margin:2px 0 12px}"
           ".clip{display:flex;gap:10px;align-items:center;margin:6px 0}"
           "audio{flex:1;min-width:0}.opts{display:flex;gap:18px;flex-wrap:wrap;margin-top:8px}"
           "label{cursor:pointer;padding:4px 0}.note{margin-top:8px}"
           ".note input{width:100%;padding:6px 8px;border:1px solid #ddd;border-radius:6px;"
           "font:14px system-ui}#out{font:600 16px ui-monospace,monospace;user-select:all;"
           "overflow-wrap:anywhere;background:#fff;border:1px dashed #bbb;padding:10px;"
           "border-radius:6px;min-height:44px}")
    JS = """
const TOK = {A:"A", B:"B", S:"差不多", N:"都不像"};
const f = document.getElementById('f'), out = document.getElementById('out');
function val(name){
  const el = f.elements[name];
  return el ? (el.value || '') : '';
}
function line(){
  const parts = [], notes = [];
  for (let i = 1; i <= NQ; i++) {
    const q = 'q' + String(i).padStart(2, '0');
    const v = val(q);
    parts.push(IDS[i-1] + '=' + (v ? TOK[v] : '_'));
    const nt = val('note' + String(i).padStart(2, '0')).trim();
    if (nt) notes.push(IDS[i-1] + ':' + nt);
  }
  out.textContent = parts.join(' ') + (notes.length ? ' | 备注 ' + notes.join(' ') : '');
}
f.addEventListener('change', line);
f.addEventListener('input', line);
line();
f.addEventListener('play', e => {
  f.querySelectorAll('audio').forEach(a => { if (a !== e.target) a.pause(); });
}, true);
"""
    head = ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>阿尔比恩 盲听 12 句</title><style>%s</style></head><body>\n" % CSS)
    body = ["<h1>阿尔比恩 · 盲听 12 句</h1>",
            "<p>每题两条说的是同一句话，只有「听起来像不像她」不同。凭第一感觉选，"
            "听不出就选「差不多」。顺序是随机的，别猜。</p>",
            "<form id=\"f\">"]
    for it in items:
        body.append(
            "<fieldset><legend>%d</legend>"
            "<p class=\"scene\">%s</p><p class=\"zh\">%s</p><p class=\"ja\">%s</p>"
            "<div class=\"clip\"><b>A</b><audio controls preload=\"none\" src=\"%s\"></audio></div>"
            "<div class=\"clip\"><b>B</b><audio controls preload=\"none\" src=\"%s\"></audio></div>"
            "<div class=\"opts\">"
            "<label><input type=\"radio\" name=\"q%02d\" value=\"A\">A 更像她</label>"
            "<label><input type=\"radio\" name=\"q%02d\" value=\"B\">B 更像她</label>"
            "<label><input type=\"radio\" name=\"q%02d\" value=\"S\">差不多</label>"
            "<label><input type=\"radio\" name=\"q%02d\" value=\"N\">都不像</label></div>"
            "<div class=\"note\"><span>备注</span>"
            "<input type=\"text\" name=\"note%02d\"></div></fieldset>"
            % (it["q"], it["scene"], it["zh"], it["ja"], it["a"], it["b"],
               it["q"], it["q"], it["q"], it["q"], it["q"]))
    body.append("<p>做完把这行发回聊天里：</p><p id=\"out\"></p></form>")
    ids = json.dumps([it["id"] for it in items], ensure_ascii=False)
    body.append("<script>const NQ=%d, IDS=%s;%s</script>" % (len(items), ids, JS))
    body.append("</body></html>\n")
    return head + "\n".join(body)


def page_leaks(page_dir: Path, html: str = "") -> list[str]:
    """页面目录里不能看出哪条是哪个模型：文件名与源码都不许出现 v4/v5/old/new 之类字样。"""
    bad = []
    src = html
    if page_dir.is_dir():
        for p in page_dir.rglob("*"):
            if p.is_file() and p.suffix == ".html":
                src += p.read_text(encoding="utf-8", errors="replace")
    low = src.lower()
    for w in FORBIDDEN_PAGE_WORDS:
        if re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(w), low):
            bad.append("源码里有 %r" % w)
    if page_dir.is_dir():
        for p in page_dir.rglob("*"):
            name = p.name.lower()
            for w in FORBIDDEN_PAGE_WORDS:
                if re.search(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(w), name):
                    bad.append("文件名里有 %r：%s" % (w, p.name))
    return bad


def master_loudness(wavs: dict, lines, group: str) -> dict:
    """同一套响度处理：有声帧 RMS 归一到 -20 dBFS、峰值不超 -1 dBFS；不裁剪、不变速。

    耳语句（`WHISPER_LINES`）不按有声帧拉平 —— 那会把耳语拉成喊 —— 改用**本组其余 11 条
    增益的中位数**，组内相对音量保持不变。同一句的两条（O/N）走同一个函数与同样的目标。
    """
    gains = {i: TARGET_RMS_DBFS - voiced_rms_db(*wavs[i]) for i in wavs}
    normal = [g for i, g in gains.items() if i not in WHISPER_LINES]
    med = float(np.median(normal)) if normal else 0.0
    info = {}
    for line in lines:
        i = line["id"]
        y, sr = wavs[i]
        g = med if i in WHISPER_LINES else gains[i]
        y2 = apply_gain(y, g)
        pk = peak_db(y2)
        if pk > PEAK_CEIL_DBFS:
            g -= (pk - PEAK_CEIL_DBFS)
            y2 = apply_gain(y, g)
        y2 = np.clip(y2, -1.0, 1.0)
        wavs[i] = (y2, sr)
        info[i] = {"group": group, "gain_db": round(g, 2),
                   "rms_in_db": round(voiced_rms_db(y, sr), 2),
                   "peak_out_db": round(peak_db(y2), 2),
                   "whisper": i in WHISPER_LINES}
    info["_median_gain_db"] = round(med, 2)
    return info


def collect_wavs(lines, decisions) -> dict:
    """按 decisions 里选中的种子取两组的成品（三个都不过就用 44 那一版，已标红）。"""
    wavs = {}
    for g in ("O", "N"):
        group_dir = OUT / g.lower()
        if g not in decisions:
            raise SystemExit("[page] decisions.json 里没有 %s 组" % g)
        wavs[g] = {}
        for line in lines:
            entry = decisions[g].get(line["id"]) or {}
            seed = entry.get("chosen")
            if seed is None:
                raise SystemExit("[page] %s 组 %s 没有选中的种子" % (g, line["id"]))
            p = group_dir / ("%s_seed%d.wav" % (line["id"], seed))
            if not p.is_file():
                raise SystemExit("[page] 缺文件：%s" % p)
            wavs[g][line["id"]] = read_wav(p)
    return wavs


def fake_wavs(lines, sr: int = 48000) -> dict:
    """假音频：两组用不同频率的 1.2 s 正弦（只为验出页这一步，别当真的听）。"""
    out = {}
    t = np.arange(int(1.2 * sr)) / float(sr)
    for g, freq in (("O", 220.0), ("N", 660.0)):
        y = (0.3 * np.sin(2 * np.pi * freq * t) * np.hanning(len(t))).astype("float32")
        out[g] = {line["id"]: (y.copy(), sr) for line in lines}
    return out


def run_page(args) -> int:
    lines = load_lines(Path(args.data))
    page_dir = Path(args.page_out)
    key_path = Path(args.key_out)
    page_dir.mkdir(parents=True, exist_ok=True)
    for old in page_dir.glob("*.wav"):        # 只清音频，别删别的
        old.unlink()
    if args.fake:
        decisions = {"O": {}, "N": {}}
        for g in ("O", "N"):
            for line in lines:
                decisions[g][line["id"]] = {"chosen": SEEDS[0], "attempts": []}
        wavs = fake_wavs(lines)
        print("[page] 假音频模式：只验出页这一步（正弦波 220/660 Hz，各 1.2 s）", flush=True)
    else:
        dec_path = OUT / "decisions.json"
        if not dec_path.is_file():
            raise SystemExit("[page] 还没有 %s：先跑 --render-o / --render-n" % dec_path)
        decisions = json.loads(dec_path.read_text(encoding="utf-8"))
        wavs = collect_wavs(lines, decisions)

    loud = {g: master_loudness(wavs[g], lines, g) for g in ("O", "N")}
    flags = ab_flags(len(lines))
    items, key = [], {"note": "A/B 打乱用固定种子 %d；O=现在的声音（生产 v4.1），N=v5+标签"
                             % SHUFFLE_SEED,
                      "shuffle_seed": SHUFFLE_SEED, "questions": []}
    for i, line in enumerate(lines):
        q = i + 1
        o_is_a = flags[i]
        a_file = "q%02d_A.wav" % q
        b_file = "q%02d_B.wav" % q
        write_wav(page_dir / a_file, *wavs["O" if o_is_a else "N"][line["id"]])
        write_wav(page_dir / b_file, *wavs["N" if o_is_a else "O"][line["id"]])
        items.append({"q": q, "id": line["id"], "scene": line["scene"], "zh": line["zh"],
                      "ja": line["ja_plain"], "a": a_file, "b": b_file})
        key["questions"].append({"q": q, "id": line["id"], "A": "O" if o_is_a else "N",
                                 "B": "N" if o_is_a else "O"})
    html = _page_html(items)
    (page_dir / "index.html").write_text(html, encoding="utf-8")
    leaks = page_leaks(page_dir, html)
    if leaks:
        raise SystemExit("[page] 页面会泄漏分组：%s" % "；".join(leaks))
    key["loudness"] = loud
    key["decisions"] = {g: {i: (decisions[g][i].get("chosen"),
                               len(decisions[g][i].get("attempts") or []),
                               bool(decisions[g][i].get("fallback_red")))
                            for i in decisions[g]} for g in ("O", "N")}
    key_path.parent.mkdir(parents=True, exist_ok=True)
    key_path.write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
    n_a_o = sum(1 for f in flags if f)
    print("[page] 响度：O 中位增益 %+.1f dB / N %+.1f dB（目标 %.0f dBFS RMS，峰值 ≤ %.0f dBFS）"
          % (loud["O"]["_median_gain_db"], loud["N"]["_median_gain_db"],
             TARGET_RMS_DBFS, PEAK_CEIL_DBFS))
    print("[page] %s：%d 题，O 在 A 的 %d 题 / 在 B 的 %d 题" % (
        page_dir, len(items), n_a_o, len(items) - n_a_o))
    print("[page] 答案写在 %s（页面目录外面）" % key_path)
    return 0


# ---------------------------------------------------------------- 自检（不用显卡、不联网）

def _selftest_seeds() -> list[str]:
    """换种子重试的五种情况（假渲染 + 假判定，全在临时目录里，不碰 tests/output）。"""
    import tempfile
    problems: list[str] = []
    td = Path(tempfile.mkdtemp(prefix="scene_seeds_"))

    def run(behaviour, line_ids, preset=None):
        """behaviour[line_id][seed] = pass|fail|boom；返回 (tries, entries)。"""
        tries = []

        def render_one(line, seed):
            b = (behaviour.get(line["id"]) or {}).get(seed, "fail")
            tries.append((line["id"], seed))
            if b == "boom":
                raise RuntimeError("假渲染失败")
            # 不真写 wav：收尾判断只看 attempts 里有没有 file
            return {"seed": seed, "seed_id": line["id"],
                    "file": "%s_seed%d.wav" % (line["id"], seed),
                    "joined": str(td / ("%s_seed%d.wav" % (line["id"], seed))),
                    "seg_paths": []}

        def judge_round(todo, seed, atts):
            out = {}
            for line in todo:
                ok = (behaviour.get(line["id"]) or {}).get(seed, "fail") == "pass"
                out[line["id"]] = {"passed": ok, "why": [] if ok else ["假判定：不过"]}
            return out

        lines = [{"id": i, "zh": "x", "ja_plain": "x"} for i in line_ids]
        entries = dict(preset or {})
        run_seeds(lines, entries, render_one, judge_round, log=lambda m: None)
        return tries, entries

    # ① 第一次就过：只试 44
    tries, e = run({"A": {44: "pass"}}, ["A"])
    if tries != [("A", 44)]:
        problems.append("种子①：试了 %s，应只试 44" % (tries,))
    if [a["seed"] for a in e["A"]["attempts"]] != [44] or e["A"]["chosen"] != 44:
        problems.append("种子①：chosen=%r attempts=%s" % (e["A"]["chosen"], e["A"]["attempts"]))
    if e["A"].get("fallback_red"):
        problems.append("种子①：过关了不该标红")

    # ② 44 不过、45 过：chosen=45，不试 46
    tries, e = run({"B": {44: "fail", 45: "pass"}}, ["B"])
    if tries != [("B", 44), ("B", 45)]:
        problems.append("种子②：试了 %s，应只试 44/45" % (tries,))
    if e["B"]["chosen"] != 45 or [a["seed"] for a in e["B"]["attempts"]] != [44, 45]:
        problems.append("种子②：chosen=%r attempts=%s"
                        % (e["B"]["chosen"], [a["seed"] for a in e["B"]["attempts"]]))
    if e["B"].get("fallback_red"):
        problems.append("种子②：过关了不该标红")

    # ③ 全不过：三颗都试满，chosen=44 且标红
    tries, e = run({"C": {}}, ["C"])
    if [t[1] for t in tries] != [44, 45, 46]:
        problems.append("种子③：试了 %s，应 44/45/46 都试" % (tries,))
    if e["C"]["chosen"] != 44 or not e["C"].get("fallback_red"):
        problems.append("种子③：chosen=%r red=%r" % (e["C"]["chosen"],
                                                      e["C"].get("fallback_red")))
    if len(e["C"]["attempts"]) != 3:
        problems.append("种子③：attempts %d 条，应 3 条" % len(e["C"]["attempts"]))

    # ④ 44 渲染失败、45/46 不过关：用 45 并标红
    tries, e = run({"D": {44: "boom", 45: "fail", 46: "fail"}}, ["D"])
    if [t[1] for t in tries] != [44, 45, 46]:
        problems.append("种子④：试了 %s，应 44/45/46 都试" % (tries,))
    if e["D"]["chosen"] != 45:
        problems.append("种子④：chosen=%r，应 45（44 没文件）" % e["D"]["chosen"])
    if not e["D"].get("fallback_red") or e["D"]["attempts"][0].get("failed") is None:
        problems.append("种子④：没标红或没记 44 的失败（%s）" % e["D"]["attempts"][0])

    # ⑤ 判定里已有 44 的记录：重跑从 45 接着试，不重复记 attempts
    preset = {"E": {"id": "E", "attempts": [{"seed": 44, "failed": "上次渲染失败"}],
                    "chosen": None}}
    tries, e = run({"E": {45: "fail", 46: "fail"}}, ["E"], preset=preset)
    if [t[1] for t in tries] != [45, 46]:
        problems.append("种子⑤：重跑试了 %s，应只补 45/46" % (tries,))
    seeds = [a["seed"] for a in e["E"]["attempts"]]
    if seeds != [44, 45, 46]:
        problems.append("种子⑤：attempts %s，应 [44,45,46] 且不重复" % (seeds,))
    if e["E"]["chosen"] != 45 or not e["E"].get("fallback_red"):
        problems.append("种子⑤：chosen=%r red=%r（应 45 / 标红）"
                        % (e["E"]["chosen"], e["E"].get("fallback_red")))

    try:
        td.rmdir()
    except OSError:
        pass
    tag = {n: ("错" if any(x.startswith("种子" + n) for x in problems) else "过")
           for n in "①②③④⑤"}
    print("[selftest] 换种子：①只试44=%s ②44不过45过=%s ③全不过用44=%s(红) "
          "④44渲染失败用45=%s(红) ⑤续跑只补45,46=%s"
          % (tag["①"], tag["②"], tag["③"], tag["④"], tag["⑤"]))
    return problems



def _selftest_audio() -> list[str]:
    """两段合成音的断言（不联网、不用显卡）。

    ① 前半 300 Hz + 0.5 s 静音 + 后半 150 Hz：按整句中位看不出问题（160–300 之间），
       分段判必须淘汰 —— 这就是之前漏掉「后半句变男声」的那类。
    ② 句首很轻的内容要留住：−35 dBFS 的「吸气」原样出现在输出里；再补一条刚好落在
       裁与不裁边界上的（−44 dBFS，生产会连它一起裁掉），必须走「保留」那一支；
       头尾干净时与生产 `gap_shaper` 逐字节相同。
    """
    import tempfile
    problems = []
    sr = 48000
    td = Path(tempfile.mkdtemp(prefix="scene_selftest_"))
    try:
        t_a = np.arange(int(1.0 * sr)) / float(sr)
        t_b = np.arange(int(1.0 * sr)) / float(sr)
        y = np.concatenate([0.3 * np.sin(2 * np.pi * 300 * t_a),
                            np.zeros(int(0.5 * sr), dtype=np.float64),
                            0.3 * np.sin(2 * np.pi * 150 * t_b)]).astype("float32")
        p1 = td / "half_male.wav"
        write_wav(p1, y, sr)
        meas = measure_wav(p1, "ああ", asr_model=None, want_sim=False)
        spans = [(c["t0"], c["t1"]) for c in meas.get("chunks") or []]
        if len(spans) < 2:
            problems.append("分段 F0：0.5 s 静音没把合成音切成两段（切出 %d 段）" % len(spans))
        verdict = judge_verdict(dict(meas, asr={"missing": 0, "extra": 0, "english": [],
                                                "asr": "ああ"}), "L01")
        if verdict["passed"]:
            problems.append("分段 F0：300 Hz+150 Hz 的合成音居然判过关")
        elif not any("F0" in w for w in verdict["why"]):
            problems.append("分段 F0：判不过的理由不是 F0：%s" % verdict["why"])

        tone = (0.3 * np.sin(2 * np.pi * 300 * t_a)).astype("float32")
        # 峰值 0.95（≈−0.4 dBFS）才有意义：生产的起音阈值是「峰值 −40 dB」≈−40 dBFS，
        # 只有峰值够响时，−45…−50 dBFS 的气口才会落在「会被裁掉」的那一侧。
        loud_tone = (0.95 * np.sin(2 * np.pi * 300 * t_a)).astype("float32")
        tail = np.zeros(int(0.9 * sr), dtype=np.float32)
        rng = np.random.RandomState(3)
        breath = (0.0178 * rng.randn(int(0.4 * sr))).astype("float32")     # ≈ −35 dBFS
        p2 = td / "head_breath.wav"
        write_wav(p2, np.concatenate([breath, loud_tone, tail]), sr)
        shaped, info = shape_keep_breath(
            _wav16_bytes(np.concatenate([breath, loud_tone, tail]), sr), "sentence")
        y3, _ = read_wav(io.BytesIO(shaped))
        head_peak = float(np.abs(y3[:int(0.35 * sr)]).max()) if y3.size else 0.0
        if 20 * np.log10(head_peak + 1e-12) < -38:
            problems.append("不裁呼吸：句首 −35 dBFS 的内容在输出里没了（%.1f dBFS）"
                            % (20 * np.log10(head_peak + 1e-12)))
        if "head_cut_s" not in info or "tail_cut_s" not in info:
            problems.append("不裁呼吸：没记录裁了多少秒（%s）" % info)
        if not info.get("tail_kept") and info.get("tail_cut_s", 0) < 0.5:
            problems.append("不裁呼吸：纯静音尾巴应该照生产裁掉（%s）" % info)

        # 边界：−44 dBFS 的句首内容在生产里会被裁掉，规则要求保留它
        soft = (0.0063 * np.sin(2 * np.pi * 500 * np.arange(int(0.4 * sr)) / sr)).astype("float32")
        shaped2, info2 = shape_keep_breath(
            _wav16_bytes(np.concatenate([soft, loud_tone, tail]), sr), "sentence")
        y4, _ = read_wav(io.BytesIO(shaped2))
        head2 = float(np.abs(y4[:int(0.35 * sr)]).max()) if y4.size else 0.0
        if not info2.get("head_kept"):
            problems.append("不裁呼吸：−44 dBFS 的句首内容没走「保留」分支（%s）" % info2)
        elif 20 * np.log10(head2 + 1e-12) < -50:
            problems.append("不裁呼吸：−44 dBFS 的句首内容保留后峰值只有 %.1f dBFS"
                            % (20 * np.log10(head2 + 1e-12)))

        # 干净的头尾（没有呼吸）必须与生产 gap_shaper 逐字节一致
        clean = _wav16_bytes(np.concatenate([np.zeros(int(0.3 * sr)), tone, tail]), sr)
        mine, _ = shape_keep_breath(clean, "sentence")
        theirs = prod()["gap_shaper"].shape(clean, "sentence")
        if mine != theirs:
            problems.append("不裁呼吸：头尾干净时与生产 gap_shaper 输出不一致")
    finally:
        for q in td.glob("*"):
            try:
                q.unlink()
            except OSError:
                pass
        try:
            td.rmdir()
        except OSError:
            pass
    return problems


def run_selftest(args) -> int:
    lines = load_lines(Path(args.data))
    problems = []
    if len(lines) != 12:
        problems.append("台词数 %d != 12" % len(lines))
    if len({l["id"] for l in lines}) != len(lines):
        problems.append("id 有重复")
    need = ("id", "emotion", "scene", "zh", "ja_plain", "ja_tagged", "style_en")
    for line in lines:
        miss = [k for k in need if not (line.get(k) or "").strip()]
        if miss:
            problems.append("%s 缺字段 %s" % (line.get("id"), ",".join(miss)))
            continue
        if strip_tags(line["ja_tagged"]) != line["ja_plain"]:
            problems.append("%s 台词去标签后 != ja_plain" % line["id"])
        left = _ANGLE.sub("", _TAG.sub("", line["ja_tagged"]))
        if left != line["ja_plain"]:
            problems.append("%s 去标签后还有残留字符" % line["id"])
        if strip_emoji(line["ja_plain"]) != line["ja_plain"]:
            problems.append("%s ja_plain 里带 emoji" % line["id"])

    # 分句还原：切开的日文拼回去必须逐字节等于 ja_plain
    for line in lines:
        pieces = ja_pieces(line["zh"], line["ja_plain"])
        if "".join(pieces) != line["ja_plain"]:
            problems.append("%s 分句拼回去 != ja_plain" % line["id"])

    # O 组：真实 prepare + 规划，检查「两组文本去标签和 emoji 后逐字相同」
    emotions = load_emotions()
    partial = [l for l in lines if l["id"] not in emotions]
    VC = prod()["voice_caption"]
    spy: list[str] = []
    _orig_caption_for = VC.caption_for

    def _spy(cues, ja_text="", zh_text="", fallback="neutral", prefix=""):
        spy.append(zh_text or "")
        return _orig_caption_for(cues, ja_text, zh_text=zh_text, fallback=fallback, prefix=prefix)

    VC.caption_for = _spy
    try:
        plans = build_o_units(lines, emotions)
    finally:
        VC.caption_for = _orig_caption_for

    # ACT 真的要送到 caption 判定：12 句的 raw_text 都带 ACT，且读出来就是表里那个场景
    for p in plans:
        lid = p["id"]
        raw = p["prepare"].get("raw_text") or ""
        if act_block(lid) not in raw:
            problems.append("%s raw_text 里没有 ACT 块" % lid)
            continue
        want = VC._ACT_SCENE.get(ACT_EMOTION[lid])
        got = VC.act_scene_of(raw)
        if got != want:
            problems.append("%s ACT=%s 读出来的场景 %r != %r"
                            % (lid, ACT_EMOTION[lid], got, want))
        # 走自由描述的那些子段，caption_for 必须真的收到过带 ACT 的原文
        free_units = [u for u in p["units"] if u.get("caption_mode") == "free"]
        if free_units and not any(act_block(lid) in z for z in spy):
            problems.append("%s 走 free 描述却没把 ACT 交给 caption_for" % lid)
    if len(spy) < 9:
        problems.append("caption_for 只被调用了 %d 次（<9），ACT 通路没验到" % len(spy))

    # 哭的两句：明示线索要判对（L01=快哭 cry，L02=真哭 sob + 😭）
    for lid, want_scene, want_emoji in (("L01", "cry", None), ("L02", "sob", "😭")):
        p = next(x for x in plans if x["id"] == lid)
        raw = p["prepare"]["raw_text"]
        seg0 = p["segments"][0]
        scene, basis = VC._scene_basis_of(seg0.get("emotion"), seg0["text"], zh_text=raw)
        if scene != want_scene:
            problems.append("%s 明示线索判成 %r（依据 %s），应为 %r"
                            % (lid, scene, basis, want_scene))
        if want_emoji:
            joined = "".join(u["text"] for u in p["units"])
            if want_emoji not in joined:
                problems.append("%s 少了 %s（真哭 emoji）" % (lid, want_emoji))
        else:
            if "😭" in "".join(u["text"] for u in p["units"]):
                problems.append("%s 不该有 😭（快哭不是真哭）" % lid)

    for p in plans:
        joined = "".join(strip_emoji(u["text"]) for u in p["units"])
        if strip_tags(joined) != p["line"]["ja_plain"]:
            problems.append("%s O 组文本去标签/emoji 后 != ja_plain\n  O: %s"
                            % (p["id"], strip_tags(joined)))
        n_text = strip_emoji(strip_tags(p["line"]["ja_tagged"]))
        if strip_tags(joined) != n_text:
            problems.append("%s 两组文本不一致\n  O: %s\n  N: %s"
                            % (p["id"], strip_tags(joined), n_text))
        # 每个 unit 都要过 9889 的单元校验（与生产同一个函数）
        RQ = prod()["render_queue"]
        for i, u in enumerate(p["units"]):
            body = {k: v for k, v in u.items() if not k.startswith("_")}
            err = RQ._check_unit(body, i, plan_version=u["_plan"].get("plan_version", 4))
            if err:
                problems.append("%s %s" % (p["id"], err))
        for u in p["units"]:
            if len(u["text"]) > 200:
                problems.append("%s 子段 text 过长（%d 字）" % (p["id"], len(u["text"])))
            cap = u["caption"]
            if u.get("caption_mode") != "free":
                pair = prod()["codebook"].allowed_pairs(2).get((u["family"], cap))
                if pair is None:
                    problems.append("%s 码本外条件 %s/%r" % (p["id"], u["family"], cap))

    # 换种子重试的五种情况（假渲染 + 假判定）
    problems.extend(_selftest_seeds())

    # 合成音频：① 后半句变男声要判不过；② 头部有 −35 dBFS 的噪声不许被切掉
    problems.extend(_selftest_audio())

    # A/B 打乱可复现 + 两边各一半
    f1, f2 = ab_flags(12), ab_flags(12)
    if f1 != f2:
        problems.append("A/B 打乱不可复现")
    if sum(1 for f in f1 if f) != 6:
        problems.append("A/B 不是 6/6：%d" % sum(1 for f in f1 if f))
    items = [{"q": i + 1, "id": l["id"], "scene": l["scene"], "zh": l["zh"],
              "ja": l["ja_plain"], "a": "q%02d_A.wav" % (i + 1), "b": "q%02d_B.wav" % (i + 1)}
             for i, l in enumerate(lines)]
    html = _page_html(items)
    leaks = page_leaks(Path(args.page_out), html)
    if leaks:
        problems.append("页面源码/文件名会泄漏：%s" % "；".join(leaks))
    if "L01" not in html or html.count("<audio") != 24:
        problems.append("页面不是 12 题 × 两个播放器")
    if "id=\"out\"" not in html or "NQ=12" not in html:
        problems.append("页面缺「一行答案」")

    for p in problems:
        print("[selftest] FAIL " + p)
    cleanup_temp_files()
    if problems:
        print("[selftest] %d 项不通过" % len(problems))
        return 1
    print("[selftest] OK：12 句台词（去标签=ja_plain）、分句拼回原样、O/N 两组去标签和 emoji 后逐字相同、"
          "9889 单元校验通过、A/B 打乱可复现且 6/6、页面无线索")
    if partial:
        print("[selftest] 提示：%d 句还没有真实情绪缓存（%s），上面用的是「没有情绪」的规划；"
              "跑一次 --plan-only 会补上 12 次翻译调用"
              % (len(partial), ",".join(l["id"] for l in partial)))
    return 0


def run_plan_only(args) -> int:
    lines = load_lines(Path(args.data))
    OUT.mkdir(parents=True, exist_ok=True)
    print("[plan] 生产开关（只列开关名与值，不含任何 key）：%s" % json.dumps(env_snapshot(),
                                                                     ensure_ascii=False))
    print("[plan] 本地配置载入 %d 项，启动 bat 补默认 %d 项" % (
        ENV_BOOT.get("local_env_keys", 0), len(ENV_BOOT.get("bat_defaults", []))), flush=True)
    emotions = build_emotions(lines, refresh=args.refresh_emotion)
    plans = build_o_units(lines, emotions)
    rows = o_rows(plans)
    payload = {"note": "O 组最终发给 :9889 的单元（与 stream_server.render_unit 同形）",
               "environment": env_snapshot(), "at": _now(), "rows": rows,
               "units": [{k: v for k, v in u.items() if not k.startswith("_")}
                         for p in plans for u in p["units"]],
               "details": [{"id": p["id"], "prepare": p["prepare"],
                            "units": [{"unit_id": u["unit_id"], "text": u["text"],
                                       "family": u["family"], "caption": u["caption"],
                                       "cfg": u["cfg"], "tier": u.get("tier"),
                                       "level": u.get("level"),
                                       "caption_mode": u.get("caption_mode"),
                                       "scene_id": u["scene_id"],
                                       "plan_version": u["_plan"]["plan_version"],
                                       "reason": u["_plan"]["reason"],
                                       "voice_caption": u["_seg"]["voice_caption"],
                                       "emotion": u["_seg"]["emotion"]}
                                      for u in p["units"]]} for p in plans]}
    (OUT / "plan_o.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                     encoding="utf-8")
    print("\n| 句 | 段 | family | cfg | caption（caption_mode） | 情绪 |")
    print("| --- | --- | --- | --- | --- | --- |")
    for r in rows:
        emo = r["emotion"] or {}
        print("| %s | %d | %s | %s | %s（%s） | %s |" % (
            r["id"], r["segments"], r["family"], r["cfg"], r["caption"], r["caption_mode"],
            json.dumps(emo, ensure_ascii=False) if emo else "无"))
    print("\n[plan] 12 句、%d 个子段；emoji：%s" % (
        sum(r["segments"] for r in rows),
        ", ".join("%s=%r" % (r["id"], r["emoji"]) for r in rows if r["emoji"]) or "无"))
    print("[plan] 写到 %s" % (OUT / "plan_o.json"))
    print("[plan] 已走的生产步骤：ACT 情绪先验（每句 `%s` 风格，进 raw_text）与哭的括号明示线索"
          "（只 L01/L02，进 raw_text）——两者都不进 speech_text。" % act_block("L01"))
    print("""
[plan] 生产链路里没走的步骤（都不改变这些单元的声音条件）：
  * 没起 :9881 桥与 :9885 网关 —— prepare 与规划器都是纯 CPU 代码，这里直接调同一份函数，
    只少了 HTTP 与队列；
  * 没复现壳侧按 token 预算把一个回复切成多个 unit —— 每句台词本来就是一个 unit；
    句子内部的段数由 `split_for_translation` 与 60 朗读字的切分规则决定（上面「段」那一列）；
  * 翻译腿的分句粒度用定稿 `ja_plain` 在日文句界上还原（拼回去逐字节等于 ja_plain），
    所以念的字与生产一致，只是分段点是按中文源句字数等分挑的；
  * emoji 每条回复 1 个的额度按「一题一次回复」计（session=scene-<id>），与生产同规则；
  * 气口整形与响度在出片阶段做（两组同一套，且不切掉呼吸）。""")
    return 0


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="12 句场景台词的 O/N 盲听（现在的声音 × v5）")
    ap.add_argument("--data", default=str(DATA))
    ap.add_argument("--selftest", action="store_true", help="不用显卡、不联网的自检")
    ap.add_argument("--plan-only", action="store_true", help="打印 O 组最终发给 9889 的单元")
    ap.add_argument("--refresh-emotion", action="store_true", help="重跑 12 次翻译（默认用缓存）")
    ap.add_argument("--render-o", action="store_true", help="渲染 O 组（要 :9889）")
    ap.add_argument("--render-n", action="store_true", help="渲染 N 组（要显卡）")
    ap.add_argument("--page", action="store_true", help="出盲听页")
    ap.add_argument("--fake", action="store_true", help="--page 的假音频（正弦波）自检")
    ap.add_argument("--page-out", default=str(PAGE))
    ap.add_argument("--key-out", default=str(OUT / "scene_key.json"))
    ap.add_argument("--server", default=DEFAULT_SERVER)
    ap.add_argument("--checkpoint", default=str(DEFAULT_CKPT))
    ap.add_argument("--ref-embed", default="", help="v5 音色嵌入（不给就用 6 条参考音）")
    ap.add_argument("--codec-device", default="cuda", choices=("cuda", "cpu"))
    ap.add_argument("--whisper", default="small")
    ap.add_argument("--ear-python", default=str(EAR_PY))
    ap.add_argument("--force", action="store_true", help="已有的尝试 wav 也重渲")
    ap.add_argument("--judge-batch", nargs=2, default=None,
                    metavar=("IN_JSON", "OUT_JSON"), help=argparse.SUPPRESS)
    args = ap.parse_args()

    if args.judge_batch:
        return _judge_batch_main(*args.judge_batch)

    production_env()
    if args.selftest:
        return run_selftest(args)
    if args.plan_only:
        return run_plan_only(args)
    if args.render_o or args.render_n:
        lines = load_lines(Path(args.data))
        rc = 0
        if args.render_o:
            rc |= run_render("O", lines, args)
        if args.render_n:
            rc |= run_render("N", lines, args)
        return rc
    if args.page:
        return run_page(args)
    ap.print_help()
    return 2


if __name__ == "__main__":
    raise SystemExit(main())
