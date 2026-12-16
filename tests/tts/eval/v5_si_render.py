# -*- coding: utf-8 -*-
"""音色嵌入（Speaker Inversion）挑点的样音渲染（2026-12-16，任务 #53）。

条件（每个条件 8 句 × 3 seed = 24 条）：
  ctrl   零训练 v5 + 6 条参考音（与 #51 同一批：004/016/019/021/022/071）
  p500 …  p3000  用训练出的 <step>.speaker.safetensors 代替参考音（--ref-embed）

台词用 #51 的 8 句无标签版本，seed 11/22/33，其余参数全用上游默认
（40 步、cfg_scale_speaker 5、independent），与 #51 的 B 臂同口径。

用法（v5 的 venv，要显卡）：
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_si_render.py --selftest
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_si_render.py

产物：
    <out>/s<句>_<条件>_seed<种子>.wav
    <out>/probe.jsonl        每条一条记录（条件/句/seed/时长/耗时/参数）
    <out>/render_meta.json   运行元信息（环境、参考音、显存峰值、失败项）
"""
from __future__ import annotations

import argparse
import json
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]                       # D:\AI\Wife
TESTS = ROOT / "tests"
TTS = ROOT / "tts"
V5 = TTS / "irodori-v5"
EVAL_DIR = HERE.parent
REF_DIR = TTS / "ref_audio" / "albion"
DEFAULT_DATA = TESTS / "tts" / "data" / "v5_ab_20261216.json"
DEFAULT_CKPT = V5 / "checkpoints" / "v5-Small" / "model.safetensors"
DEFAULT_CKPT_DIR = V5 / "outputs" / "albion_si"
DEFAULT_OUT = TESTS / "output" / "tts-v5-si-20261216"

sys.path.insert(0, str(EVAL_DIR))
import v5_ab  # noqa: E402  只复用 GpuSampler / load_data / strip_tags

SEEDS = (11, 22, 33)
# 先测这 6 个点；两侧最好的点若是别的 250 步点，再用 --steps 补测。
MAIN_STEPS = (500, 1000, 1500, 2000, 2500, 3000)


def speaker_path(ckpt_dir: Path, step: int) -> Path:
    return ckpt_dir / ("checkpoint_%07d.speaker.safetensors" % step)


def conditions(ckpt_dir: Path, steps) -> list[tuple[str, dict]]:
    """[(条件名, SamplingRequest 的说话人参数)]，ctrl 在前。"""
    out: list[tuple[str, dict]] = [("ctrl", {"ref_wavs": True})]
    for step in steps:
        path = speaker_path(ckpt_dir, step)
        out.append(("p%d" % step, {"ref_embed": str(path)}))
    return out


# ---------------------------------------------------------------- 自检（不需要 GPU）

def selftest(data: dict, ckpt_dir: Path, steps) -> list[str]:
    problems: list[str] = []
    sents = data.get("sentences", [])
    if len(sents) != 8:
        problems.append("句子数 %d != 8" % len(sents))
    for s in sents:
        if not s.get("plain") or not s["plain"].strip():
            problems.append("句%d 没有无标签文本" % s.get("id"))
        # 送进模型的是无标签文本：不能再出现 [..] 或 <..>
        if v5_ab.strip_tags(s["plain"]) != s["plain"]:
            problems.append("句%d 的 plain 里还有标签" % s["id"])
    if len(SEEDS) != 3 or len(set(SEEDS)) != 3:
        problems.append("seed 应为 3 个互不相同的值：%r" % (SEEDS,))
    refs = data.get("ref_wavs", [])
    if refs != ["004.wav", "016.wav", "019.wav", "021.wav", "022.wav", "071.wav"]:
        problems.append("参考音不是 #51 的 6 条：%r" % (refs,))
    for name in refs:
        if not (REF_DIR / name).is_file():
            problems.append("参考音不存在：%s" % name)
    if len(MAIN_STEPS) != 6:
        problems.append("主测点应为 6 个")
    for step in steps:
        path = speaker_path(ckpt_dir, step)
        if not path.is_file():
            problems.append("嵌入不存在：%s" % path)
        elif path.stat().st_size < 1024:
            problems.append("嵌入文件太小，可能没写全：%s" % path)
    if not DEFAULT_CKPT.is_file():
        problems.append("底模不存在：%s" % DEFAULT_CKPT)
    return problems


# ---------------------------------------------------------------- 渲染

def render(data: dict, out_dir: Path, args, probes: list, meta: dict) -> None:
    sys.path.insert(0, str(V5))
    import torch
    from irodori_tts.inference_runtime import (
        InferenceRuntime, RuntimeKey, SamplingRequest, save_wav)

    key = RuntimeKey(
        checkpoint=str(Path(args.checkpoint).resolve()),
        model_device="cuda",
        codec_device="cuda",
        model_precision="bf16",
        codec_precision="bf16",
    )
    t_load = time.perf_counter()
    runtime = InferenceRuntime.from_key(key)
    meta["v5_load_seconds"] = round(time.perf_counter() - t_load, 2)
    meta["after_load_allocated_mb"] = round(torch.cuda.memory_allocated() / 2**20, 1)
    torch.cuda.reset_peak_memory_stats()

    refs = [str(REF_DIR / n) for n in data["ref_wavs"]]
    conds = conditions(Path(args.ckpt_dir), args.steps)
    sampler = v5_ab.GpuSampler()
    sampler.start()
    try:
        for cond_name, speaker_args in conds:
            if args.conditions and cond_name not in args.conditions:
                continue
            for s in data["sentences"]:
                for seed in SEEDS:
                    kwargs = {"text": s["plain"], "seed": int(seed)}
                    if speaker_args.get("ref_wavs"):
                        kwargs["ref_wavs"] = refs
                    else:
                        kwargs["ref_embed"] = speaker_args["ref_embed"]
                    req = SamplingRequest(**kwargs)
                    t0 = time.perf_counter()
                    try:
                        result = runtime.synthesize(req, log_fn=None)
                    except Exception as e:      # 单条失败不打断整批
                        probes.append({"cond": cond_name, "sentence": s["id"], "seed": seed,
                                       "failed": "%s: %s" % (type(e).__name__, str(e)[:300])})
                        print("[si] 失败 %s 句%d seed%d: %s" % (cond_name, s["id"], seed, e),
                              flush=True)
                        continue
                    elapsed = time.perf_counter() - t0
                    name = "s%d_%s_seed%d.wav" % (s["id"], cond_name, seed)
                    save_wav(str(out_dir / name), result.audio, result.sample_rate)
                    dur = float(result.audio.shape[-1]) / float(result.sample_rate)
                    probes.append({
                        "cond": cond_name, "sentence": s["id"], "seed": seed, "file": name,
                        "text": s["plain"], "speaker_source": (
                            "ref_wavs" if speaker_args.get("ref_wavs")
                            else speaker_args["ref_embed"]),
                        "used_seed": int(result.used_seed),
                        "sample_rate": int(result.sample_rate),
                        "seconds": round(dur, 3), "elapsed_s": round(elapsed, 3),
                        "cfg_scale_speaker": req.cfg_scale_speaker,
                    })
                    print("[si] %-26s %5.2fs 音频 耗时 %5.2fs" % (name, dur, elapsed), flush=True)
    finally:
        meta["gpu_peak_smi_mb"] = sampler.stop()
        meta["gpu_peak_torch_allocated_mb"] = round(
            torch.cuda.max_memory_allocated() / 2**20, 1)
        runtime.unload()


def main() -> int:
    ap = argparse.ArgumentParser(description="音色嵌入挑点样音")
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--checkpoint", default=str(DEFAULT_CKPT))
    ap.add_argument("--ckpt-dir", default=str(DEFAULT_CKPT_DIR))
    ap.add_argument("--steps", default=",".join(str(s) for s in MAIN_STEPS),
                    help="用哪些 checkpoint<step>.speaker.safetensors，逗号分隔")
    ap.add_argument("--conditions", default="", help="只渲染这些条件（逗号分隔，ctrl/p500…）")
    ap.add_argument("--selftest", action="store_true", help="不需要 GPU 的自检")
    args = ap.parse_args()
    args.steps = [int(x) for x in str(args.steps).split(",") if x.strip()]
    args.conditions = {c.strip() for c in str(args.conditions).split(",") if c.strip()}

    data = v5_ab.load_data(Path(args.data))
    problems = selftest(data, Path(args.ckpt_dir), args.steps)
    if args.selftest:
        for p in problems:
            print("[selftest] FAIL " + p)
        if problems:
            print("[selftest] %d 项不通过" % len(problems))
            return 1
        print("[selftest] OK：8 句无标签文本、6 条参考音、%d 个嵌入文件都在" % len(args.steps))
        return 0
    if problems:
        for p in problems:
            print("[selftest] FAIL " + p, file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    probe_path = out_dir / "probe.jsonl"
    probes: list = []
    rendering = {c for c, _ in conditions(Path(args.ckpt_dir), args.steps)
                 if not args.conditions or c in args.conditions}
    if probe_path.is_file():          # 分次补测：只丢掉这次要重渲的条件
        probes = [json.loads(l) for l in probe_path.read_text(encoding="utf-8").splitlines()
                  if l.strip()]
        probes = [p for p in probes if p.get("cond") not in rendering]

    meta = {}
    meta["environment"] = {
        "script": str(HERE), "python": sys.executable,
        "python_version": sys.version.split()[0],
        "checkpoint": str(Path(args.checkpoint)), "ckpt_dir": str(Path(args.ckpt_dir)),
        "ref_wavs": data["ref_wavs"], "seeds": list(SEEDS),
        "cfg_scale_speaker": 5.0, "num_steps": 40,
    }
    render(data, out_dir, args, probes, meta)

    probes.sort(key=lambda p: (p.get("cond", ""), p.get("sentence", 0), p.get("seed", 0)))
    probe_path.write_text("".join(json.dumps(p, ensure_ascii=False) + "\n" for p in probes),
                          encoding="utf-8")
    (out_dir / "render_meta.json").write_text(json.dumps(meta, ensure_ascii=False, indent=1),
                                              encoding="utf-8")
    bad = [p for p in probes if p.get("failed")]
    print("\n[si] 成功 %d 条，失败 %d 条 → %s" % (len(probes) - len(bad), len(bad), out_dir))
    for p in bad:
        print("  失败：%s 句%s seed%s %s" % (p.get("cond"), p.get("sentence"), p.get("seed"),
                                            p.get("failed")))
    return 0 if not bad else 4


if __name__ == "__main__":
    raise SystemExit(main())
