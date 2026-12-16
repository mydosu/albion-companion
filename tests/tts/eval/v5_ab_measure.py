# -*- coding: utf-8 -*-
"""v5 句内标签 A/B/C/D 样音的测量（2026-12-16）。

用 ear/ 的 venv 跑（funasr/faster-whisper/librosa 都在那里）：
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_ab_measure.py

读 tests/output/tts-v5-ab-20261216/ 里的 wav + probe.jsonl，写：
    metrics.json   每条样音的全部数字（声纹余弦 / F0 / 回读 / 分段 / 耗时）
    tables.md      直接贴进 REPORT.md 的表格

六类测量：
 1. 音色相似度：CAM++（funasr campplus_cn_common.bin）对「除参考音外的全部阿尔比恩原声」的
    平均声纹求余弦；原声自己留一法平均当上限。
 2. F0 中位（整句 + 分段），标出 < 200 Hz。
 3. 日语回读：faster-whisper（small，CPU int8）查漏字与标签英文有没有被念出来。
 4. 句内变化：第 2/3/4/5/8 句按转折点切前后两段，量 F0 中位、响度、语速、有声比例；
    比较 C 相对 B 在「转折前后的差」上变了多少。第 3 句另看耳语段有声比例。
 5. 单句合成耗时：v5（probe.elapsed_s，不含加载）对 v4.1（A 臂 HTTP 往返）。
 6. 显存峰值：render_meta.json 里 nvidia-smi 采样值。
"""
from __future__ import annotations

import argparse
import difflib
import glob
import json
import os
import re
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
TESTS = ROOT / "tests"
REF_DIR = ROOT / "tts" / "ref_audio" / "albion"
DEFAULT_DATA = TESTS / "tts" / "data" / "v5_ab_20261216.json"
DEFAULT_OUT = TESTS / "output" / "tts-v5-ab-20261216"

SCOPED_TAGS = ("soft", "whisper", "slow", "fast", "forceful", "emphasis", "stress")
_FREE_TAG = re.compile(r"\[[^\[\]]*\]")
_SCOPED_TAG = re.compile(r"</?(?:%s)>" % "|".join(SCOPED_TAGS))
_PUNCT = re.compile(r"[、。！？!?…‥・「」『』（）()\s,.\-–—~〜\"'“”‘’]")
_SR = 16000
_HOP = 160          # 10 ms 一帧
_CAM_BIN_GLOB = os.path.expanduser(
    "~/.cache/huggingface/hub/models--funasr--campplus/snapshots/*/campplus_cn_common.bin")


def strip_tags(t: str) -> str:
    return _SCOPED_TAG.sub("", _FREE_TAG.sub("", t))


def spoken_chars(t: str) -> str:
    return _PUNCT.sub("", strip_tags(t))


# ---------------------------------------------------------------- 声纹

def load_campplus():
    import torch
    from funasr.models.campplus.model import CAMPPlus
    bins = sorted(glob.glob(_CAM_BIN_GLOB))
    if not bins:
        raise SystemExit("找不到 CAM++ 权重（%s）" % _CAM_BIN_GLOB)
    model = CAMPPlus(feat_dim=80, embedding_size=192, growth_rate=32, bn_size=4,
                     init_channels=128, memory_efficient=True, output_level="segment")
    sd = torch.load(bins[0], map_location="cpu", weights_only=False)
    model.load_state_dict(sd, strict=True)
    model.eval()
    return model, bins[0]


def cam_embed(model, path):
    import torch
    import librosa
    from funasr.utils import fbank as Kaldi
    y, _ = librosa.load(str(path), sr=_SR, mono=True)
    y = np.asarray(y, dtype="float32")
    feat = Kaldi.fbank(torch.from_numpy(y).unsqueeze(0), num_mel_bins=80)
    feat = feat - feat.mean(dim=0, keepdim=True)
    with torch.no_grad():
        e = model.forward(feat.unsqueeze(0)).squeeze(0).cpu().numpy()
    return e / (np.linalg.norm(e) + 1e-9)


def cosine(a, b):
    return float(np.dot(a, b) / ((np.linalg.norm(a) + 1e-9) * (np.linalg.norm(b) + 1e-9)))


# ---------------------------------------------------------------- F0 / 响度 / 分段

def frame_features(path):
    import librosa
    y, sr = librosa.load(str(path), sr=_SR, mono=True)
    y = np.asarray(y, dtype="float32")
    f0, vflag, _ = librosa.pyin(y, fmin=60, fmax=800, sr=sr, frame_length=1024,
                                hop_length=_HOP)
    rms = librosa.feature.rms(y=y, frame_length=1024, hop_length=_HOP)[0]
    rms_db = 20.0 * np.log10(rms + 1e-9)
    n = min(len(f0), len(rms_db))
    return f0[:n], np.asarray(vflag[:n], dtype=bool), rms_db[:n], _HOP / float(sr), len(y) / float(sr)


def seg_stats(f0, vflag, rms_db, hop_s, i0, i1, chars, thr):
    i0, i1 = int(max(0, i0)), int(min(len(f0), i1))
    if i1 <= i0:
        return None
    f = f0[i0:i1]
    v = vflag[i0:i1]
    r = rms_db[i0:i1]
    voiced = v & (r > thr)
    speech = r > thr
    dur = (i1 - i0) * hop_s
    voiced_s = float(voiced.sum()) * hop_s
    out = {
        "t0": round(i0 * hop_s, 3), "t1": round(i1 * hop_s, 3), "dur": round(dur, 3),
        "f0_median": round(float(np.nanmedian(f[voiced])), 1) if voiced.any() else None,
        "rms_db": round(float(np.mean(r[speech])), 2) if speech.any() else None,
        "voiced_ratio": round(float(voiced.sum()) / max(1, int(speech.sum())), 3),
        "chars": chars,
        "rate_cps": round(chars / voiced_s, 2) if voiced_s > 0.05 else None,
    }
    return out


def find_split(f0, vflag, rms_db, hop_s, est, thr):
    """在 estimate 附近找最近的静音间隙（中点），把转折切在停顿上；找不到就用估计值。"""
    speech = rms_db > thr
    n = len(speech)
    lo = int(max(0, (est - 1.2) / hop_s))
    hi = int(min(n, (est + 1.2) / hop_s))
    best = None
    i = lo
    while i < hi:
        if not speech[i]:
            j = i
            while j < hi and not speech[j]:
                j += 1
            gap = (j - i) * hop_s
            if gap >= 0.08:
                mid = (i + j) / 2.0 * hop_s
                d = abs(mid - est)
                if best is None or d < best[0]:
                    best = (d, mid, gap)
            i = j
        else:
            i += 1
    if best is not None:
        return round(best[1], 3), "snapped(%.2fs gap)" % best[2]
    return round(est, 3), "estimated"


def analyze_file(path, text, sentence, tagged):
    f0, vflag, rms_db, hop_s, dur = frame_features(path)
    thr = float(np.max(rms_db) - 30.0)
    speech_idx = np.where((rms_db > thr) | vflag)[0]
    if len(speech_idx) == 0:
        return {"error": "no speech frames"}
    i_start, i_end = int(speech_idx[0]), int(speech_idx[-1]) + 1
    whole_chars = len(spoken_chars(text))
    res = {
        "dur": round(dur, 3),
        "f0_median": round(float(np.nanmedian(f0[vflag & (rms_db > thr)])), 1),
        "f0_p10": round(float(np.nanpercentile(f0[vflag & (rms_db > thr)], 10)), 1),
        "f0_p90": round(float(np.nanpercentile(f0[vflag & (rms_db > thr)], 90)), 1),
        "rms_db": round(float(np.mean(rms_db[rms_db > thr])), 2),
        "voiced_ratio": round(float((vflag & (rms_db > thr)).sum()) / max(1, int((rms_db > thr).sum())), 3),
        "speech_start": round(i_start * hop_s, 3), "speech_end": round(i_end * hop_s, 3),
        "chars": whole_chars,
    }
    res["male_drift"] = bool(res["f0_median"] < 200.0)

    turn = sentence.get("turn")
    if turn:
        key = "tagged_after" if tagged else "plain_after"
        anchor = strip_tags(turn[key])
        plain_text = strip_tags(text)
        pos = plain_text.find(anchor)
        if pos >= 0:
            chars_before = len(spoken_chars(plain_text[:pos]))
            ratio = chars_before / max(1, whole_chars)
            est = res["speech_start"] + ratio * (res["speech_end"] - res["speech_start"])
            t_split, how = find_split(f0, vflag, rms_db, hop_s, est, thr)
            k = int(round(t_split / hop_s))
            res["split"] = {"t": t_split, "how": how, "est": round(est, 3),
                            "chars_before": chars_before,
                            "chars_after": whole_chars - chars_before}
            res["before"] = seg_stats(f0, vflag, rms_db, hop_s, i_start, k,
                                      chars_before, thr)
            res["after"] = seg_stats(f0, vflag, rms_db, hop_s, k, i_end,
                                     whole_chars - chars_before, thr)
    return res


# ---------------------------------------------------------------- 回读

def norm_ja(t: str) -> str:
    return _PUNCT.sub("", t).replace("っ", "っ")


def asr_readback(model, path, plain):
    segs, _ = model.transcribe(str(path), language="ja", beam_size=1, vad_filter=False,
                               condition_on_previous_text=False)
    text = "".join(s.text for s in segs).strip()
    ref = norm_ja(plain)
    hyp = norm_ja(text)
    sm = difflib.SequenceMatcher(None, ref, hyp, autojunk=False)
    matched = sum(b.size for b in sm.get_matching_blocks())
    return {
        "asr": text,
        "asr_chars": len(hyp),
        "ref_chars": len(ref),
        "matched": int(matched),
        "missing": int(len(ref) - matched),
        "recall": round(matched / max(1, len(ref)), 3),
        "english": sorted(set(w.lower() for w in re.findall(r"[A-Za-z]{2,}", text))),
    }


# ---------------------------------------------------------------- 主流程

def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--whisper", default="small", help="faster-whisper 模型名或本地目录")
    ap.add_argument("--skip-asr", action="store_true")
    args = ap.parse_args()

    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    out_dir = Path(args.out)
    probes = [json.loads(l) for l in (out_dir / "probe.jsonl").read_text(encoding="utf-8").splitlines() if l.strip()]
    meta_path = out_dir / "render_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    sents = {s["id"]: s for s in data["sentences"]}
    ref_names = set(data["ref_wavs"])

    print("[measure] 加载 CAM++…", flush=True)
    cam, cam_bin = load_campplus()
    t0 = time.time()
    originals = {}
    for p in sorted(REF_DIR.glob("*.wav")):
        if p.name in ref_names:
            continue
        originals[p.name] = cam_embed(cam, p)
    print("[measure] 原声 %d 条 embedding 用时 %.1fs" % (len(originals), time.time() - t0), flush=True)
    names = list(originals)
    embs = np.stack([originals[n] for n in names])
    center = embs.mean(axis=0)
    center = center / (np.linalg.norm(center) + 1e-9)
    # 原声自己当上限：留一法，每条对「其余原声的平均」
    loo = []
    for i, n in enumerate(names):
        others = np.delete(embs, i, axis=0).mean(axis=0)
        loo.append(cosine(embs[i], others / (np.linalg.norm(others) + 1e-9)))
    ceiling = {"mean": round(float(np.mean(loo)), 4), "min": round(float(np.min(loo)), 4),
               "max": round(float(np.max(loo)), 4), "n": len(loo)}

    asr_model = None
    if not args.skip_asr:
        from faster_whisper import WhisperModel
        print("[measure] 加载 faster-whisper %s…" % args.whisper, flush=True)
        asr_model = WhisperModel(args.whisper, device="cpu", compute_type="int8", cpu_threads=8)

    rows = []
    for p in probes:
        if p.get("failed"):
            continue
        path = out_dir / p["file"]
        s = sents[p["sentence"]]
        tagged = p["arm"] in ("C", "D")
        text = s["tagged"] if tagged else s["plain"]
        row = {"file": p["file"], "arm": p["arm"], "sentence": p["sentence"],
               "seed": p["seed"], "tagged": tagged, "dur_probe": p.get("seconds"),
               "elapsed_s": p.get("elapsed_s"),
               "cfg_scale_speaker": p.get("cfg_scale_speaker"),
               "caption": p.get("caption")}
        e = cam_embed(cam, path)
        row["sim_to_originals_mean"] = round(cosine(e, center), 4)
        row.update(analyze_file(path, text, s, tagged))
        if asr_model is not None:
            row.update(asr_readback(asr_model, path, s["plain"]))
        rows.append(row)
        print("[measure] %-22s sim=%.3f f0=%s asr_missing=%s" % (
            p["file"], row["sim_to_originals_mean"], row.get("f0_median"),
            row.get("missing")), flush=True)

    metrics = {
        "out_dir": str(out_dir), "cam_bin": cam_bin,
        "ceiling_originals_loo": ceiling,
        "n_originals": len(names),
        "ref_wavs": data["ref_wavs"],
        "meta": meta,
        "rows": rows,
        "asr_model": None if args.skip_asr else args.whisper,
    }
    (out_dir / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=1),
                                          encoding="utf-8")
    (out_dir / "tables.md").write_text(build_tables(rows, ceiling, meta), encoding="utf-8")
    (out_dir / "index.html").write_text(build_index_html(rows, data), encoding="utf-8")
    print("\n[measure] 写好 %s、%s、%s" % (out_dir / "metrics.json", out_dir / "tables.md",
                                          out_dir / "index.html"))
    return 0


ARM_LABELS = {
    "A": "A · v4.1 生产（free caption，cfg 3.0）",
    "B": "B · v5 无标签（speaker cfg 5）",
    "C": "C · v5 带标签（speaker cfg 5）",
    "D": "D · v5 带标签（speaker cfg 3）",
}


def build_index_html(rows, data) -> str:
    """按句分组的本地试听页：一行一种臂，直接放播放器，标明臂与文本。"""
    by = {}
    for r in rows:
        by.setdefault((r["sentence"], r["arm"], r["seed"]), r)
    sents = {s["id"]: s for s in data["sentences"]}
    seeds = data["seeds"]
    out = ["""<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>Irodori v5 句内标签 A/B/C/D 对比样音</title>
<style>
body{font-family:-apple-system,"Yu Gothic UI","Microsoft YaHei",sans-serif;margin:24px;max-width:1100px;color:#1c1c1c}
h1{font-size:20px}h2{font-size:16px;margin-top:28px;border-top:1px solid #ddd;padding-top:14px}
table{border-collapse:collapse;width:100%}
td,th{vertical-align:top;padding:6px 8px;border-bottom:1px solid #eee;font-size:13px}
th{text-align:left;color:#555}
.arm{white-space:nowrap;font-weight:600}
.text{line-height:1.5}
.plain{color:#555}.tag{color:#b84a00}
audio{width:240px;height:32px}
td.seed{border-left:1px solid #eee}
.meta{color:#666;font-size:12px}
</style></head><body>
<h1>Irodori-TTS v5 句内标签 A/B/C/D 对比样音（2026-12-16）</h1>
<p class="meta">8 句 × 4 臂 × 2 seed（11、22）= 64 条。同 seed 在 B/C/D 间一致。
A = 生产 v4.1（:9889，free caption + cfg 3.0，无标签文本）；B = v5 无标签；C = v5 带标签（cfg-scale-speaker 5）；D = v5 带标签（cfg-scale-speaker 3）。
v5 其余参数默认（40 步、independent），参考音 6 条阿尔比恩原声（<code>--ref-wavs</code>）。</p>
"""]
    for sid in sorted(sents):
        s = sents[sid]
        out.append("<h2>第 %d 句 · 场景 %s</h2>" % (sid, s["scene"]))
        out.append("<p class=\"text\"><b>无标签：</b><span class=\"plain\">%s</span><br>"
                   "<b>带标签：</b><span class=\"tag\">%s</span></p>"
                   % (html_escape(s["plain"]), html_escape(s["tagged"])))
        out.append("<table><tr><th>臂</th>%s</tr>" % "".join(
            "<th>seed %d</th>" % sd for sd in seeds))
        for arm in ("A", "B", "C", "D"):
            cells = []
            for sd in seeds:
                r = by.get((sid, arm, sd))
                if not r:
                    cells.append('<td class="seed">—</td>')
                    continue
                cells.append(
                    '<td class="seed"><audio controls preload="none" src="%s"></audio>'
                    '<div class="meta">%ss · F0 %s Hz · 似度 %.3f%s</div></td>' % (
                        r["file"], r.get("dur"), r.get("f0_median"),
                        r["sim_to_originals_mean"],
                        " · 漏字 %s" % r.get("missing") if r.get("missing") else ""))
            out.append('<tr><td class="arm">%s</td>%s</tr>' % (ARM_LABELS[arm], "".join(cells)))
        out.append("</table>")
    out.append("</body></html>\n")
    return "\n".join(out)


def html_escape(t: str) -> str:
    return (t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;"))


def build_tables(rows, ceiling, meta) -> str:
    arms = ["A", "B", "C", "D"]
    by = {(r["arm"], r["sentence"], r["seed"]): r for r in rows}
    L = []
    A = L.append
    A("## 1. 音色相似度（CAM++ 余弦，对「除参考音外的 81 条原声」平均声纹）\n")
    A("原声自己（留一法）上限：mean %.4f（min %.4f / max %.4f，n=%d）\n"
      % (ceiling["mean"], ceiling["min"], ceiling["max"], ceiling["n"]))
    A("| 臂 | n | mean | min | max |")
    A("| --- | --- | --- | --- | --- |")
    for arm in arms:
        v = [r["sim_to_originals_mean"] for r in rows if r["arm"] == arm]
        if v:
            A("| %s | %d | %.4f | %.4f | %.4f |" % (arm, len(v), np.mean(v), np.min(v), np.max(v)))
    A("")
    A("## 2. F0 中位（< 200 Hz = 男声漂移）\n")
    A("| 臂 | n | F0 中位均值 | min | max | <200 Hz 条数 |")
    A("| --- | --- | --- | --- | --- | --- |")
    for arm in arms:
        v = [r["f0_median"] for r in rows if r["arm"] == arm and r.get("f0_median")]
        if v:
            low = sum(1 for x in v if x < 200)
            A("| %s | %d | %.1f | %.1f | %.1f | %d |" % (arm, len(v), np.mean(v), np.min(v), np.max(v), low))
    A("")
    A("低过 200 Hz 的文件：" + (", ".join("%s(%.1f)" % (r["file"], r["f0_median"])
                                    for r in rows if r.get("f0_median", 999) < 200) or "无") + "\n")
    A("## 3. 日语回读（faster-whisper，查漏字与标签英文）\n")
    A("| 臂 | n | 漏字均值 | 漏字最多 | recall 均值 | 出现英文词的文件 |")
    A("| --- | --- | --- | --- | --- | --- |")
    for arm in arms:
        rs = [r for r in rows if r["arm"] == arm and "missing" in r]
        if rs:
            eng = [r["file"] for r in rs if r.get("english")]
            A("| %s | %d | %.1f | %d（%s） | %.3f | %s |" % (
                arm, len(rs), np.mean([r["missing"] for r in rs]),
                max(r["missing"] for r in rs),
                max(rs, key=lambda r: r["missing"])["file"],
                np.mean([r["recall"] for r in rs]),
                ", ".join(eng) if eng else "无"))
    A("")
    A("## 4. 句内变化（转折前后）\n")
    A("Δ = 后半段 − 前半段；「C−B」= C 的 Δ 减去 B 的 Δ（同 seed 成对）。\n")
    for feat, unit in (("f0_median", "Hz"), ("rms_db", "dB"), ("rate_cps", "字/有声秒"),
                       ("voiced_ratio", "比例")):
        A("### %s（%s）\n" % (feat, unit))
        A("| 句 | seed | B 前 | B 后 | B Δ | C 前 | C 后 | C Δ | C−B |")
        A("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
        for sid in (2, 3, 4, 5, 8):
            for seed in (11, 22):
                parts = []
                for arm in ("B", "C"):
                    r = by.get((arm, sid, seed))
                    if r and r.get("before") and r.get("after"):
                        a = r["before"].get(feat)
                        b = r["after"].get(feat)
                        parts.append((a, b, None if (a is None or b is None) else b - a))
                    else:
                        parts.append((None, None, None))
                diff = None
                if parts[0][2] is not None and parts[1][2] is not None:
                    diff = parts[1][2] - parts[0][2]
                def f(x):
                    return "—" if x is None else ("%.1f" % x if feat == "f0_median" else "%.3f" % x if feat == "voiced_ratio" else "%.2f" % x)
                A("| %d | %d | %s | %s | %s | %s | %s | %s | %s |" % (
                    sid, seed, f(parts[0][0]), f(parts[0][1]), f(parts[0][2]),
                    f(parts[1][0]), f(parts[1][1]), f(parts[1][2]), f(diff)))
        A("")
    A("### 第 3 句耳语段（后半段）有声比例\n")
    A("| seed | B 后半 voiced_ratio | C 后半 voiced_ratio | C−B | B 后半 rms | C 后半 rms |")
    A("| --- | --- | --- | --- | --- | --- |")
    for seed in (11, 22):
        b = by.get(("B", 3, seed), {})
        c = by.get(("C", 3, seed), {})
        bv = (b.get("after") or {}).get("voiced_ratio")
        cv = (c.get("after") or {}).get("voiced_ratio")
        A("| %d | %s | %s | %s | %s | %s |" % (
            seed, bv, cv, "—" if (bv is None or cv is None) else "%.3f" % (cv - bv),
            (b.get("after") or {}).get("rms_db"), (c.get("after") or {}).get("rms_db")))
    A("")
    A("## 5. 单句合成耗时与显存\n")
    A("| 臂 | n | 中位 s | 均值 s | 最小 s | 最大 s |")
    A("| --- | --- | --- | --- | --- | --- |")
    for arm in arms:
        v = [r["elapsed_s"] for r in rows if r["arm"] == arm and r.get("elapsed_s")]
        if v:
            A("| %s | %d | %.2f | %.2f | %.2f | %.2f |" % (
                arm, len(v), np.median(v), np.mean(v), np.min(v), np.max(v)))
    A("")
    A("显存（nvidia-smi 整卡 used 峰值）：v5 %s MB，A 臂 %s MB；v5 加载耗时 %s s。\n" % (
        meta.get("v5_gpu_peak_smi_mb"), meta.get("a_gpu_peak_smi_mb"),
        meta.get("v5_load_seconds")))
    A("## 6. 每条样音明细\n")
    A("| 文件 | 臂 | 句 | seed | 时长 s | F0 中位 | sim | 漏字 | 英文 | 耗时 s |")
    A("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in sorted(rows, key=lambda x: (x["sentence"], x["arm"], x["seed"])):
        A("| %s | %s | %d | %d | %s | %s | %.3f | %s | %s | %s |" % (
            r["file"], r["arm"], r["sentence"], r["seed"], r.get("dur"),
            r.get("f0_median"), r["sim_to_originals_mean"], r.get("missing", "—"),
            ",".join(r.get("english", [])) or "—", r.get("elapsed_s")))
    return "\n".join(L) + "\n"


if __name__ == "__main__":
    raise SystemExit(main())
