# -*- coding: utf-8 -*-
"""67 调 v5（LoRA@100 + 嵌入@1250）：轻声咬字与情绪转换。

14 句台词（`tests/tts/data/v5_tune_lines.json`）× 种子 44/45/46，12 个组合（组合与判定规则
见任务书「67 的组合和补充规则」，开跑前定死，看到数据不改）：

  基准 B0 = 第 100 步 LoRA + 第 1250 步嵌入，text 3 / tag 5 / speaker 5 / style 5，40 步，
           时长 1.0，`ja_tagged` + `style_en`。下面每项只改一处（14 句全跑）：
           text 4 / text 5 / tag 3 / tag 7 / style 3 / LoRA 第 300 步 / 不挂 LoRA（嵌入照挂）/
           时长 1.1 / `style_ja`；另加轻声组 `ja_tagged_simple`（只 S01–S06）、转换组
           `ja_tagged_graded`（只 T01–T06）。67 收尾复核（47/48/49）加了两个叠加组合
`text5_graded`（cfg_text 5 + ja_tagged_graded，只 T）与 `text5_simple`（cfg_text 5 +
ja_tagged_simple，只 S），各改两处、`STACKED` 单独放行；另改正两处判定口径（音素编辑距离、
静音按条数比 B0），见 TEXT_PHONEME / conversion_bad。

渲染走生产的 `tts/irodori/engine_v5.py`（同一份 `config` / `request_kwargs` / `run_infer`，
模型只加载一次，换组合只换配置：`run_infer(..., cfg=...)`）。听写/归一化/分段/F0/相似度
全部复用 `tests/tts/eval/v5_scene_ab.py` 现成函数，不另写一套。

两段分开跑（显存不同时占）：
    # 渲染（v5 的 venv，占显卡）
    D:\\AI\\Wife\\tts\\irodori-v5\\.venv\\Scripts\\python.exe tests/tts/eval/v5_tune.py --render
    # 判定（ear 的 venv；faster-whisper large-v3 在本地缓存里，同一套解码参数）
    D:\\AI\\Wife\\ear\\.venv\\Scripts\\python.exe tests/tts/eval/v5_tune.py --judge
    # 汇总（不需要显卡/ASR，只读 measured.json）
    D:\\AI\\Wife\\ear\\.venv\\Scripts\\python.exe tests/tts/eval/v5_tune.py --report
    # 不占显卡的自检（组合清单 / 判定规则）
    python tests/tts/eval/v5_tune.py --selftest

产物全在主目录 `tests/output/tts-v5-tune-20261217/`（不入库）：`wavs/<组合>/<句>_s<种子>.wav`、
`render.jsonl`、`render_meta.json`、`measured.json`、`summary.json`、`REPORT.md`。
已有的 wav 不重渲、量过的 wav 不重量（断点续跑）。
"""
from __future__ import annotations

import argparse
import datetime
import json
import os
import re
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
REPO = HERE.parents[3]                 # 本工作树/仓库根（渲染用这里的 engine_v5）
EVAL_DIR = HERE.parent
OUT = Path(r"D:\AI\Wife\tests\output\tts-v5-tune-20261217")
DATA = REPO / "tests" / "tts" / "data" / "v5_tune_lines.json"
V5_ROOT = Path(os.environ.get("ALBION_IRODORI_V5") or r"D:\AI\Wife\tts\irodori-v5")
EAR_PY = Path(r"D:\AI\Wife\ear\.venv\Scripts\python.exe")
G2P_PY = Path(os.environ.get("ALBION_G2P_PY") or r"D:\AI\Wife\tts\GPT-sovits\runtime\python.exe")
WHISPER = "large-v3"
WHISPER_THREADS = 14

SEEDS = (44, 45, 46)
REVIEW_SEEDS = (47, 48, 49)
GROUPS = ("T", "S", "C")
# 数据里的 group 字段是长名字，报告/规则用短标签
GROUP_OF = {"T": "transition", "S": "soft", "C": "calm"}
GROUP_SHORT = {v: k for k, v in GROUP_OF.items()}

# 基准配置（与生产 engine_v5 的默认值同一套；这里显式写出来，组合只在它上面改一处）
BASE_ENV = {
    "ALBION_V5_CHECKPOINT": "checkpoints/v5-Small/model.safetensors",
    "ALBION_V5_LORA": "outputs/albion_lora/checkpoint_0000100",
    "ALBION_V5_EMBED": "outputs/albion_si/checkpoint_0001250.speaker.safetensors",
    "ALBION_V5_CFG_TEXT": "3",
    "ALBION_V5_CFG_TAG": "5",
    "ALBION_V5_CFG_SPEAKER": "5",
    "ALBION_V5_CFG_STYLE": "5",
    "ALBION_V5_STEPS": "40",
    "ALBION_V5_DURATION_SCALE": "1.0",
}
BASE_TEXT, BASE_STYLE = "ja_tagged", "style_en"


def combo(cid, env=None, text=BASE_TEXT, style=BASE_STYLE, lines="all"):
    """一个组合：只比 B0 改一处的配置 + 用哪个文本字段 + 用哪条描述语言 + 跑哪些句子。"""
    return {"id": cid, "env": dict(env or {}), "text": text, "style": style, "lines": lines}


COMBOS = [
    combo("B0"),
    combo("text4", {"ALBION_V5_CFG_TEXT": "4"}),
    combo("text5", {"ALBION_V5_CFG_TEXT": "5"}),
    combo("tag3", {"ALBION_V5_CFG_TAG": "3"}),
    combo("tag7", {"ALBION_V5_CFG_TAG": "7"}),
    combo("style3", {"ALBION_V5_CFG_STYLE": "3"}),
    combo("lora300", {"ALBION_V5_LORA": "outputs/albion_lora/checkpoint_0000300"}),
    combo("nolora", {"ALBION_V5_LORA": "none"}),
    combo("dur11", {"ALBION_V5_DURATION_SCALE": "1.1"}),
    combo("style_ja", style="style_ja"),
    combo("S_simple", text="ja_tagged_simple", lines="S"),
    combo("T_graded", text="ja_tagged_graded", lines="T"),
    # 67 收尾复核（新种子 47/48/49）用的叠加组合：两处改动（cfg_text 5 + 对应文本字段），
    # 「一次只改一处」自检对这两个单独放行（见 STACKED），别的组合照旧不许改两处。
    combo("text5_graded", {"ALBION_V5_CFG_TEXT": "5"}, text="ja_tagged_graded", lines="T"),
    combo("text5_simple", {"ALBION_V5_CFG_TEXT": "5"}, text="ja_tagged_simple", lines="S"),
]
COMBO_BY_ID = {c["id"]: c for c in COMBOS}
BASE_ID = "B0"
STACKED = {"text5_graded": {"text_field", "ALBION_V5_CFG_TEXT"},
           "text5_simple": {"text_field", "ALBION_V5_CFG_TEXT"}}

# 平手时「离 B0 最近」的先后（开跑前定好：先按任务书的「style_ja 优先」，再按参数改动幅度）
TIE_ORDER = ("style_ja", "dur11", "text4", "text5", "tag3", "tag7", "style3",
             "lora300", "nolora", "S_simple", "T_graded", BASE_ID)
TIE_TOL = 0.3                # 每句错字差不到 0.3 算平手
HARM_TOL = 0.3               # 全局参数害到别的组：比 B0 每句多 0.3 以上就不选
MAX_SIL_S = 1.2              # 转换组：整条里最长句内静音 > 1.2s 记「超线」
# 67 收尾改正：静音不再用「18 条里最长那条 > 1.2s 就淘汰整个组合」（连 B0 自己都过不了），
# 改成数「> 1.2s 的条数/总数」，转换组淘汰 = 比 B0 多出 2 条/18 条以上（即严格 > 2 条；
# B0 自己 1/18 ⇒ ≥4/18 才淘汰）。dur11 是 9/18，不选它的理由变成数字而不是一条绝对线。
SIL_EXCESS_LINES = 2
PREDICT_IDS = ("T03", "T04", "S06")
PREDICT_LIMIT_S = 15.0


def now():
    return datetime.datetime.now().strftime("%Y-%m-%d %H:%M:%S")


def load_lines():
    lines = json.loads(DATA.read_text(encoding="utf-8"))
    return lines, {l["id"]: l for l in lines}


# ---------------------------------------------------------------- 组合自检（不占显卡）

def combo_changes(c):
    """这个组合相对 B0 改了哪些量：返回 [(名字, 新值)]。"""
    out = []
    for key in sorted(BASE_ENV):
        want = BASE_ENV[key]
        got = c["env"].get(key, want)
        if got != want:
            out.append((key, got))
    if c["text"] != BASE_TEXT:
        out.append(("text_field", c["text"]))
    if c["style"] != BASE_STYLE:
        out.append(("style_field", c["style"]))
    return out


def check_combos(combos=COMBOS):
    """组合清单必须与任务书一致：14 个（12 个原组合 + 2 个复核用的叠加组合）、
    每个只改一处、S/T 专用组合只改文本字段（两个叠加组合单独放行：正好两处）。"""
    problems = []
    ids = [c["id"] for c in combos]
    if len(ids) != len(set(ids)):
        problems.append("组合 id 有重复")
    if len(combos) != 14:
        problems.append("组合数 %d != 14" % len(combos))
    for c in combos:
        changes = combo_changes(c)
        if c["id"] == BASE_ID:
            if changes:
                problems.append("B0 不许有改动：%s" % changes)
            continue
        if c["id"] in STACKED:
            if {k for k, _ in changes} != STACKED[c["id"]]:
                problems.append("%s 只许改 %s：%s"
                                % (c["id"], sorted(STACKED[c["id"]]), changes))
            continue
        if len(changes) != 1:
            problems.append("%s 改了 %d 处（规则是一次只改一处）：%s"
                            % (c["id"], len(changes), changes))
        if c["lines"] not in ("all",) + GROUPS:
            problems.append("%s lines=%r 非法" % (c["id"], c["lines"]))
        if c["id"] in ("S_simple", "T_graded"):
            if [k for k, _ in changes] != ["text_field"]:
                problems.append("%s 只许改文本字段：%s" % (c["id"], changes))
    return problems


def plan_samples(combos=COMBOS, lines=None, seeds=SEEDS):
    """展开要渲的样本：[(组合, 句, 种子)]，并核对条数（10×14×3 + 4×6×3 = 492）。"""
    if lines is None:
        lines, _ = load_lines()
    out = []
    for c in combos:
        use = lines if c["lines"] == "all" else [l for l in lines if l["group"] == GROUP_OF[c["lines"]]]
        for line in use:
            for seed in seeds:
                out.append((c, line, seed))
    return out


def check_plan(total=492):
    n = len(plan_samples())
    return [] if n == total else ["样本数 %d != %d" % (n, total)]


# ---------------------------------------------------------------- 判定规则（纯函数，自检可测）

PUNCT_RE = re.compile(r"[、。！？…!?,\.\s「」・]+")
G2P_SNIPPET = r'''
import json, sys
import pyopenjtalk
texts = json.load(sys.stdin)
out = {}
for t in texts:
    g = pyopenjtalk.g2p(t, kana=False).split()
    out[t] = [x.lower() for x in g if x not in ("pau", "sil")]
json.dump(out, sys.stdout)
'''


def kana_text(text):
    """标点统一成一个停顿（与主脑参考实现同一处替换；g2p 出来的 pau 反正会被丢掉）。"""
    return PUNCT_RE.sub("、", text or "")


def edit_distance(a, b):
    """音素序列的编辑距离（Levenshtein）。"""
    prev = list(range(len(b) + 1))
    for i, x in enumerate(a, 1):
        cur = [i]
        for j, y in enumerate(b, 1):
            cur.append(min(prev[j] + 1, cur[-1] + 1, prev[j - 1] + (x != y)))
        prev = cur
    return prev[-1]


def g2p_batch(texts):
    """用 GPT-sovits 的 python（只有它有 pyopenjtalk）一次子进程批量转音素：{统一标点后的文本: 音素}。

    不往任何 venv 装新包，所以只借它的解释器；输入输出都是 ASCII JSON，不受中文代码页影响。
    """
    norm = sorted({kana_text(t) for t in texts if t})
    if not norm:
        return {}
    if not G2P_PY.is_file():
        raise RuntimeError("找不到有 pyopenjtalk 的解释器：%s（可用 ALBION_G2P_PY 指定）" % G2P_PY)
    proc = subprocess.run([str(G2P_PY), "-c", G2P_SNIPPET],
                          input=json.dumps(norm, ensure_ascii=True),
                          capture_output=True, text=True, encoding="utf-8", timeout=900)
    if proc.returncode != 0:
        raise RuntimeError("g2p 子进程失败：%s" % (proc.stderr or "")[-400:])
    return json.loads(proc.stdout)


def phoneme_distances(pairs, phones=None):
    """pairs = [(参考台词, 听写)] → 每条的「音素编辑距离」；phones 可传入已算好的 g2p 表。"""
    if phones is None:
        phones = g2p_batch([t for p in pairs for t in p])
    return [edit_distance(phones.get(kana_text(a)) or [], phones.get(kana_text(b)) or [])
            for a, b in pairs]


def sentence_error(measured, phones, ref_text):
    """一条样音按音素算的错字数 = 参考台词的音素 vs 听写音素的编辑距离；没听写算 None。

    67 收尾改正：旧口径是「归一化后漏字 + 多字」，4–5 字/句几乎全是写法差异
    （体中/体じゅう、一桁/ひと桁、不甲斐/ふがい），平静组每个组合都是 2.50；转成音素后
    这些词距离是 0，才看得出真咬字。
    """
    asr = (measured.get("asr") or {}).get("asr")
    if not asr:
        return None
    return phoneme_distances([(ref_text, asr)], phones)[0]


def sample_passed(verdict):
    """67 的「过关」= 每段 F0 ≥ 260、≥2s 段相似度 ≥ 0.6、不念标签（错字数另行排名）。

    `v5_scene_ab.judge_verdict` 还会因为漏字/多字 > 2 判不过；67 的规则里错字数是排名用的，
    所以这里只把 F0/相似度/标签/切不出段这几类原因算失败。
    """
    why = [w for w in (verdict.get("why") or [])
           if not (w.startswith("漏字") or w.startswith("多字"))]
    return not why


def max_intra_silence(measured):
    """整条里最长的句内静音（秒）：相邻两段之间的静音；切不出两段就是 0。"""
    chunks = measured.get("chunks") or []
    gaps = [max(0.0, chunks[i + 1]["t0"] - chunks[i]["t1"]) for i in range(len(chunks) - 1)]
    return round(max(gaps), 2) if gaps else 0.0


def group_stats(rows):
    """一组样本的汇总：每句平均音素错、过关率、相似度中位、平均时长、静音超线条数。

    rows = [{"error","passed","sims","dur","max_sil"}…]
    `sil_over` / `sil_n` = 句内最长静音 > 1.2s 的条数 / 有静音数据的条数（转换组按这个比）。
    """
    errs = [r["error"] for r in rows if r.get("error") is not None]
    sims = [s for r in rows for s in (r.get("sims") or []) if s is not None]
    durs = [r["dur"] for r in rows if r.get("dur")]
    sils = [r["max_sil"] for r in rows if r.get("max_sil") is not None]
    n = len(rows)
    return {
        "n": n,
        "n_error": len(errs),
        "mean_error": round(sum(errs) / len(errs), 3) if errs else None,
        "pass_rate": round(sum(1 for r in rows if r["passed"]) / n, 3) if n else 0.0,
        "sim_median": round(sorted(sims)[len(sims) // 2], 3) if sims else None,
        "mean_dur": round(sum(durs) / len(durs), 2) if durs else None,
        "max_sil": round(max(sils), 2) if sils else 0.0,
        "sil_over": sum(1 for v in sils if v > MAX_SIL_S),
        "sil_n": len(sils),
    }


def per_line_error(rows):
    """每条台词的平均错字（同句 3 颗种子取平均）：{line_id: 错字数}。"""
    by = {}
    for r in rows:
        if r.get("error") is None:
            continue
        by.setdefault(r["line"], []).append(r["error"])
    return {k: round(sum(v) / len(v), 3) for k, v in by.items()}


def pick_whisper(candidates, stats, b0_stats):
    """轻声组选法：先过关率不低于 B0，再取每句错字最少；差 <0.3 算平手，按 TIE_ORDER 取。

    candidates = 组合 id 列表（含 B0）；stats = {组合: S 组的 group_stats}。
    返回 {"chosen","mean_error","tied","rejected"}。
    """
    rejected = {}
    usable = []
    for cid in candidates:
        st = stats.get(cid) or {}
        if st.get("mean_error") is None:
            rejected[cid] = "没有可用的错字数据"
            continue
        if st.get("pass_rate", 0) < b0_stats.get("pass_rate", 0):
            rejected[cid] = "过关率 %.3f < B0 %.3f" % (st["pass_rate"], b0_stats["pass_rate"])
            continue
        usable.append(cid)
    if not usable:
        return {"chosen": BASE_ID, "mean_error": b0_stats.get("mean_error"),
                "tied": [], "rejected": rejected}
    best = min(stats[c]["mean_error"] for c in usable)
    tied = [c for c in usable if stats[c]["mean_error"] - best < TIE_TOL]
    tied.sort(key=lambda c: TIE_ORDER.index(c) if c in TIE_ORDER else len(TIE_ORDER))
    return {"chosen": tied[0], "mean_error": stats[tied[0]]["mean_error"],
            "best_error": best, "tied": tied, "rejected": rejected}


def harms_others(cid, stats):
    """全局参数不能害别的句子：平静句或转换句的错字比 B0 每句多 0.3 以上就不选。"""
    why = []
    for grp in ("C", "T"):
        st, b0 = stats.get((cid, grp)) or {}, stats.get((BASE_ID, grp)) or {}
        if st.get("mean_error") is None or b0.get("mean_error") is None:
            continue
        if st["mean_error"] - b0["mean_error"] > HARM_TOL:
            why.append("%s 组每句多 %.2f 字" % (grp, st["mean_error"] - b0["mean_error"]))
    return why


def conversion_bad(cid, stats):
    """转换组只筛坏的：音素错比 B0 多 0.3 字以上、过关率变差、或静音超线条数远超 B0。

    静音不是「18 条里最长那条 > 1.2s 就淘汰整个组合」（那条连 B0 自己都过不了、把 dur11 和
    几乎所有组合一起扫掉），而是按条数和 B0 比：超线条数比 B0 多 2 条以上（严格 >2，B0 1/18
    ⇒ ≥4/18）才淘汰。没数据的组合（只跑复核种子的叠加组合）不算坏。
    """
    why = []
    st, b0 = stats.get((cid, "T")) or {}, stats.get((BASE_ID, "T")) or {}
    if not st:
        return why
    if st.get("mean_error") is not None and b0.get("mean_error") is not None:
        if st["mean_error"] - b0["mean_error"] > HARM_TOL:
            why.append("每句多 %.2f 字" % (st["mean_error"] - b0["mean_error"]))
    if st.get("pass_rate", 0) < b0.get("pass_rate", 0):
        why.append("过关率 %.3f < B0 %.3f" % (st.get("pass_rate", 0), b0.get("pass_rate", 0)))
    over, b0_over = st.get("sil_over"), b0.get("sil_over")
    if over is not None and b0_over is not None and over - b0_over > SIL_EXCESS_LINES:
        why.append("句内静音 > %.1fs 的 %d/%d 条，比 B0 %d/%d 多 %d 条（> %d 条就淘汰）"
                   % (MAX_SIL_S, over, st.get("sil_n", 0), b0_over, b0.get("sil_n", 0),
                      over - b0_over, SIL_EXCESS_LINES))
    return why


def review_decision(chosen_err, b0_err):
    """复核（新种子）：方向反过来（选中的比 B0 还差）就算没有改进，回到 B0。"""
    if chosen_err is None or b0_err is None:
        return {"keep": True, "why": "复核数据不全，沿用初选"}
    if chosen_err > b0_err:
        return {"keep": False, "why": "复核里选中的 %.2f 字 > B0 %.2f 字，方向反了"
                % (chosen_err, b0_err)}
    return {"keep": True, "why": "复核方向一致（选中 %.2f ≤ B0 %.2f）" % (chosen_err, b0_err)}


# ---------------------------------------------------------------- 渲染（v5 venv，占显卡）

def _cfg_for(combo_def):
    sys.path.insert(0, str(REPO / "tts" / "irodori"))
    import engine_v5 as E5
    env = dict(BASE_ENV, ALBION_IRODORI_V5=str(V5_ROOT))
    env.update(combo_def["env"])
    return E5.config(env)


def _write_jsonl(path, rows):
    with path.open("a", encoding="utf-8") as f:
        for row in rows:
            f.write(json.dumps(row, ensure_ascii=False) + "\n")


def _read_jsonl(path):
    if not path.is_file():
        return []
    out = []
    for line in path.read_text(encoding="utf-8").splitlines():
        if line.strip():
            try:
                out.append(json.loads(line))
            except json.JSONDecodeError:
                continue
    return out


def predict_durations(eng, lines_by_id):
    """渲染前先看 T03/T04/S06 的预测时长（超 15s 只记下来，不改台词）。"""
    import engine_v5 as E5
    rt = eng._load()             # 先让 engine_v5 把 v5 目录放上 sys.path 再 import 同名包
    from irodori_tts.inference_runtime import SamplingRequest
    cfg = _cfg_for(COMBO_BY_ID[BASE_ID])
    assets = E5.resolve_assets("albion", cfg, [], warn=lambda *_: None)
    out = {}
    for lid in PREDICT_IDS:
        line = lines_by_id[lid]
        kw = E5.request_kwargs(line["ja_plain"], line[BASE_TEXT], line[BASE_STYLE],
                               44, cfg, assets)
        try:
            out[lid] = round(float(rt.predict_seconds(SamplingRequest(**kw))), 2)
        except Exception as e:                        # noqa: BLE001 - 预测失败只记下来
            out[lid] = "失败 %s: %s" % (type(e).__name__, str(e)[:120])
    over = {k: v for k, v in out.items() if isinstance(v, (int, float)) and v > PREDICT_LIMIT_S}
    print("[predict]", json.dumps(out, ensure_ascii=False),
          "超 %.0fs：%s" % (PREDICT_LIMIT_S, json.dumps(over, ensure_ascii=False)), flush=True)
    return out


def run_render(args):
    sys.path.insert(0, str(REPO / "tts" / "irodori"))
    import engine_v5 as E5
    lines, by_id = load_lines()
    seeds = SEEDS if args.seeds == "main" else REVIEW_SEEDS
    combos = COMBOS
    if args.combos:
        want = [c.strip() for c in args.combos.split(",") if c.strip()]
        combos = [c for c in COMBOS if c["id"] in want]
        missing = [c for c in want if c not in {x["id"] for x in combos}]
        if missing:
            print("[render] 未知组合：%s" % ",".join(missing), file=sys.stderr)
            return 2
    problems = check_combos() + ([] if len(lines) == 14 else ["台词数 %d != 14" % len(lines)])
    if seeds == SEEDS and not args.combos:
        problems += check_plan()
    if problems:
        print("[render] 自检不过：%s" % "；".join(problems), file=sys.stderr)
        return 2
    OUT.mkdir(parents=True, exist_ok=True)
    wav_root = OUT / "wavs"
    os.environ["ALBION_IRODORI_V5"] = str(V5_ROOT)
    eng = E5.Engine(refs_for_ship=lambda ship: [], log=print)
    pred = predict_durations(eng, by_id) if seeds == SEEDS else \
        (json.loads((OUT / "render_meta.json").read_text(encoding="utf-8")).get("predict_seconds")
         if (OUT / "render_meta.json").is_file() else {})
    meta = {"at": now(), "python": sys.executable, "v5_root": str(V5_ROOT),
            "whisper": WHISPER, "seeds": list(SEEDS), "review_seeds": list(REVIEW_SEEDS),
            "predict_seconds": pred, "predict_limit_s": PREDICT_LIMIT_S,
            "predict_over_limit": {k: v for k, v in (pred or {}).items()
                                   if isinstance(v, (int, float)) and v > PREDICT_LIMIT_S}}
    (OUT / "render_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                          encoding="utf-8")
    done_path = OUT / "render.jsonl"
    done = {(r["combo"], r["id"], r["seed"]) for r in _read_jsonl(done_path)
            if r.get("wav")}
    todo = [(c, line, seed) for c, line, seed in plan_samples(combos, lines, seeds)
            if (c["id"], line["id"], seed) not in done]
    print("[render] 待渲 %d 条（已完成 %d；seeds=%s）" % (len(todo), len(done), seeds),
          flush=True)
    cfgs = {}
    t_all = time.time()
    for i, (c, line, seed) in enumerate(todo, 1):
        cfg = cfgs.get(c["id"]) or cfgs.setdefault(c["id"], _cfg_for(c))
        wav = wav_root / c["id"] / ("%s_s%d.wav" % (line["id"], seed))
        wav.parent.mkdir(parents=True, exist_ok=True)
        t0 = time.perf_counter()
        eng.run_infer(line["ja_plain"], line[c["style"]], "", str(wav), "albion", seed=seed,
                      text_tagged=line[c["text"]], cfg=cfg)
        wall = time.perf_counter() - t0
        try:
            import soundfile as sf
            dur = round(len(sf.read(str(wav))[0]) / float(sf.read(str(wav))[1]), 3)
        except Exception:                          # noqa: BLE001
            dur = None
        row = {"combo": c["id"], "id": line["id"], "seed": seed,
               "group": line["group"], "text_field": c["text"], "style_field": c["style"],
               "wav": str(wav.relative_to(OUT)), "wall_s": round(wall, 2), "dur_s": dur}
        _write_jsonl(done_path, [row])
        if i % 10 == 0 or i == len(todo):
            print("[render] %d/%d  %.1fs 累计 %.1f 分钟（%s %s s%d）"
                  % (i, len(todo), wall, (time.time() - t_all) / 60.0,
                     c["id"], line["id"], seed), flush=True)
    print("[render] 完成，用时 %.1f 分钟" % ((time.time() - t_all) / 60.0), flush=True)
    return 0


# ---------------------------------------------------------------- 判定（ear venv，不占显卡）

def load_scene_ab():
    """导入 v5_scene_ab / v5_ab_measure，并把参考音目录指到本机真实那份。

    两个模块的 `ROOT` 是按脚本位置往上三级算的；在独立工作树里跑到的是工作树根，那里没有
    不入库的 `tts/ref_audio/albion`（CAM++ 平均声纹会变成 0 条）。这里只补这一处路径。
    """
    sys.path.insert(0, str(EVAL_DIR))
    import v5_scene_ab as SS
    import v5_ab_measure as M
    ref = Path(os.environ.get("ALBION_REF_AUDIO") or r"D:\AI\Wife\tts\ref_audio") / "albion"
    if not SS.REF_DIR.is_dir() and ref.is_dir():
        SS.REF_DIR = ref
    if not M.REF_DIR.is_dir() and ref.is_dir():
        M.REF_DIR = ref
    if not (SS.REF_DIR / "004.wav").is_file():
        raise SystemExit("[ref] 参考音目录不对：%s（可用 ALBION_REF_AUDIO 指定）" % SS.REF_DIR)
    return SS


def _load_whisper(threads=WHISPER_THREADS):
    """faster-whisper large-v3（本地缓存）：能用显卡就用（float16），否则 cpu int8。

    ear 的 venv 里 ctranslate2 缺 `cublas64_12.dll`；本机 torch 的 CUDA 12 运行库里有，把它
    放进 PATH 就能用显卡（实测 1.2s/条 vs cpu 6s/条）。`ALBION_TUNE_WHISPER_DEVICE=cpu` 可强制
    CPU。全部组合同一套模型/设备/解码参数。
    """
    want = os.environ.get("ALBION_TUNE_WHISPER_DEVICE", "auto")
    ctype = os.environ.get("ALBION_TUNE_WHISPER_COMPUTE", "float16")
    if want in ("auto", "cuda"):
        for d in (r"D:\AI\Wife\tts\GPT-sovits\runtime\Lib\site-packages\torch\lib",
                  r"D:\AI\Wife\tts\irodori-v5\.venv\Lib\site-packages\torch\lib"):
            if os.path.isdir(d) and d not in os.environ.get("PATH", ""):
                os.environ["PATH"] = d + os.pathsep + os.environ.get("PATH", "")
    from faster_whisper import WhisperModel
    t0 = time.time()
    model, dev = None, ""
    if want in ("auto", "cuda"):
        try:
            model = WhisperModel(WHISPER, device="cuda", compute_type=ctype)
            dev = "cuda %s" % ctype
        except Exception as e:                     # noqa: BLE001 - 没显卡/缺库就回 CPU
            print("[judge] CUDA 听写不可用（%s），回 cpu int8" % str(e)[:150], flush=True)
            model = None
    if model is None:
        model = WhisperModel(WHISPER, device="cpu", compute_type="int8", cpu_threads=threads)
        dev = "cpu int8，%d 线程" % threads
    print("[judge] faster-whisper %s 就绪 %.1fs（%s）" % (WHISPER, time.time() - t0, dev),
          flush=True)
    return model, dev


def load_measured():
    """所有分片的测量结果合并（measured.json + measured_p*.json）。"""
    out = {}
    paths = sorted(OUT.glob("measured*.json"))
    for p in paths:
        try:
            data = json.loads(p.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        if isinstance(data, dict):
            out.update(data)
    return out


def run_judge(args):
    SS = load_scene_ab()
    lines, by_id = load_lines()
    measured_path = OUT / ("measured.json" if args.shards <= 1
                           else "measured_p%d.json" % args.shard)
    own = json.loads(measured_path.read_text(encoding="utf-8")) \
        if measured_path.is_file() else {}
    model = None
    t_all = time.time()
    idle_since = None
    while True:
        rows = _read_jsonl(OUT / "render.jsonl")
        seen = load_measured()
        todo = [(i, r) for i, r in enumerate(rows)
                if r["wav"] not in seen and r["wav"] not in own
                and (args.shards <= 1 or i % args.shards == args.shard)]
        print("[judge] 分片 %d/%d 待量 %d 条（已量 %d，已渲 %d）"
              % (args.shard, args.shards, len(todo), len(seen), len(rows)), flush=True)
        if not todo:
            if not args.expect or len(rows) >= args.expect:
                break
            idle_since = idle_since or time.time()
            if time.time() - idle_since > args.wait_max:
                print("[judge] 等渲染超时（%.0fs），先收工" % args.wait_max, flush=True)
                break
            time.sleep(20)
            continue
        idle_since = None
        if model is None:
            model, dev = _load_whisper(args.threads)
            meta = json.loads((OUT / "judge_meta.json").read_text(encoding="utf-8")) \
                if (OUT / "judge_meta.json").is_file() else {}
            meta.update({"at": now(), "whisper": WHISPER, "device": dev,
                         "cpu_threads": args.threads, "seeds": list(SEEDS),
                         "review_seeds": list(REVIEW_SEEDS)})
            (OUT / "judge_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                                 encoding="utf-8")
        for i, (_, row) in enumerate(todo, 1):
            line = by_id[row["id"]]
            wav = OUT / row["wav"]
            want_sim = line["id"] not in SS.SIM_SKIP_LINES
            try:
                got = SS.measure_wav(str(wav), line["ja_plain"], asr_model=model,
                                     want_sim=want_sim)
            except Exception as e:                 # noqa: BLE001 - 单条失败不打断整批
                got = {"wav": str(wav), "chunks": [],
                       "asr": {"error": "%s: %s" % (type(e).__name__, str(e)[:200])}}
            own[row["wav"]] = got
            if i % 10 == 0:
                measured_path.write_text(json.dumps(own, ensure_ascii=False),
                                         encoding="utf-8")
                print("[judge] %d/%d  累计 %.1f 分钟（%s %s）"
                      % (i, len(todo), (time.time() - t_all) / 60.0, row["combo"], row["id"]),
                      flush=True)
        measured_path.write_text(json.dumps(own, ensure_ascii=False), encoding="utf-8")
        if not args.expect:
            break
    SS.cleanup_temp_files()
    print("[judge] 分片 %d/%d 完成，用时 %.1f 分钟"
          % (args.shard, args.shards, (time.time() - t_all) / 60.0), flush=True)
    return 0


# ---------------------------------------------------------------- 汇总

def build_summary():
    SS = load_scene_ab()
    lines, by_id = load_lines()
    rows = _read_jsonl(OUT / "render.jsonl")
    measured = load_measured()
    samples = []
    for row in rows:
        meas = measured.get(row["wav"])
        if not meas:
            continue
        line = by_id[row["id"]]
        verdict = SS.judge_verdict(meas, line["id"], line["ja_plain"])
        samples.append({
            "combo": row["combo"], "line": line["id"], "group": GROUP_SHORT.get(line["group"], line["group"]),
            "seed": row["seed"], "phase": "review" if row["seed"] in REVIEW_SEEDS else "main",
            "wav": row["wav"], "dur": row.get("dur_s"),
            "wall": row.get("wall_s"),
            "error": None,
            "passed": sample_passed(verdict),
            "why": verdict.get("why") or [],
            "asr": (verdict.get("asr") or {}).get("asr"),
            "asr_error": (verdict.get("asr") or {}).get("error"),
            "sims": [c.get("sim") for c in verdict.get("chunks") or [] if "sim" in c],
            "max_sil": max_intra_silence(meas),
            "f0": [c.get("f0_median") for c in verdict.get("chunks") or []],
            "tags": bool([w for w in verdict.get("why") or [] if "标签" in w or "尖括号" in w]),
        })
    # 错字数：音素编辑距离（一次子进程批量 g2p，参考台词 vs 听写），没听写的留 None
    pairs = [(s, by_id[s["line"]]["ja_plain"], s["asr"]) for s in samples if s.get("asr")]
    phones = g2p_batch([t for _, ref, hyp in pairs for t in (ref, hyp)])
    for s, ref, hyp in pairs:
        s["error"] = phoneme_distances([(ref, hyp)], phones)[0]
    combos = [c["id"] for c in COMBOS if any(s["combo"] == c["id"] for s in samples)]
    main = [s for s in samples if s["phase"] == "main"]
    stats, per_line = {}, {}
    for cid in combos:
        for grp in GROUPS:
            sel = [s for s in main if s["combo"] == cid and s["group"] == grp]
            if sel:
                stats["%s|%s" % (cid, grp)] = group_stats(sel)
        sel = [s for s in main if s["combo"] == cid]
        per_line[cid] = per_line_error(sel)
    stats_map = {(k.split("|")[0], k.split("|")[1]): v for k, v in stats.items()}
    return {"samples": samples, "stats": stats, "per_line": per_line,
            "stats_map": stats_map, "lines": by_id, "combos": combos}


def _table(rows, headers):
    out = ["| " + " | ".join(headers) + " |",
           "|" + "|".join(["---"] * len(headers)) + "|"]
    for r in rows:
        out.append("| " + " | ".join(str(x) for x in r) + " |")
    return "\n".join(out)


def _fmt(v, nd=2):
    return "—" if v is None else ("%.*f" % (nd, v))


def run_report(args):
    summary = build_summary()
    stats_map, per_line, samples = summary["stats_map"], summary["per_line"], summary["samples"]
    combos = summary["combos"]
    if not samples:
        print("[report] 没有测量结果（先跑 --judge）", file=sys.stderr)
        return 2

    # ---- 转换组筛坏（先算：轻声组的候选要排除这里被淘汰的全局参数组合；只改文本的不受约束）
    conv = {}
    for cid in [c for c in combos if COMBO_BY_ID[c]["lines"] in ("all", "T") and c != BASE_ID]:
        why = conversion_bad(cid, stats_map)
        if why:
            conv[cid] = why
    excluded_global = sorted(c for c in conv if COMBO_BY_ID[c]["lines"] == "all")

    # ---- 轻声组选择
    whisper_ids = [c for c in combos
                   if COMBO_BY_ID[c]["lines"] in ("all", "S") and c not in conv]
    b0_s = stats_map.get((BASE_ID, "S")) or {}
    stats_s = {c: stats_map.get((c, "S")) for c in whisper_ids}
    whisper = pick_whisper(whisper_ids, {(c): v for c, v in stats_s.items() if v}, b0_s)
    whisper["excluded_global"] = excluded_global
    chosen = whisper["chosen"]
    harm = harms_others(chosen, stats_map) if chosen != BASE_ID else []
    if harm:
        whisper["fallback_b0"] = "选中的 %s 害了别的组：%s" % (chosen, "；".join(harm))
        chosen = BASE_ID

    # ---- 复核（若初选不是 B0 且已经渲了 47/48/49）
    review = None
    if chosen != BASE_ID:
        review = review_compare(chosen, samples, per_line, summary)
    final = chosen
    if review and review.get("decision") and not review["decision"]["keep"]:
        final = BASE_ID

    # ---- 写 summary.json + REPORT.md
    meta = json.loads((OUT / "render_meta.json").read_text(encoding="utf-8")) \
        if (OUT / "render_meta.json").is_file() else {}
    payload = {"generated_at": now(), "whisper": WHISPER, "meta": meta,
               "stats": {k: v for k, v in summary["stats"].items()},
               "per_line": per_line, "whisper_pick": whisper, "whisper_final": final,
               "conversion_bad": conv, "review": review}
    (OUT / "summary.json").write_text(json.dumps(payload, ensure_ascii=False, indent=1),
                                      encoding="utf-8")
    jmeta = json.loads((OUT / "judge_meta.json").read_text(encoding="utf-8")) if (OUT / "judge_meta.json").is_file() else {}
    md = render_report_md(summary, whisper, chosen, final, conv, review, meta,
                          jmeta.get("device") or "—")
    (OUT / "REPORT.md").write_text(md, encoding="utf-8")
    print(md)
    return 0


def review_compare(chosen, samples, per_line, summary):
    """复核：新种子 47/48/49 上 选中组合 vs B0 的 S 组每句音素错（没渲就返回 None）。"""
    by = {}
    for s in samples:
        if s.get("phase") == "review" and s["group"] == "S" and s["combo"] in (chosen, BASE_ID):
            by.setdefault(s["combo"], []).append(s["error"])
    if chosen not in by or BASE_ID not in by:
        return None
    err = {k: (round(sum(v) / len(v), 3) if v else None) for k, v in by.items()}
    return {"seeds": list(REVIEW_SEEDS), "mean_error": err,
            "n": {k: len(v) for k, v in by.items()},
            "decision": review_decision(err[chosen], err[BASE_ID])}


def render_report_md(summary, whisper, chosen, final, conv, review, meta, judge_dev="—"):
    stats_map, per_line, samples = summary["stats_map"], summary["per_line"], summary["samples"]
    combos = summary["combos"]
    L = []
    L.append("# v5 调参（67）：轻声咬字与情绪转换\n")
    L.append("- 生成：%s；听写：faster-whisper `%s`（%s，全部组合同一套解码参数）"
             % (now(), WHISPER, judge_dev))
    L.append("- 台词：`tests/tts/data/v5_tune_lines.json` 14 句（T01–T06 / S01–S06 / C01–C02）；"
             "种子 44/45/46；渲染走生产 `engine_v5`（模型只加载一次，组合只换配置）。")
    pred = meta.get("predict_seconds") or {}
    L.append("- 渲染前时长预测（B0）：%s%s"
             % (json.dumps(pred, ensure_ascii=False),
                ("；**超过 %.0fs 只记录、未改台词**" % PREDICT_LIMIT_S)
                if meta.get("predict_over_limit") else ""))
    L.append("- 过关 = 每段 F0 中位 ≥ %.0f Hz、≥2 s 段相似度 ≥ %.2f、不念出标签（耳语句 %s："
             "F0/相似度不套）；错字数 = **音素编辑距离**（`pyopenjtalk.g2p(kana=False)`，"
             "标点统一成停顿、去 pau/sil、小写；参考台词 vs 听写）。"
             % (260.0, 0.6, "/".join(("L10", "S02"))))
    L.append("")
    L.append("## 组合总表（每组各自统计；样本数写明）\n")
    headers = ["组合", "组", "n", "每句音素错", "过关率", "相似度中位", "平均时长 s",
               "最长静音 s", "静音>%.1fs 条数" % MAX_SIL_S]
    rows = []
    for cid in combos:
        for grp in GROUPS:
            st = stats_map.get((cid, grp))
            if not st:
                continue
            rows.append([cid, grp, st["n"], _fmt(st["mean_error"], 2), _fmt(st["pass_rate"], 3),
                         _fmt(st["sim_median"], 3), _fmt(st["mean_dur"], 2),
                         _fmt(st["max_sil"], 2),
                         "%d/%d" % (st.get("sil_over", 0), st.get("sil_n", 0))])
    L.append(_table(rows, headers))
    L.append("")
    L.append("## 轻声组（S01–S06）\n")
    L.append("- 全局参数在转换组被淘汰的（轻声组候选先排除这些）：%s"
             % (", ".join(whisper.get("excluded_global") or []) or "无"))
    L.append("- 候选：%s（B0 之后只改一处；另有 `ja_tagged_simple` 只改文本，不受全局淘汰约束）。" %
             ", ".join(whisper.get("tied") or []))
    L.append("- 选法：先过关率不低于 B0，再取每句音素错最少；差 < %.1f 字算平手，按预定的「离 B0 最近」"
             "顺序取。" % TIE_TOL)
    L.append("- **初选：%s**（每句音素错 %s）；平手集合：%s"
             % (chosen, _fmt(whisper.get("mean_error"), 2), ", ".join(whisper.get("tied") or [])))
    for cid, why in sorted((whisper.get("rejected") or {}).items()):
        L.append("  - %s 被排除：%s" % (cid, why))
    if whisper.get("fallback_b0"):
        L.append("- 初选被全局规则否掉：%s" % whisper["fallback_b0"])
    if review:
        L.append("- 复核（种子 %s）：选中 %s / B0 %s ⇒ **%s**"
                 % ("/".join(map(str, review["seeds"])),
                    _fmt(review["mean_error"].get(chosen)), _fmt(review["mean_error"].get(BASE_ID)),
                    "沿用" if review["decision"]["keep"] else "回到 B0"))
    else:
        L.append("- 复核：初选就是 B0（或复核数据还没渲），无需复核。")
    L.append("- **最终：%s**" % final)
    L.append("")
    L.append("## 转换组（T01–T06，只筛坏的）\n")
    if conv:
        for cid, why in sorted(conv.items()):
            L.append("- %s **筛掉**：%s" % (cid, "；".join(why)))
    else:
        L.append("- 没有组合被筛掉。")
    left = [c for c in combos if COMBO_BY_ID[c]["lines"] in ("all", "T") and c != BASE_ID and c not in conv]
    L.append("- 剩下（如实列出，听感由用户定）：%s" % (", ".join(left) or "无"))
    b0_t = stats_map.get((BASE_ID, "T")) or {}
    L.append("- 静音：按「> %.1fs 的条数」和 B0 比，比 B0 多 %d 条以上（B0 %d/%d ⇒ ≥%d/%d）才淘汰；"
             "旧口径是「18 条里最长那条超线就淘汰整个组合」，连 B0 自己都过不了。"
             % (MAX_SIL_S, SIL_EXCESS_LINES, b0_t.get("sil_over", 0), b0_t.get("sil_n", 0),
                b0_t.get("sil_over", 0) + SIL_EXCESS_LINES + 1, b0_t.get("sil_n", 0)))
    L.append("- 说明：音素编辑距离也会把「真念错/漏念」算进去；写法差异（体中/体じゅう、"
             "一桁/ひと桁、不甲斐/ふがい）转音素后距离是 0，旧口径里这些才是 4–5 字/句的来源。")
    L.append("")
    L.append("## 音素错最多的 5 条（B0 与最终组合）\n")
    for cid in [BASE_ID] + ([final] if final != BASE_ID else []):
        sel = [s for s in samples
               if s["combo"] == cid and s.get("phase") == "main" and s.get("error") is not None]
        sel.sort(key=lambda s: (-s["error"], s["line"], s["seed"]))
        L.append("### %s\n" % cid)
        L.append(_table([["%s s%d" % (s["line"], s["seed"]), s["error"], s["group"],
                          (s["asr"] or "").replace("|", "/")[:90],
                          (summary["lines"][s["line"]]["ja_plain"] or "").replace("|", "/")[:90]]
                         for s in sel[:5]],
                        ["句 种子", "音素错", "组", "听写", "台词"]))
        L.append("")
    return "\n".join(L)


# ---------------------------------------------------------------- 自检（不占显卡）

def run_selftest(args):
    problems = []
    problems += check_combos()
    problems += check_plan()
    # 能抓住错的组合：改两处
    bad = [combo("bad2", {"ALBION_V5_CFG_TEXT": "4", "ALBION_V5_CFG_TAG": "3"})]
    if not any("改了 2 处" in p for p in check_combos(bad)):
        problems.append("组合自检抓不住「一次改两处」")
    if not any("组合数" in p for p in check_combos(COMBOS[:5])):
        problems.append("组合自检抓不住「组合数不对」")
    # 叠加组合（text5_graded / text5_simple）：「一次只改一处」对它们单独放行，改错的那一处要抓住
    ok_stack = [combo("text5_simple", {"ALBION_V5_CFG_TEXT": "5"},
                      text="ja_tagged_simple", lines="S")]
    if [p for p in check_combos(ok_stack) if "组合数" not in p]:
        problems.append("叠加组合被「一次只改一处」误伤：%s" % check_combos(ok_stack))
    bad_stack = [combo("text5_simple", {"ALBION_V5_CFG_TAG": "5"},
                       text="ja_tagged_simple", lines="S")]
    if not any("只许改" in p for p in check_combos(bad_stack)):
        problems.append("叠加组合自检抓不住「改错了那一处」")
    if not any("改了 2 处" in p for p in check_combos(bad)):
        problems.append("组合自检抓不住「一次改两处」")

    # 规则：平手取离 B0 最近的（style_ja 优先）
    st = {
        "B0": {"mean_error": 2.0, "pass_rate": 0.9},
        "style_ja": {"mean_error": 1.9, "pass_rate": 0.95},
        "text4": {"mean_error": 1.95, "pass_rate": 0.92},
        "text5": {"mean_error": 1.0, "pass_rate": 0.92},
        "nolora": {"mean_error": 1.8, "pass_rate": 0.8},
    }
    got = pick_whisper(["B0", "style_ja", "text4", "text5", "nolora"], st, st["B0"])
    if got["chosen"] != "text5":
        problems.append("轻声选法：最少错字应选 text5，实得 %s" % got["chosen"])
    st2 = dict(st, text5=dict(st["text5"], mean_error=1.85))
    got2 = pick_whisper(["B0", "style_ja", "text4", "text5"], st2, st2["B0"])
    if got2["chosen"] != "style_ja":
        problems.append("轻声选法：平手应取 style_ja，实得 %s" % got2["chosen"])
    got3 = pick_whisper(["B0", "nolora"], st, st["B0"])
    if got3["chosen"] == "nolora":
        problems.append("轻声选法：过关率低于 B0 的组合不该被选")
    # 全局害别的组
    sm = {("B0", "C"): {"mean_error": 1.0}, ("B0", "T"): {"mean_error": 2.0},
          ("text5", "C"): {"mean_error": 1.4}, ("text5", "T"): {"mean_error": 2.0}}
    if not harms_others("text5", sm):
        problems.append("全局规则抓不住「平静句每句多 0.4 字」")
    if harms_others("style_ja", sm):
        problems.append("全局规则误判了没害别的组的组合")
    # 转换组筛坏（静音按条数比 B0：B0 1/18，多 2 条以内不筛，≥4/18 才筛）
    sm2 = {("B0", "T"): {"mean_error": 2.0, "pass_rate": 0.9, "sil_over": 1, "sil_n": 18,
                         "max_sil": 1.28},
           ("tag3", "T"): {"mean_error": 2.1, "pass_rate": 0.9, "sil_over": 3, "sil_n": 18,
                           "max_sil": 1.42},
           ("tag7", "T"): {"mean_error": 2.0, "pass_rate": 0.9, "sil_over": 4, "sil_n": 18,
                           "max_sil": 1.38},
           ("text5", "T"): {"mean_error": 2.0, "pass_rate": 0.8, "sil_over": 2, "sil_n": 18,
                            "max_sil": 1.38}}
    if conversion_bad("tag3", sm2):
        problems.append("转换组误筛：多 0.1 字、超线 3/18 对 B0 1/18（多 2 条）不该算坏")
    if not conversion_bad("tag7", sm2):
        problems.append("转换组抓不住「超线 4/18 对 B0 1/18（多 3 条）」")
    if not conversion_bad("text5", sm2):
        problems.append("转换组抓不住「过关率变差」")
    # 旧口径（18 条里最长那条超 1.2s 就淘汰整个组合）不许复活：B0 自己 max_sil=1.28 也不该被筛
    if conversion_bad(BASE_ID, sm2):
        problems.append("旧的绝对静音线复活了（B0 自己被自己筛掉）")
    # 没有数据的组合（只跑复核种子的叠加组合）不算坏
    if conversion_bad("text5_graded", sm2):
        problems.append("没数据的组合被当成坏的")

    # 音素编辑距离（67 收尾改正）：标点统一、去 pau/sil、小写、Levenshtein
    if kana_text("本当に、美味しい！") != "本当に、美味しい、":
        problems.append("标点没统一成停顿：%r" % kana_text("本当に、美味しい！"))
    if edit_distance([], []) != 0 or edit_distance(["a", "b"], ["a", "b"]) != 0:
        problems.append("音素编辑距离：相同序列不是 0")
    if edit_distance(["a", "b", "c"], ["a", "c"]) != 1:
        problems.append("音素编辑距离：删一个音素不是 1")
    stub = {"本当に、美味しい、": ["h", "o", "n", "t", "o", "o"],
            "ほんとうに、おいしい": ["h", "o", "n", "t", "o", "o"]}
    if phoneme_distances([("本当に、美味しい！", "ほんとうに、おいしい")], stub) != [0]:
        problems.append("音素编辑距离：同音写法不同不是 0")
    if sentence_error({"asr": {"asr": ""}}, stub, "本当に、美味しい！") is not None:
        problems.append("没有听写时应算 None")
    # 真调 pyopenjtalk（借 GPT-sovits 的解释器，只读、不装包）：写法不同→0、真念错→>0
    if G2P_PY.is_file():
        pairs = [("本当に美味しい", "ほんとうにおいしい"), ("泣かないって", "仲のいって")]
        got = phoneme_distances(pairs)
        if got[0] != 0:
            problems.append("音素距离把同音写法算成错字：%s" % got[0])
        if got[1] < 1:
            problems.append("音素距离没抓住真念错：%s" % got[1])
    else:
        problems.append("找不到 pyopenjtalk 的解释器：%s" % G2P_PY)
    # 复核方向
    if review_decision(2.0, 1.5)["keep"]:
        problems.append("复核规则：选中比 B0 差时应回到 B0")
    if not review_decision(1.4, 1.5)["keep"]:
        problems.append("复核规则：选中比 B0 好应沿用")
    # 复用 v5_scene_ab 的归一化（写法不同不算错字）
    sys.path.insert(0, str(EVAL_DIR))
    import v5_scene_ab as SS
    if SS.compare_spoken("本当においしい", "ほんとうにおいしい")["missing"] != 0:
        problems.append("归一化没有复用/生效（本当 vs ほんとう）")
    if problems:
        print("[selftest] 失败：\n- " + "\n- ".join(problems), file=sys.stderr)
        return 1
    print("[selftest] OK：组合 %d 个，样本 %d 条，规则用例全部抓住"
          % (len(COMBOS), len(plan_samples())))
    return 0


def main():
    global OUT
    ap = argparse.ArgumentParser()
    ap.add_argument("--render", action="store_true", help="v5 venv：渲 wav（断点续跑）")
    ap.add_argument("--judge", action="store_true", help="ear venv：large-v3 量 ASR/F0/相似度")
    ap.add_argument("--report", action="store_true", help="只读 measured.json 出 REPORT.md")
    ap.add_argument("--selftest", action="store_true", help="不占显卡的组合/规则自检")
    ap.add_argument("--seeds", choices=("main", "review"), default="main",
                    help="render：44/45/46（默认）或复核 47/48/49")
    ap.add_argument("--combos", default="", help="render：只渲这些组合（逗号分隔）")
    ap.add_argument("--expect", type=int, default=0,
                    help="judge：等渲染凑够这么多条再收工（可与渲染同时跑）")
    ap.add_argument("--wait-max", type=float, default=3600, help="judge 等渲染最多多少秒")
    ap.add_argument("--shards", type=int, default=1, help="judge：并行分片数（同一批 wav 分给几个进程）")
    ap.add_argument("--shard", type=int, default=0, help="judge：本进程是第几个分片（0 起）")
    ap.add_argument("--threads", type=int, default=WHISPER_THREADS,
                    help="judge：faster-whisper 的 cpu_threads")
    ap.add_argument("--out", default=str(OUT))
    args = ap.parse_args()
    OUT = Path(args.out)
    if args.selftest:
        return run_selftest(args)
    if args.render:
        return run_render(args)
    if args.judge:
        return run_judge(args)
    if args.report:
        return run_report(args)
    ap.print_help()
    return 0


if __name__ == "__main__":
    sys.exit(main())









