# -*- coding: utf-8 -*-
"""中性句换标签的测量（2026-12-16，任务 #58；修正版：分段声纹 + 分段男声漂移）。

用 ear/ 的 venv 跑（numpy/librosa/funasr/faster-whisper 都在那里）；**可以去 GPU 化**：
    $env:CUDA_VISIBLE_DEVICES='-1'
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_tag_swap_measure.py --selftest
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_tag_swap_measure.py

读 `tests/output/tts-v5-tagswap-20261216/` 的 wav + probe.jsonl，写 `metrics.json` 与
`tables.md`。分段/回读函数复用 `v5_ab_measure.py`（frame_features、find_split、seg_stats、
cam_embed、cosine、asr_readback）。

2026-12-16 修正三处：
  * 声纹按 `[起, 止)` 取段（`cam_embed_span`），前半 / 后半 / 整句三个相似度分开算，字段名
    `sim_before_*` / `sim_after_*` / `sim_whole_*`；`--selftest` 用两段不同频率的合成音
    assert「传后半段取到的确是分界点之后的采样」。
  * 男声漂移按段判：前半或后半的 F0 中位 < 200 Hz 就算一条，整句中也保留，报告列文件名。
  * `diffs()` 去掉没用的 `which` 参数；ASR 结果默认从已有 metrics.json 复用（不重跑，也不因
    `--skip-asr` 丢失），`--recompute-asr` 才重跑。
"""
from __future__ import annotations

import argparse
import json
import math
import os
import sys
import tempfile
from concurrent.futures import ProcessPoolExecutor
from pathlib import Path

import numpy as np

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
TESTS = ROOT / "tests"
sys.path.insert(0, str(HERE.parent))

import v5_ab_measure as M  # noqa: E402

DEFAULT_DATA = TESTS / "tts" / "data" / "v5_tag_swap.json"
DEFAULT_OUT = TESTS / "output" / "tts-v5-tagswap-20261216"
CONTROL = "none"
DRIFT_HZ = 200.0
ASR_FIELDS = ("asr", "asr_chars", "ref_chars", "matched", "missing", "recall", "english")
SIM_SEGMENTS = ("before", "after", "whole")


def st(a, b):
    """半音差：12*log2(a/b)。"""
    if a is None or b is None or a <= 0 or b <= 0:
        return None
    return 12.0 * math.log2(a / b)


def semitone_std(f0_vals):
    """有声帧 F0 的起伏（半音为单位的标准差；对基准频率无关）。"""
    v = np.asarray([x for x in f0_vals if x and x > 0], dtype=float)
    if v.size < 3:
        return None
    return float(np.std(12.0 * np.log2(v / 100.0)))


# ---------------------------------------------------------------- 分段声纹

def slice_samples(y: np.ndarray, sr: int, t0: float, t1: float) -> np.ndarray:
    """取 `[t0, t1)` 秒的采样（左闭右开）。"""
    i0 = max(0, int(round(float(t0) * sr)))
    i1 = min(len(y), int(round(float(t1) * sr)))
    return y[i0:i1]


def _cam_embed_wave(cam, y: np.ndarray) -> np.ndarray:
    import torch
    from funasr.utils import fbank as Kaldi
    y = np.asarray(y, dtype="float32")
    if y.size < 800:                      # < 50 ms 没法算 fbank，返回 None
        return None
    feat = Kaldi.fbank(torch.from_numpy(y).unsqueeze(0), num_mel_bins=80)
    feat = feat - feat.mean(dim=0, keepdim=True)
    with torch.no_grad():
        e = cam.forward(feat.unsqueeze(0)).squeeze(0).cpu().numpy()
    return e / (np.linalg.norm(e) + 1e-9)


def cam_embed_span(cam, path: Path, t0: float, t1: float, y=None, sr=None):
    """`[t0, t1)` 这一段的 CAM++ 声纹（`y`/`sr` 可传入已加载的波形，省一次解码）。"""
    import librosa
    if y is None:
        y, sr = librosa.load(str(path), sr=M._SR, mono=True)
    seg = slice_samples(np.asarray(y, dtype="float32"), int(sr), t0, t1)
    return _cam_embed_wave(cam, seg)


def selftest_span(cam=None) -> list[str]:
    """assert：传后半段时，取到的确实是分界点之后的采样（两段不同频率的合成音）。"""
    import soundfile as sf

    problems: list[str] = []
    sr = 48000
    t_split = 1.0
    # 前半 1 s 是 300 Hz 正弦，后半 1 s 是 700 Hz 正弦（电平相同）
    t = np.arange(sr) / float(sr)
    first = 0.3 * np.sin(2 * np.pi * 300.0 * t)
    second = 0.3 * np.sin(2 * np.pi * 700.0 * t)
    y = np.concatenate([first, second]).astype("float32")

    def peak_hz(x):
        spec = np.abs(np.fft.rfft(x * np.hanning(len(x))))
        return float(np.fft.rfftfreq(len(x), 1.0 / sr)[int(np.argmax(spec))])

    seg_before = slice_samples(y, sr, 0.0, t_split)
    seg_after = slice_samples(y, sr, t_split, 2.0)
    if len(seg_before) != sr or len(seg_after) != sr:
        problems.append("slice 长度不对：%d / %d" % (len(seg_before), len(seg_after)))
    if abs(peak_hz(seg_before) - 300.0) > 20:
        problems.append("前半段主频 %.0f Hz ≠ 300 Hz" % peak_hz(seg_before))
    if abs(peak_hz(seg_after) - 700.0) > 20:
        problems.append("后半段主频 %.0f Hz ≠ 700 Hz（取错区间了）" % peak_hz(seg_after))
    # 边界：后半段第一个采样必须等于 t_split 处，且不在前半段里
    if not np.array_equal(seg_after, y[sr:]):
        problems.append("后半段不是 y[sr:]（左闭右开边界不对）")
    if np.array_equal(seg_after, seg_before):
        problems.append("前后半段取到了同一段采样")

    if cam is not None:
        tmp = Path(tempfile.mkdtemp(prefix="tagswap_span_")) / "tone.wav"
        sf.write(str(tmp), y, sr, subtype="FLOAT")
        try:
            y16, sr16 = __import__("librosa").load(str(tmp), sr=M._SR, mono=True)
            y16 = np.asarray(y16, dtype="float32")
            e_b = cam_embed_span(cam, tmp, 0.0, t_split, y=y16, sr=sr16)
            e_a = cam_embed_span(cam, tmp, t_split, 2.0, y=y16, sr=sr16)
            if e_b is None or e_a is None:
                problems.append("声纹返回 None")
            else:
                # 手工切片算的声纹必须和 cam_embed_span 完全一致（证明取的是同一段采样；
                # 纯音上 CAM++ 的声纹本身没有区分度，所以不拿它比较两段的差别）
                n16 = int(sr16)
                manual_b = _cam_embed_wave(cam, y16[:n16])
                manual_a = _cam_embed_wave(cam, y16[n16:])
                if manual_a is None or float(np.max(np.abs(manual_a - e_a))) > 1e-5:
                    problems.append("cam_embed_span 的后半段与手工切片 y[分界点:] 不一致")
                if manual_b is None or float(np.max(np.abs(manual_b - e_b))) > 1e-5:
                    problems.append("cam_embed_span 的前半段与手工切片 y[:分界点] 不一致")
                if float(np.max(np.abs(y16[n16 - 1:n16]))) >= 0.0 and \
                        not np.array_equal(y16[n16:], slice_samples(y16, sr16, t_split, 2.0)):
                    problems.append("后半段切片不是 y[分界点:]")
        finally:
            try:
                tmp.unlink()
                tmp.parent.rmdir()
            except OSError:
                pass
    return problems


# ---------------------------------------------------------------- 每条的 F0 / 分段

def _seg_extra(seg, f0, vflag, rms_db, thr, a, b, hop_s):
    """在 seg_stats 的结果上补：F0 起伏（半音 std）、有声秒、有字节、分段漂移标记。"""
    if seg is None:
        return
    voiced = vflag[a:b] & (rms_db[a:b] > thr)
    speech = rms_db[a:b] > thr
    seg["f0_std_st"] = round(semitone_std(f0[a:b][voiced]), 3) if voiced.any() else None
    seg["voiced_s"] = round(float(voiced.sum()) * hop_s, 3)
    seg["speech_s"] = round(float(speech.sum()) * hop_s, 3)
    seg["male_drift"] = bool(seg.get("f0_median") is not None
                             and seg["f0_median"] < DRIFT_HZ)


def analyze(path, sentence):
    """整句 + 前后两段（前半 = first，后半 = second）的指标。模块级，给多进程调用。"""
    path = Path(path)
    f0, vflag, rms_db, hop_s, dur = M.frame_features(path)
    thr = float(np.max(rms_db) - 30.0)
    speech = (rms_db > thr) | vflag
    idx = np.where(speech)[0]
    if len(idx) == 0:
        return None
    i0, i1 = int(idx[0]), int(idx[-1]) + 1
    first_chars = len(M.spoken_chars(sentence["first"]))
    total_chars = first_chars + len(M.spoken_chars(sentence["second"]))
    est = i0 * hop_s + (first_chars / max(1, total_chars)) * (i1 - i0) * hop_s
    t_split, how = M.find_split(f0, vflag, rms_db, hop_s, est, thr)
    k = int(round(t_split / hop_s))
    before = M.seg_stats(f0, vflag, rms_db, hop_s, i0, k, first_chars, thr)
    after = M.seg_stats(f0, vflag, rms_db, hop_s, k, i1, total_chars - first_chars, thr)
    _seg_extra(before, f0, vflag, rms_db, thr, i0, k, hop_s)
    _seg_extra(after, f0, vflag, rms_db, thr, k, i1, hop_s)
    voiced = vflag & (rms_db > thr)
    med = float(np.nanmedian(f0[voiced])) if voiced.any() else None
    return {"dur": round(dur, 3), "f0_median": round(med, 1) if med else None,
            "male_drift": bool(med is not None and med < DRIFT_HZ),
            "split": {"t": t_split, "how": how, "est": round(est, 3)},
            "before": before, "after": after}


def _analyze_job(job):
    path, sentence = job
    return analyze(path, sentence)


def diffs(tag_seg, ctrl_seg):
    """两个 segment dict（同口径：前半比前半 / 后半比后半）的差。"""
    if tag_seg is None or ctrl_seg is None:
        return None
    out = {"f0_st": st(tag_seg.get("f0_median"), ctrl_seg.get("f0_median"))}
    out["f0_std_st"] = (None if tag_seg.get("f0_std_st") is None
                        or ctrl_seg.get("f0_std_st") is None
                        else tag_seg["f0_std_st"] - ctrl_seg["f0_std_st"])
    out["rms_db"] = (None if tag_seg.get("rms_db") is None or ctrl_seg.get("rms_db") is None
                     else tag_seg["rms_db"] - ctrl_seg["rms_db"])
    out["rate_cps"] = (None if tag_seg.get("rate_cps") is None
                       or ctrl_seg.get("rate_cps") is None
                       else tag_seg["rate_cps"] - ctrl_seg["rate_cps"])
    out["voiced_ratio"] = (None if tag_seg.get("voiced_ratio") is None
                           or ctrl_seg.get("voiced_ratio") is None
                           else tag_seg["voiced_ratio"] - ctrl_seg["voiced_ratio"])
    return out


def agg(pairs, key):
    """一组差 → n / 均值 / 中位 / 同号对数 / 正负对数。"""
    vals = sorted(p[key] for p in pairs if p and p.get(key) is not None)
    if not vals:
        return {"n": 0, "mean": None, "median": None, "same": 0, "pos": 0, "neg": 0,
                "min": None, "max": None}
    mean = float(np.mean(vals))
    pos = sum(1 for v in vals if v > 0)
    neg = sum(1 for v in vals if v < 0)
    same = pos if mean >= 0 else neg
    return {"n": len(vals), "mean": round(mean, 3), "median": round(float(np.median(vals)), 3),
            "same": same, "pos": pos, "neg": neg,
            "min": round(vals[0], 3), "max": round(vals[-1], 3)}


def top_outliers(pairs, key, k=5):
    """|差| 最大的 k 对（带文件名与两侧数值），用来查离群值。"""
    rows = [p for p in pairs if p and p.get(key) is not None]
    rows.sort(key=lambda p: -abs(p[key]))
    out = []
    for p in rows[:k]:
        out.append({"file": p["file"], "delta": round(p[key], 3),
                    "tag": p.get("tag"), "ctrl": p.get("ctrl"),
                    "tag_voiced_s": p.get("tag_voiced_s"), "ctrl_voiced_s": p.get("ctrl_voiced_s"),
                    "tag_frame_s": p.get("tag_frame_s"), "ctrl_frame_s": p.get("ctrl_frame_s"),
                    "tag_chars": p.get("tag_chars"), "chunk": p.get("chunk")})
    return out


def pair_detail(row, ctrl, which):
    """一条对比的细节（离群值诊断用）：两侧数值 + 有声秒 + 段长 + 字符数。"""
    tag_seg = (row or {}).get(which) or {}
    ctrl_seg = (ctrl or {}).get(which) or {}
    return {"file": row["file"], "ctrl_file": ctrl["file"],
            "tag": tag_seg.get("rate_cps"), "ctrl": ctrl_seg.get("rate_cps"),
            "tag_voiced_s": tag_seg.get("voiced_s"), "ctrl_voiced_s": ctrl_seg.get("voiced_s"),
            "tag_frame_s": round((tag_seg.get("t1", 0) - tag_seg.get("t0", 0)), 3),
            "ctrl_frame_s": round((ctrl_seg.get("t1", 0) - ctrl_seg.get("t0", 0)), 3),
            "tag_chars": tag_seg.get("chars"), "ctrl_chars": ctrl_seg.get("chars"),
            "chunk": which}


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--whisper", default="small")
    ap.add_argument("--skip-asr", action="store_true",
                    help="不跑 whisper；已有的 ASR 结果仍会从 metrics.json 复用")
    ap.add_argument("--recompute-asr", action="store_true", help="强制重跑 ASR（慢）")
    ap.add_argument("--jobs", type=int, default=min(8, os.cpu_count() or 4),
                    help="F0 分析的进程数（CPU-only）")
    ap.add_argument("--selftest", action="store_true", help="只跑声纹取段的小自检")
    args = ap.parse_args()

    data = json.loads(Path(args.data).read_text(encoding="utf-8"))
    out_dir = Path(args.out)
    metrics_path = out_dir / "metrics.json"
    old = {}
    if metrics_path.is_file():
        old = json.loads(metrics_path.read_text(encoding="utf-8"))
    old_asr = {r["file"]: {k: r[k] for k in ASR_FIELDS if k in r}
               for r in old.get("rows", []) if r.get("recall") is not None}

    if args.selftest:
        cam, _ = M.load_campplus()
        problems = selftest_span(cam)
        for p in problems:
            print("[selftest] FAIL " + p)
        if problems:
            print("[selftest] %d 项不通过" % len(problems))
            return 1
        print("[selftest] OK：slice_samples/cam_embed_span 按 [t0, t1) 取段；"
              "前半段主频 300 Hz、后半段 700 Hz；后半段 == y[分界点:]，声纹与手工切片一致")
        return 0

    probes = [json.loads(l) for l in (out_dir / "probe.jsonl").read_text(encoding="utf-8")
              .splitlines() if l.strip()]
    probes = [p for p in probes if not p.get("failed")]
    meta_path = out_dir / "render_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    sents = {s["id"]: s for s in data["sentences"]}
    label_of = {v["id"]: v.get("label", v["id"]) for v in data["variants"]}
    variant_ids = [v["id"] for v in data["variants"]]
    tag_ids = [v for v in variant_ids if v != CONTROL]
    params = list(data["params"])
    asr_seeds = set(data.get("asr_seeds") or data["seeds"][:2])

    print("[tagswap] 加载 CAM++…", flush=True)
    cam, cam_bin = M.load_campplus()
    problems = selftest_span(cam)
    if problems:
        print("[tagswap] 声纹取段自检不通过：%s" % problems, file=sys.stderr)
        return 2

    # 原声平均声纹（除参考音外的 81 条）
    refs = set(data["ref_wavs"])
    embs = [M.cam_embed(cam, p) for p in sorted(M.REF_DIR.glob("*.wav")) if p.name not in refs]
    center = np.mean(embs, axis=0)
    center = center / (np.linalg.norm(center) + 1e-9)
    print("[tagswap] 原声 %d 条 → 平均声纹" % len(embs), flush=True)

    probes_sorted = sorted(probes, key=lambda x: (x["param"], x["sentence"], x["seed"],
                                                  variant_ids.index(x["variant"])))
    print("[tagswap] F0 / 分段分析 %d 条（%d 进程，CPU）…" % (len(probes_sorted), args.jobs),
          flush=True)
    jobs = [(str(out_dir / p["file"]), sents[p["sentence"]]) for p in probes_sorted]
    if args.jobs > 1:
        with ProcessPoolExecutor(max_workers=args.jobs) as ex:
            analys = list(ex.map(_analyze_job, jobs, chunksize=4))
    else:
        analys = [_analyze_job(j) for j in jobs]

    need_asr = [p["file"] for p in probes_sorted
                if p["seed"] in asr_seeds and (args.recompute_asr
                                               or p["file"] not in old_asr)]
    asr_model = None
    if need_asr and not args.skip_asr:
        from faster_whisper import WhisperModel
        print("[tagswap] 加载 faster-whisper %s（要跑 %d 条新 ASR）…"
              % (args.whisper, len(need_asr)), flush=True)
        asr_model = WhisperModel(args.whisper, device="cpu", compute_type="int8",
                                 cpu_threads=8)
    elif need_asr:
        print("[tagswap] --skip-asr：%d 条没有缓存 ASR，跳过" % len(need_asr), flush=True)

    import librosa
    rows = []
    for p, got in zip(probes_sorted, analys):
        path = out_dir / p["file"]
        r = {"file": p["file"], "sentence": p["sentence"], "variant": p["variant"],
             "tag": p["tag"], "param": p["param"], "seed": p["seed"],
             "elapsed_s": p.get("elapsed_s"), "cfg_scale_tag": p.get("cfg_scale_tag"),
             "cfg_scale_speaker": p.get("cfg_scale_speaker")}
        if got is None:
            r["error"] = "no speech"
            rows.append(r)
            continue
        r.update(got)
        y, sr = librosa.load(str(path), sr=M._SR, mono=True)
        y = np.asarray(y, dtype="float32")
        t_split = got["split"]["t"]
        for name, (t0, t1) in (("before", (0.0, t_split)),
                               ("after", (t_split, got["dur"])),
                               ("whole", (0.0, got["dur"]))):
            e = cam_embed_span(cam, path, t0, t1, y=y, sr=sr)
            r["sim_%s_to_originals_mean" % name] = (
                None if e is None else round(M.cosine(e, center), 4))
        if p["seed"] in asr_seeds:
            if p["file"] in old_asr and not args.recompute_asr:
                r.update(old_asr[p["file"]])
            elif asr_model is not None:
                r.update(M.asr_readback(asr_model, path, M.strip_tags(p["text"])))
        rows.append(r)
        print("[tagswap] %-34s sim b/a/w=%s/%s/%s f0 before=%s after=%s" % (
            p["file"], r.get("sim_before_to_originals_mean"),
            r.get("sim_after_to_originals_mean"), r.get("sim_whole_to_originals_mean"),
            (got.get("before") or {}).get("f0_median"),
            (got.get("after") or {}).get("f0_median")), flush=True)

    # ---- 组装：每句/每 seed/每参数 的对照基线
    base = {}
    for r in rows:
        if r["variant"] == CONTROL and "after" in r:
            base[(r["sentence"], r["param"], r["seed"])] = r

    detail_pairs, diff_pairs = {}, {}
    for r in rows:
        if r["variant"] == CONTROL or "after" not in r:
            continue
        c = base.get((r["sentence"], r["param"], r["seed"]))
        if not c:
            continue
        key = (r["variant"], r["param"])
        for which in ("before", "after"):
            d = diffs(r[which], c[which])
            if d is None:
                continue
            d.update(pair_detail(r, c, which))
            diff_pairs.setdefault(key, []).append(d)
            detail_pairs.setdefault(key, []).append(d)

    drift = []
    for r in rows:
        for seg in ("before", "after"):
            s = r.get(seg) or {}
            if s.get("male_drift"):
                drift.append({"file": r["file"], "segment": seg,
                              "f0_median": s.get("f0_median"), "sentence": r["sentence"],
                              "variant": r["variant"], "param": r["param"],
                              "seed": r["seed"], "split_t": (r.get("split") or {}).get("t")})
        if r.get("male_drift"):
            drift.append({"file": r["file"], "segment": "whole",
                          "f0_median": r.get("f0_median"), "sentence": r["sentence"],
                          "variant": r["variant"], "param": r["param"],
                          "seed": r["seed"], "split_t": (r.get("split") or {}).get("t")})

    metrics = {
        "out_dir": str(out_dir), "cam_bin": cam_bin, "n_files": len(rows),
        "params": data["params"], "variants": variant_ids, "labels": label_of,
        "seeds": data["seeds"], "ref_wavs": data["ref_wavs"],
        "asr_model": (old.get("asr_model") if (old_asr and not args.recompute_asr)
                      else (None if args.skip_asr or asr_model is None else args.whisper)),
        "asr_seeds": sorted(asr_seeds),
        "meta": meta,
        "agg": {}, "sim": {}, "drift": drift, "outliers": {}, "rows": rows,
        "notes": [
            "sim_before/after/whole_* = CAM++ 声纹对「除参考音外 81 条原声」平均声纹的余弦，"
            "取段为 [0, split_t) / [split_t, dur) / [0, dur)。",
            "male_drift / male_drift_before / male_drift_after = 该段 F0 中位 < 200 Hz。",
            "agg 里的 before / after 分别是前半段、后半段相对无标签对照的差。",
        ],
    }
    for key in [(v, p) for p in params for v in tag_ids]:
        for which in ("after", "before"):
            ps = [d for d in diff_pairs.get(key, []) if d.get("chunk") == which]
            metrics["agg"]["%s|%s|%s" % (key[0], key[1], which)] = {
                k: agg(ps, k) for k in ("f0_st", "f0_std_st", "rms_db", "rate_cps",
                                        "voiced_ratio")}
    for p in params:
        for which in ("after", "before"):
            allp = [d for v in tag_ids for d in diff_pairs.get((v, p), [])
                    if d.get("chunk") == which]
            metrics["agg"]["ALL|%s|%s" % (p, which)] = {
                k: agg(allp, k) for k in ("f0_st", "f0_std_st", "rms_db", "rate_cps",
                                          "voiced_ratio")}
    # 相似度按 标签 × 参数（含对照）
    for v in [CONTROL] + tag_ids:
        for p in params:
            rs = [r for r in rows if r["variant"] == v and r["param"] == p]
            entry = {"n": len(rs)}
            for seg in SIM_SEGMENTS:
                vals = [r["sim_%s_to_originals_mean" % seg] for r in rs
                        if r.get("sim_%s_to_originals_mean" % seg) is not None]
                entry[seg] = {"n": len(vals),
                              "mean": round(float(np.mean(vals)), 4) if vals else None,
                              "min": round(float(np.min(vals)), 4) if vals else None,
                              "max": round(float(np.max(vals)), 4) if vals else None}
            metrics["sim"]["%s|%s" % (v, p)] = entry
    # 离群值（按 |差| 最大）
    for key in [(v, p) for p in params for v in tag_ids]:
        for which in ("after", "before"):
            ps = [d for d in diff_pairs.get(key, []) if d.get("chunk") == which]
            metrics["outliers"]["%s|%s|%s" % (key[0], key[1], which)] = {
                k: top_outliers(ps, k) for k in ("rate_cps", "f0_st", "rms_db")}
    # 与对照的相似度差（后半段）
    for v in tag_ids:
        for p in params:
            ctrl = metrics["sim"].get("%s|%s" % (CONTROL, p), {}).get("after", {})
            tag = metrics["sim"]["%s|%s" % (v, p)]["after"]
            if ctrl.get("mean") is not None and tag.get("mean") is not None:
                metrics["sim"]["%s|%s" % (v, p)]["after_minus_control_mean"] = round(
                    tag["mean"] - ctrl["mean"], 4)

    metrics_path.write_text(json.dumps(metrics, ensure_ascii=False, indent=1),
                            encoding="utf-8")
    (out_dir / "tables.md").write_text(build_tables(metrics), encoding="utf-8")
    print("\n[tagswap] 写好 %s 和 %s（ASR 复用 %d 条，重算 %d 条）" % (
        metrics_path, out_dir / "tables.md", len(old_asr) if not args.recompute_asr else 0,
        len(need_asr) if asr_model is not None else 0))
    return 0


FEATURES = (("f0_st", "F0 中位（半音）"), ("f0_std_st", "F0 起伏（半音）"),
            ("rms_db", "响度（dB）"), ("rate_cps", "语速（字/有声秒）"),
            ("voiced_ratio", "有声比例"))


def build_tables(metrics) -> str:
    rows = metrics["rows"]
    labels = metrics["labels"]
    params = list(metrics["params"])
    tag_ids = [v for v in metrics["variants"] if v != CONTROL]
    L = []
    A = L.append
    A("## 1. 后半段（改了标签）相对同句同 seed 同参数「无标签」对照的差\n")
    A("24 对 = 4 句 × 6 seed。均值 / 中位都给；「同号」= 与均值同方向的对数。\n")
    for feat, name in FEATURES:
        A("### %s\n" % name)
        A("| 标签 | 参数 | n | 均值 | 中位 | 同号/24 | 正/负 |")
        A("| --- | --- | --- | --- | --- | --- | --- |")
        for v in tag_ids:
            for p in params:
                a = metrics["agg"]["%s|%s|after" % (v, p)][feat]
                A("| %s | %s | %d | %s | %s | %d/%d | %d/%d |" % (
                    labels[v], p, a["n"], fmt(feat, a["mean"]), fmt(feat, a["median"]),
                    a["same"], a["n"], a["pos"], a["neg"]))
        for p in params:
            a = metrics["agg"]["ALL|%s|after" % p][feat]
            A("| **全部标签合计** | %s | %d | %s | %s | %d/%d | %d/%d |" % (
                p, a["n"], fmt(feat, a["mean"]), fmt(feat, a["median"]),
                a["same"], a["n"], a["pos"], a["neg"]))
        A("")
    A("## 2. 前半段（标签没变）同样的差 —— 理想应接近 0\n")
    for feat, name in FEATURES:
        A("### %s\n" % name)
        A("| 标签 | 参数 | n | 均值 | 中位 | 同号/24 | 正/负 |")
        A("| --- | --- | --- | --- | --- | --- | --- |")
        for v in tag_ids:
            for p in params:
                a = metrics["agg"]["%s|%s|before" % (v, p)][feat]
                A("| %s | %s | %d | %s | %s | %d/%d | %d/%d |" % (
                    labels[v], p, a["n"], fmt(feat, a["mean"]), fmt(feat, a["median"]),
                    a["same"], a["n"], a["pos"], a["neg"]))
        for p in params:
            a = metrics["agg"]["ALL|%s|before" % p][feat]
            A("| **全部标签合计** | %s | %d | %s | %s | %d/%d | %d/%d |" % (
                p, a["n"], fmt(feat, a["mean"]), fmt(feat, a["median"]),
                a["same"], a["n"], a["pos"], a["neg"]))
        A("")
    A("## 3. 音色相似度（CAM++，对除参考音外 81 条原声平均声纹）—— 前半段 / 后半段 / 整句\n")
    A("取段：`[0, split_t)` = 前半段，`[split_t, dur)` = **后半段（带标签那一段）**，`[0, dur)` = 整句。\n")
    A("| 标签 | 参数 | n | 前半均值 | 前半最低 | 后半均值 | 后半最低 | 整句均值 | 整句最低 |")
    A("| --- | --- | --- | --- | --- | --- | --- | --- | --- |")
    for v in [CONTROL] + tag_ids:
        for p in params:
            e = metrics["sim"].get("%s|%s" % (v, p))
            if not e:
                continue
            A("| %s | %s | %d | %.4f | %.4f | %.4f | %.4f | %.4f | %.4f |" % (
                labels[v], p, e["n"],
                e["before"]["mean"], e["before"]["min"],
                e["after"]["mean"], e["after"]["min"],
                e["whole"]["mean"], e["whole"]["min"]))
    A("")
    A("后半段相对对照的均值差（负 = 比无标签更像「别人」）：\n")
    A("| 标签 | P1 后半均值 − 对照 | P2 后半均值 − 对照 |")
    A("| --- | --- | --- |")
    for v in tag_ids:
        cells = []
        for p in params:
            d = metrics["sim"].get("%s|%s" % (v, p), {}).get("after_minus_control_mean")
            cells.append("—" if d is None else "%+.4f" % d)
        A("| %s | %s | %s |" % (labels[v], cells[0], cells[1]))
    A("")
    A("## 4. 男声漂移（按段判：前半段或后半段 F0 中位 < 200 Hz 就算一条）\n")
    if metrics.get("drift"):
        A("| 文件 | 段 | F0 中位 | 句 / 变体 / 参数 / seed | 分界点 s |")
        A("| --- | --- | --- | --- | --- |")
        for d in metrics["drift"]:
            A("| %s | %s | %.1f | s%d / %s / %s / %d | %s |" % (
                d["file"], d["segment"], d["f0_median"], d["sentence"], d["variant"],
                d["param"], d["seed"], d["split_t"]))
    else:
        A("无。")
    A("")
    A("## 5. ASR 回读（faster-whisper，seed %s）\n" % "/".join(
        str(s) for s in metrics["asr_seeds"]))
    A("| 参数 | n | recall 均值 | recall 最低 | 漏字均值 | 出现英文词的文件 |")
    A("| --- | --- | --- | --- | --- | --- |")
    for p in params:
        rs = [r for r in rows if r["param"] == p and "recall" in r]
        if not rs:
            continue
        eng = [r["file"] for r in rs if r.get("english")]
        A("| %s | %d | %.3f | %.3f | %.1f | %s |" % (
            p, len(rs), float(np.mean([r["recall"] for r in rs])),
            min(r["recall"] for r in rs),
            float(np.mean([r["missing"] for r in rs])),
            ", ".join(eng) if eng else "无"))
    A("")
    A("## 6. 耗时与显存\n")
    el = [r["elapsed_s"] for r in rows if r.get("elapsed_s")]
    if el:
        A("单句合成（不含加载）：n=%d，中位 %.2f s，均值 %.2f s，最小 %.2f s，最大 %.2f s。"
          % (len(el), float(np.median(el)), float(np.mean(el)), min(el), max(el)))
    A("")
    A("v5 加载 %s s；显存峰值（nvidia-smi 整卡 used）%s MB，进程内 torch 峰值 %s MB。\n" % (
        metrics["meta"].get("v5_load_seconds"),
        metrics["meta"].get("v5_gpu_peak_smi_mb"),
        metrics["meta"].get("v5_gpu_peak_torch_allocated_mb")))
    return "\n".join(L) + "\n"


def fmt(feat, x):
    if x is None:
        return "—"
    if feat in ("f0_st", "f0_std_st", "rms_db", "rate_cps"):
        return "%+.2f" % x
    return "%+.3f" % x


if __name__ == "__main__":
    raise SystemExit(main())
