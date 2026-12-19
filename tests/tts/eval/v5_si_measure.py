# -*- coding: utf-8 -*-
"""音色嵌入（Speaker Inversion）挑点的测量（2026-12-16，任务 #53）。

用 ear/ 的 venv 跑（funasr / faster-whisper / librosa 在那里）：
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_si_measure.py

读 tests/output/tts-v5-si-20261216/ 的 wav + probe.jsonl，写 metrics.json、tables.md、
index.html。测量函数全部复用 v5_ab_measure.py（CAM++ 声纹、F0/分段帧特征、faster-whisper
回读），只新增两件本任务要的：
  - 音色相似度除了对「排除 6 条参考音 + 5 条验证音频后的原声平均」，还单独对 5 条验证
    音频（002/024/037/039/070，训练没见过）的平均声纹算一次；后者是主指标。
  - 男声漂移按段判：整句切成约 1.5 秒的小段，任何一段的 F0 中位 < 200 Hz 就记下来。
"""
from __future__ import annotations

import argparse
import json
import re
import sys
import time
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
TESTS = ROOT / "tests"
REF_DIR = ROOT / "tts" / "ref_audio" / "albion"
EVAL_DIR = HERE.parent
DEFAULT_DATA = TESTS / "tts" / "data" / "v5_ab_20261216.json"
DEFAULT_OUT = TESTS / "output" / "tts-v5-lora-20261216"

sys.path.insert(0, str(EVAL_DIR))
import v5_ab_measure as AB  # noqa: E402  复用测量函数

SEG_SECONDS = 1.5          # 漂移判定的分段长度
DRIFT_HZ = 200.0           # #58 的口径
PROD_DRIFT_HZ = 260.0      # 生产线的口径（#53 主脑更正后新增）
SEG_MIN_VOICED_S = 0.2     # 一段里至少要有这么多有声帧才判
SIM_FLOOR = 0.6            # 单条相似度淘汰线（#63 定的）


def segment_drift(path: Path, seg_seconds: float = SEG_SECONDS) -> dict:
    """整句之外按段看 F0：每段 F0 中位、最低段，以及 < 200 Hz / < 260 Hz 的段。"""
    f0, vflag, rms_db, hop_s, dur = AB.frame_features(path)
    thr = float(np.max(rms_db) - 30.0)
    voiced = vflag & (rms_db > thr)
    n = len(f0)
    seg = max(1, int(round(seg_seconds / hop_s)))
    min_voiced = max(1, int(round(SEG_MIN_VOICED_S / hop_s)))
    segs, low, low_prod = [], [], []
    for i0 in range(0, n, seg):
        i1 = min(n, i0 + seg)
        v = voiced[i0:i1]
        if int(v.sum()) < min_voiced:
            continue
        med = float(np.nanmedian(f0[i0:i1][v]))
        item = {"t0": round(i0 * hop_s, 2), "t1": round(i1 * hop_s, 2),
                "f0": round(med, 1), "voiced_s": round(float(v.sum()) * hop_s, 2)}
        segs.append(item)
        if med < DRIFT_HZ:
            low.append(item)
        if med < PROD_DRIFT_HZ:
            low_prod.append(item)
    return {
        "seg_seconds": seg_seconds,
        "n_segments": len(segs),
        "min_seg_f0": min((s["f0"] for s in segs), default=None),
        "min_seg_at": min(segs, key=lambda s: s["f0"])["t0"] if segs else None,
        "drift_segments": low,
        "drift_count": len(low),
        "drift_segments_260": low_prod,
        "drift_count_260": len(low_prod),
        "segments": segs,
    }


def centroids(cam, ref_names, valid_names, ref_dir: Path = REF_DIR,
              train_names=None) -> dict:
    """训练原声平均（排除参考音与验证音频）、验证音频平均，以及两者的留一法上限。"""
    ref_dir = Path(ref_dir)
    excluded = set(ref_names) | set(valid_names)
    valid_files = [ref_dir / name for name in valid_names]
    if train_names is not None:
        train_files = [ref_dir / name for name in train_names]
    else:
        train_files = []
        for p in sorted(ref_dir.glob("*.wav")):
            if p.name in valid_names:
                continue
            if p.name not in excluded:
                train_files.append(p)
    emb = {}
    for p in train_files + valid_files:
        emb[p.name] = AB.cam_embed(cam, p)

    def unit(v):
        return v / (np.linalg.norm(v) + 1e-9)

    train_mat = np.stack([emb[p.name] for p in train_files])
    valid_mat = np.stack([emb[p.name] for p in valid_files])
    center_train = unit(train_mat.mean(axis=0))
    center_valid = unit(valid_mat.mean(axis=0))
    # 上限：验证音频每条对「其余验证音频」的留一法相似度
    loo_valid = [
        AB.cosine(unit(valid_mat[i]), unit(np.delete(valid_mat, i, axis=0).mean(axis=0)))
        for i in range(len(valid_files))
    ]
    loo_train = [
        AB.cosine(unit(train_mat[i]), unit(np.delete(train_mat, i, axis=0).mean(axis=0)))
        for i in range(len(train_files))
    ]
    return {
        "center_train": center_train,
        "center_valid": center_valid,
        "n_train": len(train_files),
        "n_valid": len(valid_files),
        "valid_names": [p.name for p in valid_files],
        "ceiling_valid_loo": {
            "mean": round(float(np.mean(loo_valid)), 4),
            "min": round(float(np.min(loo_valid)), 4),
            "max": round(float(np.max(loo_valid)), 4),
        },
        "ceiling_train_loo": {
            "mean": round(float(np.mean(loo_train)), 4),
            "min": round(float(np.min(loo_train)), 4),
            "max": round(float(np.max(loo_train)), 4),
        },
        # 两个平均声纹互相有多像：给 sim 两列做参照
        "train_vs_valid_centroid": round(AB.cosine(center_train, center_valid), 4),
    }


def _split_csv(value) -> list[str]:
    return [x.strip() for x in str(value or "").split(",") if x.strip()]


def load_probes(out_dir: Path, reuse_dirs, reuse_conds) -> list[dict]:
    """本次渲染的 probe + 复用目录里指定条件的 probe。

    复用的行带 `_dir`：wav 在那一轮的目录里，不重渲也不拷（index.html 用相对路径指过去）。
    """
    probes = []
    for line in (out_dir / "probe.jsonl").read_text(encoding="utf-8").splitlines():
        if not line.strip():
            continue
        row = json.loads(line)
        if not row.get("failed"):
            probes.append(dict(row, _dir=str(out_dir)))
    for extra in reuse_dirs:
        extra = Path(extra)
        if not (extra / "probe.jsonl").is_file():
            raise SystemExit("复用目录没有 probe.jsonl：%s" % extra)
        for line in (extra / "probe.jsonl").read_text(encoding="utf-8").splitlines():
            if not line.strip():
                continue
            row = json.loads(line)
            if row.get("cond") in reuse_conds and not row.get("failed"):
                probes.append(dict(row, _dir=str(extra)))
    return probes


def measure(args) -> int:
    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    out_dir = Path(args.out)
    reuse_conds = {c.strip() for c in str(args.reuse_conds).split(",") if c.strip()}
    probes = load_probes(out_dir, args.reuse_dir, reuse_conds)
    sents = {s["id"]: s for s in data["sentences"]}

    print("[si-measure] 加载 CAM++…", flush=True)
    cam, cam_bin = AB.load_campplus()
    t0 = time.time()
    ref_dir = Path(args.ref_dir or REF_DIR)
    ref_names = _split_csv(args.ref_wavs) or data["ref_wavs"]
    valid_names = _split_csv(args.valid_wavs) or data["ref_excluded_valid"]
    train_names = _split_csv(args.train_wavs) or None
    data = dict(data, ref_wavs=ref_names, ref_excluded_valid=valid_names)
    cents = centroids(cam, ref_names, valid_names, ref_dir=ref_dir,
                      train_names=train_names)
    center_train, center_valid = cents.pop("center_train"), cents.pop("center_valid")
    print("[si-measure] 原声 %d 训练 / %d 验证，用时 %.1fs" % (
        cents["n_train"], cents["n_valid"], time.time() - t0), flush=True)

    asr = None
    if not args.skip_asr:
        from faster_whisper import WhisperModel
        print("[si-measure] 加载 faster-whisper %s…" % args.whisper, flush=True)
        asr = WhisperModel(args.whisper, device="cpu", compute_type="int8", cpu_threads=8)

    rows = []
    for p in probes:
        if p.get("failed"):
            continue
        path = Path(p.get("_dir", str(out_dir))) / p["file"]
        s = sents[p["sentence"]]
        e = AB.cam_embed(cam, path)
        row = {
            "file": p["file"], "cond": p["cond"], "sentence": p["sentence"],
            "seed": p["seed"], "dur": None, "elapsed_s": p.get("elapsed_s"),
            "dir": p.get("_dir", str(out_dir)),
            "sim_valid": round(AB.cosine(e, center_valid), 4),
            "sim_train": round(AB.cosine(e, center_train), 4),
        }
        f0, vflag, rms_db, hop_s, dur = AB.frame_features(path)
        thr = float(np.max(rms_db) - 30.0)
        voiced = vflag & (rms_db > thr)
        row["dur"] = round(dur, 3)
        row["f0_median"] = round(float(np.nanmedian(f0[voiced])), 1) if voiced.any() else None
        row["whole_male_drift"] = bool(row["f0_median"] is not None
                                       and row["f0_median"] < DRIFT_HZ)
        seg = segment_drift(path)
        row["seg"] = seg
        if asr is not None:
            row.update(AB.asr_readback(asr, path, s["plain"]))
        rows.append(row)
        print("[si-measure] %-24s sim_val=%.3f sim_train=%.3f f0=%s 段漂移=%d 漏字=%s" % (
            row["file"], row["sim_valid"], row["sim_train"], row["f0_median"],
            seg["drift_count"], row.get("missing")), flush=True)

    # 时长与对照的比值（同句同 seed 成对）
    ctrl = {(r["sentence"], r["seed"]): r for r in rows if r["cond"] == "ctrl"}
    for r in rows:
        c = ctrl.get((r["sentence"], r["seed"]))
        if c and c.get("dur"):
            r["dur_ratio_vs_ctrl"] = round(r["dur"] / c["dur"], 3)

    conds = sorted({r["cond"] for r in rows}, key=lambda c: (c != "ctrl", c))
    bias_path = out_dir / "duration_bias.json"
    bias = (json.loads(bias_path.read_text(encoding="utf-8"))
            if bias_path.is_file() else None)
    metrics = {
        "out_dir": str(out_dir), "cam_bin": cam_bin, **cents,
        "ref_dir": str(ref_dir),
        "ref_wavs": ref_names, "seeds": sorted({r["seed"] for r in rows}),
        "reuse_dirs": [str(Path(d)) for d in args.reuse_dir],
        "reuse_conds": sorted(reuse_conds),
        "conditions": conds, "rows": rows,
        "aggregate": aggregate(rows, conds),
        "duration_bias": (bias or {}).get("conditions"),
        "asr_model": None if args.skip_asr else args.whisper,
    }
    (out_dir / "metrics.json").write_text(json.dumps(metrics, ensure_ascii=False, indent=1),
                                          encoding="utf-8")
    (out_dir / "tables.md").write_text(build_tables(metrics), encoding="utf-8")
    (out_dir / "index.html").write_text(build_index_html(rows, data, conds, out_dir),
                                        encoding="utf-8")
    print("\n[si-measure] 写好 metrics.json / tables.md / index.html → %s" % out_dir)
    return 0


def aggregate(rows, conds) -> dict:
    out = {}
    for c in conds:
        rs = [r for r in rows if r["cond"] == c]
        if not rs:
            continue
        rs_asr = [r for r in rs if "missing" in r]
        ratios = [r["dur_ratio_vs_ctrl"] for r in rs if "dur_ratio_vs_ctrl" in r]
        drift_files = [r["file"] for r in rs if r["seg"]["drift_count"] > 0]
        drift_files_260 = [r["file"] for r in rs if r["seg"]["drift_count_260"] > 0]
        out[c] = {
            "n": len(rs),
            "sim_valid_mean": round(float(np.mean([r["sim_valid"] for r in rs])), 4),
            "sim_valid_min": round(float(np.min([r["sim_valid"] for r in rs])), 4),
            "sim_valid_max": round(float(np.max([r["sim_valid"] for r in rs])), 4),
            "sim_train_mean": round(float(np.mean([r["sim_train"] for r in rs])), 4),
            "f0_median_mean": round(float(np.mean([r["f0_median"] for r in rs
                                                   if r["f0_median"]])), 1),
            "f0_median_min": round(float(np.min([r["f0_median"] for r in rs
                                                 if r["f0_median"]])), 1),
            "whole_male_drift_files": sum(1 for r in rs if r.get("whole_male_drift")),
            "seg_drift_files": len(drift_files),
            "seg_drift_segments": sum(r["seg"]["drift_count"] for r in rs),
            "seg_drift_file_list": drift_files,
            "seg_drift_260_files": len(drift_files_260),
            "seg_drift_260_segments": sum(r["seg"]["drift_count_260"] for r in rs),
            "seg_drift_260_file_list": drift_files_260,
            "sim_below_floor": sum(1 for r in rs if r["sim_valid"] < SIM_FLOOR),
            "sim_below_floor_files": [r["file"] for r in rs if r["sim_valid"] < SIM_FLOOR],
            "asr_missing_mean": (round(float(np.mean([r["missing"] for r in rs_asr])), 2)
                                 if rs_asr else None),
            "asr_missing_max": max((r["missing"] for r in rs_asr), default=None),
            "asr_recall_mean": (round(float(np.mean([r["recall"] for r in rs_asr])), 3)
                                if rs_asr else None),
            "asr_english_files": [r["file"] for r in rs_asr if r.get("english")],
            "dur_ratio_mean": round(float(np.mean(ratios)), 3) if ratios else None,
            "dur_ratio_min": round(float(np.min(ratios)), 3) if ratios else None,
            "dur_ratio_max": round(float(np.max(ratios)), 3) if ratios else None,
            "elapsed_s_mean": (round(float(np.mean([r["elapsed_s"] for r in rs
                                                    if r.get("elapsed_s")])), 2)
                               if any(r.get("elapsed_s") for r in rs) else None),
        }
    return out


def build_tables(m: dict) -> str:
    agg = m["aggregate"]
    conds = [c for c in m["conditions"] if c in agg]
    L = []
    A = L.append
    A("## 1. 音色相似度（CAM++ 余弦）\n")
    A("- 原声上限（留一法）：验证 5 条 mean %.4f（%.4f–%.4f）；训练 %d 条 mean %.4f"
      % (m["ceiling_valid_loo"]["mean"], m["ceiling_valid_loo"]["min"],
         m["ceiling_valid_loo"]["max"], m["n_train"], m["ceiling_train_loo"]["mean"]))
    A("- 训练原声平均声纹 vs 验证平均声纹本身：%.4f" % m["train_vs_valid_centroid"])
    A("- `sim_valid` 主指标（对 5 条验证音频 002/024/037/039/070 的平均声纹，训练没见过）\n")
    A("| 条件 | n | sim_valid mean | min | max | sim_train mean |")
    A("| --- | --- | --- | --- | --- | --- |")
    for c in conds:
        a = agg[c]
        A("| %s | %d | %.4f | %.4f | %.4f | %.4f |" % (
            c, a["n"], a["sim_valid_mean"], a["sim_valid_min"], a["sim_valid_max"],
            a["sim_train_mean"]))
    A("")
    A("## 2. 男声漂移（按 1.5 秒小段判；两条线：200 Hz 是 #58 的口径，260 Hz 是生产线口径）\n")
    A("| 条件 | 整句 <200 Hz 条 | <200 段条数 | <200 段总数 | <260 段条数 | <260 段总数 | F0 中位均值 |")
    A("| --- | --- | --- | --- | --- | --- | --- |")
    for c in conds:
        a = agg[c]
        A("| %s | %d | %d | %d | %d | %d | %.1f |" % (
            c, a["whole_male_drift_files"], a["seg_drift_files"], a["seg_drift_segments"],
            a["seg_drift_260_files"], a["seg_drift_260_segments"], a["f0_median_mean"]))
    A("")
    A("单条相似度 < %.1f 的条数：%s\n" % (
        SIM_FLOOR, ", ".join("%s=%d" % (c, agg[c]["sim_below_floor"]) for c in conds)))
    A("## 3. 日语回读（faster-whisper）\n")
    A("| 条件 | n | 漏字均值 | 漏字最多 | recall 均值 | 念出英文的文件 |")
    A("| --- | --- | --- | --- | --- | --- |")
    for c in conds:
        a = agg[c]
        if a["asr_missing_mean"] is None:
            continue
        A("| %s | %d | %.2f | %s | %.3f | %s |" % (
            c, a["n"], a["asr_missing_mean"], a["asr_missing_max"], a["asr_recall_mean"],
            ", ".join(a["asr_english_files"]) or "无"))
    A("")
    A("## 4. 时长（与对照同句同 seed 的比值）\n")
    A("| 条件 | 均值 | 最小 | 最大 | 合成耗时均值 s |")
    A("| --- | --- | --- | --- | --- |")
    for c in conds:
        a = agg[c]
        A("| %s | %s | %s | %s | %s |" % (c, a["dur_ratio_mean"], a["dur_ratio_min"],
                                          a["dur_ratio_max"], a["elapsed_s_mean"]))
    A("")
    bias = m.get("duration_bias")
    if bias:
        A("## 4b. 时长偏差（时长预测器对 5 条验证音频的预测 ÷ 真值）\n")
        A("| 条件 | 总和比值 | 均值比值 |")
        A("| --- | --- | --- |")
        for c in conds:
            b = bias.get(c)
            if b:
                A("| %s | %.4f | %.4f |" % (c, b["sum_ratio"], b["mean_ratio"]))
        A("")
    A("## 5. 每条明细\n")
    A("| 文件 | 条件 | 句 | seed | 时长 s | 对对照 | sim_valid | sim_train | F0 中位 | <200 段 | <260 段 | 漏字 |")
    A("| --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for r in sorted(m["rows"], key=lambda x: (x["sentence"], x["cond"], x["seed"])):
        A("| %s | %s | %d | %d | %s | %s | %.4f | %.4f | %s | %d | %d | %s |" % (
            r["file"], r["cond"], r["sentence"], r["seed"], r.get("dur"),
            r.get("dur_ratio_vs_ctrl", "—"), r["sim_valid"], r["sim_train"],
            r.get("f0_median"), r["seg"]["drift_count"], r["seg"]["drift_count_260"],
            r.get("missing", "—")))
    return "\n".join(L) + "\n"


COND_LABELS = {"ctrl": "对照 · 零训练 + 6 条参考音"}


def wav_src(row: dict, out_dir: Path) -> str:
    """index.html 里的音频地址：本目录的写文件名，复用目录的写相对路径。"""
    d = Path(row.get("dir") or row.get("_dir") or str(out_dir))
    try:
        rel = d.resolve() == Path(out_dir).resolve()
    except OSError:
        rel = True
    if rel:
        return row["file"]
    import os
    return os.path.relpath(str((d / row["file"]).resolve()),
                           str(Path(out_dir).resolve())).replace("\\", "/")


def build_index_html(rows, data, conds, out_dir=None) -> str:
    out_dir = Path(out_dir) if out_dir is not None else Path(".")
    sents = {s["id"]: s for s in data["sentences"]}
    by = {(r["sentence"], r["cond"], r["seed"]): r for r in rows}
    seeds = sorted({r["seed"] for r in rows})
    out = ["""<!doctype html>
<html lang="zh"><head><meta charset="utf-8"><title>Irodori v5 LoRA + 音色嵌入挑点（2026-12-16）</title>
<style>
body{font-family:-apple-system,"Yu Gothic UI","Microsoft YaHei",sans-serif;margin:24px;max-width:1200px;color:#1c1c1c}
h1{font-size:20px}h2{font-size:15px;margin-top:26px;border-top:1px solid #ddd;padding-top:12px}
table{border-collapse:collapse;width:100%}
td,th{vertical-align:top;padding:6px 8px;border-bottom:1px solid #eee;font-size:13px}
th{text-align:left;color:#555}
.cond{white-space:nowrap;font-weight:600}
.meta{color:#666;font-size:12px}
audio{width:230px;height:32px}
td.seed{border-left:1px solid #eee}
.low{color:#b00020;font-weight:600}
</style></head><body>
<h1>Irodori-TTS v5 LoRA + 音色嵌入挑点 · 2026-12-16</h1>
<p class="meta">8 句（#51 的无标签文本）× seed 11/22/33 = 24 条/条件。ctrl = 零训练 v5 + 6 条参考音
（004/016/019/021/022/071）；pNNN = 音色嵌入单挂；lNNNe = 第 NNN 步 LoRA + 第 1250 步音色嵌入；
lNNNr = 第 NNN 步 LoRA + 6 条参考音。其余参数：40 步、cfg_scale_speaker 5、independent。
ctrl / p1250 两条沿用 <code>tts-v5-si-20261216</code> 那一轮的 wav。
数字：sim_valid = 对 5 条验证音频平均声纹的余弦（主指标）；漂移 = 1.5 秒小段里 F0 中位 &lt; 260 Hz（生产口径）的段数。</p>
"""]
    for sid in sorted(sents):
        s = sents[sid]
        out.append("<h2>第 %d 句 · 场景 %s</h2>" % (sid, s["scene"]))
        out.append('<p class="meta">%s</p>' % AB_escape(s["plain"]))
        out.append("<table><tr><th>条件</th>%s</tr>" % "".join(
            "<th>seed %d</th>" % sd for sd in seeds))
        for c in conds:
            cells = []
            for sd in seeds:
                r = by.get((sid, c, sd))
                if not r:
                    cells.append('<td class="seed">—</td>')
                    continue
                drift = r["seg"]["drift_count_260"]
                cells.append(
                    '<td class="seed"><audio controls preload="none" src="%s"></audio>'
                    '<div class="meta">%ss（%.2f×）· sim_v %.3f · F0 %s%s%s</div></td>' % (
                        wav_src(r, out_dir), r.get("dur"), r.get("dur_ratio_vs_ctrl", 1.0),
                        r["sim_valid"], r.get("f0_median"),
                        ' · <span class="low">&lt;260 段 %d</span>' % drift if drift else "",
                        " · 漏字 %s" % r.get("missing") if r.get("missing") else ""))
            label = COND_LABELS.get(c, c)
            out.append('<tr><td class="cond">%s</td>%s</tr>' % (label, "".join(cells)))
        out.append("</table>")
    out.append("</body></html>\n")
    return "\n".join(out)


def AB_escape(t: str) -> str:
    return t.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")


def selftest() -> int:
    """不需要模型的小自检：分段漂移判定 + 时长比值聚合。"""
    import tempfile
    import wave
    import numpy as np
    problems = []
    # 三条线：150 Hz（两条线都算漂移）、230 Hz（只过 260 线）、300 Hz（都不算）
    for hz, low200, low260 in ((150, True, True), (230, False, True), (300, False, False)):
        sr = 16000
        t = np.arange(int(3 * sr)) / sr
        y = (0.3 * np.sin(2 * np.pi * hz * t) * 32767).astype("<i2")
        with tempfile.TemporaryDirectory() as d:
            p = Path(d) / "tone.wav"
            with wave.open(str(p), "wb") as w:
                w.setnchannels(1)
                w.setsampwidth(2)
                w.setframerate(sr)
                w.writeframes(y.tobytes())
            got = segment_drift(p)
        if (got["drift_count"] > 0) != low200 or (got["drift_count_260"] > 0) != low260:
            problems.append("%d Hz 正弦：<200=%r <260=%r，期望 %r / %r（%r）" % (
                hz, got["drift_count"] > 0, got["drift_count_260"] > 0, low200, low260,
                got["min_seg_f0"]))

    # 复用目录：只取指定条件、不重渲；路径解析成 relpath 时本目录的文件仍是裸文件名
    with tempfile.TemporaryDirectory() as d:
        root = Path(d)
        here, other = root / "now", root / "old"
        here.mkdir()
        other.mkdir()
        rows = [
            {"cond": "l100e", "file": "a.wav", "sentence": 1, "seed": 11},
            {"cond": "l100e", "file": "bad.wav", "sentence": 2, "seed": 11, "failed": "x"},
        ]
        (here / "probe.jsonl").write_text(
            "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")
        old_rows = [
            {"cond": "ctrl", "file": "c.wav", "sentence": 1, "seed": 11},
            {"cond": "p1250", "file": "p.wav", "sentence": 1, "seed": 11},
            {"cond": "p500", "file": "q.wav", "sentence": 1, "seed": 11},
        ]
        (other / "probe.jsonl").write_text(
            "\n".join(json.dumps(r) for r in old_rows) + "\n", encoding="utf-8")
        got = load_probes(here, [other], {"ctrl", "p1250"})
        conds = sorted(r["cond"] for r in got)
        if conds != ["ctrl", "l100e", "p1250"]:
            problems.append("复用后条件不对：%r" % conds)
        if any(r.get("failed") for r in got):
            problems.append("失败的行不该进测量：%r" % got)
        if wav_src([r for r in got if r["cond"] == "l100e"][0], here) != "a.wav":
            problems.append("本目录的 wav_src 不是裸文件名")
        src = wav_src([r for r in got if r["cond"] == "ctrl"][0], here)
        if src != "../old/c.wav":
            problems.append("复用目录的 wav_src 不对：%r" % src)

    # 相似度 < 0.6 的计数
    fake = [{"cond": "l100e", "sim_valid": 0.59, "sim_train": 0.6, "f0_median": 400.0,
             "whole_male_drift": False, "seg": {"drift_count": 0, "drift_count_260": 1},
             "file": "x.wav", "dur_ratio_vs_ctrl": 1.0, "elapsed_s": 1.0, "missing": 0,
             "recall": 1.0, "english": []},
            {"cond": "l100e", "sim_valid": 0.70, "sim_train": 0.7, "f0_median": 400.0,
             "whole_male_drift": False, "seg": {"drift_count": 0, "drift_count_260": 0},
             "file": "y.wav", "dur_ratio_vs_ctrl": 1.0, "elapsed_s": 1.0, "missing": 0,
             "recall": 1.0, "english": []}]
    agg = aggregate(fake, ["l100e"])["l100e"]
    if agg["sim_below_floor"] != 1 or agg["seg_drift_260_segments"] != 1:
        problems.append("聚合计数不对：floor=%s 260=%s" % (
            agg["sim_below_floor"], agg["seg_drift_260_segments"]))

    for p in problems:
        print("[selftest] FAIL " + p)
    if problems:
        return 1
    print("[selftest] OK：150/230/300 Hz 三条线、复用目录的 probe 合并与相对路径、<0.6 与 <260 计数")
    return 0


def scene_check(args) -> int:
    """推荐点的 L01/L02/L12：能不能出声、标签有没有被念出来。"""
    scene_dir = Path(args.out) / "scene"
    probe_path = scene_dir / "probe.jsonl"
    if not probe_path.is_file():
        raise SystemExit("没有台词 probe：%s" % probe_path)
    probes = [json.loads(l) for l in probe_path.read_text(encoding="utf-8").splitlines()
              if l.strip()]
    from faster_whisper import WhisperModel
    asr = WhisperModel(args.whisper, device="cpu", compute_type="int8", cpu_threads=8)
    rows = []
    for p in probes:
        path = scene_dir / p["file"]
        spoken = AB.strip_tags(p["text"])
        got = AB.asr_readback(asr, path, spoken)
        tag_words = sorted({w.lower() for w in re.findall(r"[A-Za-z]{2,}", p["text"])})
        leaked = sorted(set(got.get("english") or []) & set(tag_words))
        rows.append({"file": p["file"], "id": p.get("id"), "seconds": p.get("seconds"),
                     "spoken": spoken, "asr": got["asr"], "missing": got["missing"],
                     "recall": got["recall"], "english": got.get("english"),
                     "tag_words": tag_words, "leaked_tag_words": leaked})
        print("[scene-check] %-26s %5.2fs 漏字=%s 英文=%s" % (
            p["file"], p.get("seconds") or 0, got["missing"], got.get("english") or "无"),
            flush=True)
    out = scene_dir / "scene_check.json"
    out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
    print("[scene-check] 写好 %s" % out)
    return 0 if not any(r["leaked_tag_words"] for r in rows) else 1


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--ref-dir", default=str(REF_DIR),
                    help="原声目录（默认 albion）")
    ap.add_argument("--ref-wavs", default="",
                    help="覆盖数据文件里的 ref_wavs（逗号分隔）")
    ap.add_argument("--valid-wavs", default="",
                    help="覆盖数据文件里的 ref_excluded_valid（逗号分隔，sim_valid 用）")
    ap.add_argument("--train-wavs", default="",
                    help="sim_train 用的原声（逗号分隔；默认取目录里除参考音/验证音频外的全部）")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--whisper", default="small")
    ap.add_argument("--skip-asr", action="store_true")
    ap.add_argument("--reuse-dir", action="append", default=[],
                    help="上一轮的输出目录：复用其中条件的 wav（不重渲）")
    ap.add_argument("--reuse-conds", default="ctrl,p1250",
                    help="从复用目录里取哪些条件")
    ap.add_argument("--scene-check", action="store_true",
                    help="只查 <out>/scene 里台词 wav 的回读")
    ap.add_argument("--selftest", action="store_true")
    args = ap.parse_args()
    if args.selftest:
        return selftest()
    if args.scene_check:
        return scene_check(args)
    return measure(args)


if __name__ == "__main__":
    raise SystemExit(main())
