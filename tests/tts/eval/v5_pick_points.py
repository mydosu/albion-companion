# -*- coding: utf-8 -*-
"""v5 挑点：分数表、漂移两列、门禁与选点（2026-12-18，任务 #95 / #107 的可复用版）。

输入是一个角色已经渲好的两组样音目录（`<out>/si`、`<out>/lora`，各带 `metrics.json` 与
`probe.jsonl`），每句用这个角色**自己的** 8 句台词（`--lines`，结构同
`tests/tts/data/<id>_v5_eval_lines.json`：id/scene/line_id/plain/tagged/zh）。

口径（同 #65 / #88 / #95）：
- 主指标 `sim_valid`：对 3 条留出验证音频的平均声纹余弦（由 v5_si_measure.py 算好，本脚本只读）。
- 漂移两列：1.5 s 窗口中位 <260 Hz 的段数（辅助，来自 metrics.json），外加本脚本重算的
  「最长连续 F0<260 Hz 有声帧时长（允许 ≤2 帧空隙）」作为「连续 1.5 s」的严格口径。
- 门禁（相对 ctrl）：整句 <200 Hz 条数、1.5 s 窗口 <200 Hz 段数、连续 ≥1.5 s 条数都不高于
  对照；单条 sim<0.6 的条数不多于对照（#95 起这么做：哭戏句在对照上也会掉到 0.6 以下）；
  漏字均值不比对照多 0.5；没有念出英文。
- 选点：过关里 sim_valid 最高；差 0.01 内取步数最少。

`--asr-metrics` 可以给一个或多个只做了 ASR 的 metrics.json（例如为了省时间只跑 seed 11 的
16 条/条件），按 wav 文件名把 `missing`/`english` 合并进分数表；表里会标注 ASR 是抽样。

用法：
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_pick_points.py \\
        --out tests/output/tts-v5-aemeath-20261218 \\
        --lines tests/tts/data/aemeath_v5_eval_lines.json \\
        --si-conds ctrl,p250,p500,p750,p1000,p1250,p1500 \\
        --lora-conds ctrl,l50e,l100e,l150e,l200e,l250e,l300e \\
        --raw-dir tts/irodori-v5/data/aemeath/raw \\
        --asr-metrics tests/output/tts-v5-aemeath-20261218/si_asr
"""
from __future__ import annotations

import argparse
import json
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
EVAL_DIR = HERE.parent
sys.path.insert(0, str(EVAL_DIR))
import numpy as np  # noqa: E402
import v5_ab_measure as AB  # noqa: E402

PROD_HZ = 260.0
MALE_HZ = 200.0
SIM_FLOOR = 0.6
MISSING_SLACK = 0.5
TIE = 0.01


def longest_below(path: Path, hz: float = PROD_HZ, gap_frames: int = 2) -> float:
    """Longest run of voiced frames with F0 below `hz`, allowing gaps of up to `gap_frames`."""
    f0, vflag, rms_db, hop_s, _dur = AB.frame_features(path)
    thr = float(np.nanmax(rms_db) - 30.0)
    voiced = vflag & (rms_db > thr)
    best = 0.0
    start = None
    last = None
    for i in range(len(f0)):
        value = f0[i]
        hit = bool(voiced[i]) and not np.isnan(value) and float(value) < hz
        if not hit:
            continue
        if start is None or (i - last - 1) > gap_frames:
            start = i
        last = i
        best = max(best, (last - start + 1) * hop_s)
    return round(best, 2)


def _runs_for(paths: list[Path], workers: int) -> dict[str, float]:
    """Longest <260 Hz run per file, spread over a few processes (librosa.pyin is slow)."""
    if workers <= 1 or len(paths) < 8:
        return {p.name: longest_below(p) for p in paths}
    import concurrent.futures as cf
    with cf.ProcessPoolExecutor(max_workers=workers) as pool:
        values = list(pool.map(longest_below, paths))
    return {p.name: v for p, v in zip(paths, values)}


def condition_runs(arm_dir: Path, conds: list[str], workers: int = 6) -> dict:
    cache = arm_dir / "continuous_f0_check.json"
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))
    metrics = json.loads((arm_dir / "metrics.json").read_text(encoding="utf-8"))
    method = ("最长连续 F0<260 Hz 有声帧时长（允许<=2 帧无声间隙）；每条件 8 句×seed 11/22/33")
    out = {"method": method, "conditions": {}}
    for cond in conds:
        rows = [r for r in metrics["rows"] if r["cond"] == cond]
        paths = [Path(r["dir"]) / r["file"] for r in rows]
        runs = _runs_for(paths, workers)
        values = list(runs.values())
        out["conditions"][cond] = {
            "n": len(values),
            "max_run_s": max(values) if values else 0.0,
            "runs_ge_1p5s_files": sum(1 for x in values if x >= 1.5),
            "runs_ge_1p0s_files": sum(1 for x in values if x >= 1.0),
        }
        print("[f0] %s %s max=%.2fs ge1.5=%d" % (
            arm_dir.name, cond, out["conditions"][cond]["max_run_s"],
            out["conditions"][cond]["runs_ge_1p5s_files"]), flush=True)
    cache.write_text(json.dumps(out, ensure_ascii=False, indent=1), encoding="utf-8")
    return out


def originals_runs(out: Path, wavs: list[Path], workers: int = 6) -> dict:
    cache = out / "originals_f0_check.json"
    if cache.is_file():
        return json.loads(cache.read_text(encoding="utf-8"))
    runs = _runs_for(wavs, workers)
    result = {
        "method": "全量原声每条最长连续 F0<260 Hz 有声帧时长（允许<=2 帧无声间隙）",
        "n": len(runs),
        "max_run_s": max(runs.values()) if runs else 0.0,
        "runs_ge_1p5s_files": sum(1 for x in runs.values() if x >= 1.5),
        "runs_ge_1p0s_files": sum(1 for x in runs.values() if x >= 1.0),
        "per_file": {k: v for k, v in sorted(runs.items(), key=lambda kv: -kv[1])[:10]},
    }
    cache.write_text(json.dumps(result, ensure_ascii=False, indent=1), encoding="utf-8")
    return result


def step_of(cond: str) -> int:
    m = re.fullmatch(r"[pl](\d+)e?", cond)
    return int(m.group(1)) if m else 10 ** 6


def merge_asr(rows: list[dict], asr_dirs: list[Path]) -> dict:
    """Return {file: (missing, english, asr)} from ASR-only metrics.json files."""
    merged: dict[str, dict] = {}
    for asr_dir in asr_dirs:
        path = Path(asr_dir) / "metrics.json"
        if not path.is_file():
            raise SystemExit("ASR metrics missing: %s" % path)
        data = json.loads(path.read_text(encoding="utf-8"))
        for row in data["rows"]:
            if "missing" not in row:
                continue
            merged[row["file"]] = {"missing": row["missing"],
                                   "english": row.get("english") or [],
                                   "asr": row.get("asr")}
    return merged


def table(arm_dir: Path, conds: list[str], runs: dict) -> dict:
    merged_path = arm_dir / "metrics_merged.json"
    metrics = json.loads(((merged_path if merged_path.is_file() else arm_dir / "metrics.json")
                         ).read_text(encoding="utf-8"))
    rows = metrics["rows"]
    ctrl_rows = [r for r in rows if r["cond"] == "ctrl"]
    ctrl_missing = [r["missing"] for r in ctrl_rows if "missing" in r]
    ctrl_missing_mean = float(np.mean(ctrl_missing)) if ctrl_missing else None
    ctrl_below = sum(1 for r in ctrl_rows if r["sim_valid"] < SIM_FLOOR)
    ctrl_mean = float(np.mean([r["sim_valid"] for r in ctrl_rows]))
    ctrl_whole = sum(1 for r in ctrl_rows if r.get("whole_male_drift"))
    ctrl_drift200 = sum(r["seg"]["drift_count"] for r in ctrl_rows)
    ctrl_cont15 = runs["conditions"]["ctrl"]["runs_ge_1p5s_files"]
    result = {}
    for cond in conds:
        rs = [r for r in rows if r["cond"] == cond]
        missing = [r["missing"] for r in rs if "missing" in r]
        english = sum(1 for r in rs if r.get("english"))
        missing_mean = round(float(np.mean(missing)), 2) if missing else None
        result[cond] = {
            "n": len(rs),
            "sim_valid_mean": round(float(np.mean([r["sim_valid"] for r in rs])), 4),
            "sim_valid_min": round(float(np.min([r["sim_valid"] for r in rs])), 4),
            "sim_train_mean": round(float(np.mean([r["sim_train"] for r in rs])), 4),
            "f0_median_mean": round(float(np.mean([r["f0_median"] for r in rs if r["f0_median"]])), 1),
            "drift_260_windows": sum(r["seg"]["drift_count_260"] for r in rs),
            "drift_200_windows": sum(r["seg"]["drift_count"] for r in rs),
            "whole_male_drift": sum(1 for r in rs if r.get("whole_male_drift")),
            "continuous_260_max_s": runs["conditions"][cond]["max_run_s"],
            "continuous_260_ge_1p5": runs["conditions"][cond]["runs_ge_1p5s_files"],
            "sim_below_floor": sum(1 for r in rs if r["sim_valid"] < SIM_FLOOR),
            "missing_mean": missing_mean,
            "missing_clips": len(missing),
            "missing_delta_vs_ctrl": (round(missing_mean - ctrl_missing_mean, 2)
                                      if missing_mean is not None and ctrl_missing_mean is not None
                                      else None),
            "english": english,
            "step": step_of(cond),
            "ctrl_sim_below_floor": ctrl_below,
            "ctrl_sim_valid_mean": round(ctrl_mean, 4),
            "ctrl_drift_200_windows": ctrl_drift200,
            "ctrl_continuous_260_ge_1p5": ctrl_cont15,
        }
        r = result[cond]
        r["pass"] = bool(r["whole_male_drift"] <= ctrl_whole
                         and r["drift_200_windows"] <= ctrl_drift200
                         and r["continuous_260_ge_1p5"] <= ctrl_cont15
                         and r["sim_below_floor"] <= ctrl_below
                         and (r["missing_delta_vs_ctrl"] is None
                              or r["missing_delta_vs_ctrl"] <= MISSING_SLACK)
                         and r["english"] == 0)
    result["_ctrl_missing_mean"] = (round(ctrl_missing_mean, 2)
                                    if ctrl_missing_mean is not None else None)
    result["_ctrl_sim_below_floor"] = ctrl_below
    result["_ctrl_sim_valid_mean"] = round(ctrl_mean, 4)
    result["_ctrl_drift_200_windows"] = ctrl_drift200
    result["_ctrl_continuous_260_ge_1p5"] = ctrl_cont15
    return result


def pick(table_res: dict, conds: list[str]) -> dict:
    passers = [c for c in conds if table_res[c]["pass"]]
    if not passers:
        return {"picked": None, "reason": "no condition passed the gate", "passers": []}
    best = max(passers, key=lambda c: table_res[c]["sim_valid_mean"])
    best_sim = table_res[best]["sim_valid_mean"]
    near = [c for c in passers if best_sim - table_res[c]["sim_valid_mean"] <= TIE]
    picked = min(near, key=lambda c: (table_res[c]["step"], -table_res[c]["sim_valid_mean"]))
    return {
        "picked": picked, "picked_sim": table_res[picked]["sim_valid_mean"],
        "best": best, "best_sim": best_sim, "within_tie": near,
        "passers": passers,
    }


def markdown(title: str, table_res: dict, conds: list[str]) -> str:
    lines = ["| 条件 | sim_valid 均值 | sim_train 均值 | F0 中位均值 Hz | 1.5s窗口中位<260 段数 "
             "| 最长连续<260 s | 单条 sim<0.6 | 漏字均值/句 | 念出英文 | 过关 |",
             "| --- | ---: | ---: | ---: | ---: | ---: | ---: | ---: | --- | --- |"]
    for cond in conds:
        r = table_res[cond]
        missing = "—" if r["missing_mean"] is None else "%.2f" % r["missing_mean"]
        lines.append("| %s | %.4f | %.4f | %.1f | %d | %.2f | %d | %s | %d | %s |" % (
            cond, r["sim_valid_mean"], r["sim_train_mean"], r["f0_median_mean"],
            r["drift_260_windows"], r["continuous_260_max_s"], r["sim_below_floor"],
            missing, r["english"], "过" if r["pass"] else "不过"))
    ctrl_missing = table_res["_ctrl_missing_mean"]
    return ("%s\n\n" % title + "\n".join(lines)
            + "\n\n对照音漏字均值（ctrl）%s/句；ctrl 单条 sim<0.6 的条数 %d（sim_valid %.4f）；"
              "漂移两列：1.5 s 窗口中位计数（辅助）与最长连续 <260 Hz（严格口径）。\n"
            % ("—" if ctrl_missing is None else "%.2f" % ctrl_missing,
               table_res["_ctrl_sim_below_floor"], table_res["_ctrl_sim_valid_mean"]))


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--out", required=True, help="角色输出目录（含 si/ 与 lora/）")
    ap.add_argument("--lines", required=True, help="该角色自己的 8 句台词 json")
    ap.add_argument("--si-conds", required=True, help="嵌入臂条件，如 ctrl,p250,...")
    ap.add_argument("--lora-conds", required=True, help="LoRA 臂条件，如 ctrl,l50e,...")
    ap.add_argument("--raw-dir", required=True, help="该角色原声目录（算原声漂移基线）")
    ap.add_argument("--asr-metrics", default="", help="逗号分隔：合并 missing/english 的 metrics 目录")
    ap.add_argument("--only", choices=("all", "si", "lora"), default="all")
    ap.add_argument("--workers", type=int, default=6, help="连续 F0 的进程数")
    ap.add_argument("--tag", default="")
    args = ap.parse_args()
    out = Path(args.out)
    si_conds = [c.strip() for c in args.si_conds.split(",") if c.strip()]
    lora_conds = [c.strip() for c in args.lora_conds.split(",") if c.strip()]
    asr_dirs = [Path(x.strip()) for x in args.asr_metrics.split(",") if x.strip()]
    lines = json.loads(Path(args.lines).read_text(encoding="utf-8"))
    n_lines = len(lines.get("sentences", []))

    si_dir, lora_dir = out / "si", out / "lora"
    for name, arm in (("si", si_dir), ("lora", lora_dir)):
        if args.only != "all" and args.only != name:
            continue
        metrics_path = arm / "metrics.json"
        if not metrics_path.is_file():
            raise SystemExit("metrics 不存在：%s" % metrics_path)
        if asr_dirs:
            data = json.loads(metrics_path.read_text(encoding="utf-8"))
            merged = merge_asr(data["rows"], asr_dirs)
            for row in data["rows"]:
                hit = merged.get(row["file"])
                if hit is None:
                    continue
                row["missing"] = hit["missing"]
                row["english"] = hit["english"]
                row["asr"] = hit["asr"]
            (arm / "metrics_merged.json").write_text(
                json.dumps(data, ensure_ascii=False, indent=1), encoding="utf-8")
            print("[merge] %s 合并 %d 行 ASR" % (arm.name, len(merged)), flush=True)

    si_runs = condition_runs(si_dir, si_conds, args.workers) if args.only != "lora" else None
    lora_runs = condition_runs(lora_dir, lora_conds, args.workers) if args.only != "si" else None
    originals = originals_runs(out, sorted(Path(args.raw_dir).glob("*.wav")), args.workers)

    si_table = table(si_dir, si_conds, si_runs) if si_runs else None
    si_pick = pick(si_table, [c for c in si_conds if c != "ctrl"]) if si_table else None
    lora_table = table(lora_dir, lora_conds, lora_runs) if lora_runs else None
    lora_pick = pick(lora_table, [c for c in lora_conds if c != "ctrl"]) if lora_table else None

    name = {"all": "selection.json", "si": "selection_si.json",
            "lora": "selection_lora.json"}[args.only]
    selection = {"tag": args.tag, "lines": str(Path(args.lines)), "n_lines": n_lines,
                 "asr_metrics": [str(d) for d in asr_dirs], "originals": originals}
    if si_table:
        selection["si"] = {"table": si_table, "pick": si_pick}
    if lora_table:
        selection["lora"] = {"table": lora_table, "pick": lora_pick}
    (out / name).write_text(json.dumps(selection, ensure_ascii=False, indent=1), encoding="utf-8")
    md = []
    if si_table:
        md.append(markdown("## 嵌入（Speaker Inversion）", si_table, si_conds))
        md.append("挑点：%s" % json.dumps(si_pick, ensure_ascii=False))
        md.append("")
    if lora_table:
        md.append(markdown("## LoRA + 选中嵌入", lora_table, lora_conds))
        md.append("挑点：%s" % json.dumps(lora_pick, ensure_ascii=False))
        md.append("")
    md.append("原声连续 <260 Hz：n=%d，最长 %.2f s，≥1.5 s 的文件 %d 条。" % (
        originals["n"], originals["max_run_s"], originals["runs_ge_1p5s_files"]))
    (out / "tables.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("\n".join(md))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
