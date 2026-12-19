# -*- coding: utf-8 -*-
"""v5 挑点样音渲染：音色嵌入（Speaker Inversion）与 LoRA（2026-12-16，任务 #53 / #65）。

条件（每个条件 8 句 × 3 seed = 24 条）：
  ctrl        零训练 v5 + 6 条参考音（004/016/019/021/022/071，与 #51 同一批）
  p<步数>      音色嵌入单挂（--ref-embed <步数>.speaker.safetensors）
  l<步数>e     LoRA 该步 + 音色嵌入（--embed-step，默认第 1250 步）
  l<步数>r     LoRA 该步 + 那 6 条参考音
  b<步数>e     基线组合：旧 LoRA 第 <步数> 步 + 旧嵌入（--baseline-lora-dir /
                --baseline-embed，默认 outputs/albion_lora 第 100 步 + outputs/albion_si 第 1250 步）

台词用 #51 的 8 句无标签版本，seed 11/22/33，其余参数全用上游默认
（40 步、cfg_scale_speaker 5、independent），与 #51 的 B 臂同口径。

用法（v5 的 venv，要显卡）：
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_si_render.py --selftest
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_si_render.py --lora-steps 100,200,...
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_si_render.py \\
        --lora-steps 200,500 --conditions l200e,l500e,l200r,l500r --lora-arms er
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_si_render.py --duration-bias

产物：
    <out>/s<句>_<条件>_seed<种子>.wav
    <out>/probe.jsonl        每条一条记录（条件/句/seed/时长/耗时/参数）
    <out>/render_meta.json   运行元信息（环境、参考音、显存峰值、失败项）
    <out>/duration_bias.json --duration-bias 的结果（时长预测器对 5 条验证音频的预测/真值）
"""
from __future__ import annotations

import argparse
import json
import re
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
DEFAULT_SCENE_DATA = TESTS / "tts" / "data" / "v5_scene_lines.json"
DEFAULT_CKPT = V5 / "checkpoints" / "v5-Small" / "model.safetensors"
DEFAULT_CKPT_DIR = V5 / "outputs" / "albion_si"
DEFAULT_LORA_DIR = V5 / "outputs" / "albion_lora"
DEFAULT_EMBED_STEP = 1250
DEFAULT_BASELINE_LORA_DIR = V5 / "outputs" / "albion_lora"
DEFAULT_BASELINE_EMBED = V5 / "outputs" / "albion_si" / "checkpoint_0001250.speaker.safetensors"
DEFAULT_OUT = TESTS / "output" / "tts-v5-lora-20261216"

sys.path.insert(0, str(EVAL_DIR))
import v5_ab  # noqa: E402  只复用 GpuSampler / load_data / strip_tags

SEEDS = (11, 22, 33)
# #53 先测的 6 个点；两侧最好的点若是别的 250 步点，再用 --steps 补测。
MAIN_STEPS = (500, 1000, 1500, 2000, 2500, 3000)
# #65 的 LoRA 存点（每 100 步一个，1…800）。
LORA_STEPS = (100, 200, 300, 400, 500, 600, 700, 800)


def speaker_path(ckpt_dir: Path, step: int) -> Path:
    return ckpt_dir / ("checkpoint_%07d.speaker.safetensors" % step)


def lora_dir_for(lora_root: Path, step: int) -> Path:
    """LoRA 的存点目录（`checkpoint_<7 位步数>/`，上游 checkpoints.py）。"""
    return lora_root / ("checkpoint_%07d" % step)


def is_adapter_dir(path: Path) -> bool:
    return path.is_dir() and (path / "adapter_config.json").is_file()


def parse_condition(name: str) -> dict:
    """条件名 → 说话人/适配器来源。ctrl/p500/l100e/l100r 之外的写法是错误。"""
    if name == "ctrl":
        return {"kind": "ctrl", "ref_wavs": True}
    m = re.fullmatch(r"p(\d+)", name)
    if m:
        return {"kind": "embed", "step": int(m.group(1))}
    m = re.fullmatch(r"l(\d+)([er])", name)
    if m:
        return {"kind": "lora", "step": int(m.group(1)), "arm": m.group(2)}
    m = re.fullmatch(r"b(\d+)e", name)
    if m:
        return {"kind": "baseline", "step": int(m.group(1)), "arm": "e"}
    raise ValueError("未知条件名：%r" % name)


def conditions(
    ckpt_dir: Path,
    steps,
    lora_dir: Path | None = None,
    lora_steps=(),
    lora_arms: str = "e",
    embed_step: int = DEFAULT_EMBED_STEP,
    base_lora_dir: Path | None = None,
    base_lora_steps=(),
    base_embed: Path | None = None,
) -> list[tuple[str, dict]]:
    """[(条件名, SamplingRequest 参数)]，ctrl 在前，然后嵌入点、再 LoRA 点。"""
    out: list[tuple[str, dict]] = [("ctrl", {"ref_wavs": True})]
    for step in steps:
        out.append(("p%d" % step, {"ref_embed": str(speaker_path(ckpt_dir, step))}))
    if lora_steps and lora_dir is not None:
        lora_embed = str(speaker_path(ckpt_dir, embed_step))
        for step in lora_steps:
            for arm in lora_arms:
                kwargs = {"lora_adapter": str(lora_dir_for(lora_dir, step))}
                if arm == "e":
                    kwargs["ref_embed"] = lora_embed
                else:
                    kwargs["ref_wavs"] = True
                out.append(("l%d%s" % (step, arm), kwargs))
    if base_lora_steps and base_lora_dir is not None and base_embed is not None:
        for step in base_lora_steps:
            out.append(("b%de" % step, {
                "lora_adapter": str(lora_dir_for(base_lora_dir, step)),
                "ref_embed": str(base_embed),
            }))
    return out


# ---------------------------------------------------------------- 自检（不需要 GPU）

def selftest(data: dict, ckpt_dir: Path, steps, lora_dir: Path, lora_steps,
             lora_arms: str, embed_step: int, base_lora_dir: Path | None = None,
             base_lora_steps=(), base_embed: Path | None = None,
             ref_dir: Path = REF_DIR, expected_refs=None,
             text_field: str = "plain") -> list[str]:
    problems: list[str] = []
    sents = data.get("sentences", [])
    if len(sents) != 8:
        problems.append("句子数 %d != 8" % len(sents))
    for s in sents:
        if not s.get("plain") or not s["plain"].strip():
            problems.append("句%d 没有无标签文本" % s.get("id"))
        # plain 必须无标签（ASR 回读用它）；送进模型的是 --text-field 那一列，
        # 可以带 [..] / <..>，但也必须有可念的正文。
        if v5_ab.strip_tags(s["plain"]) != s["plain"]:
            problems.append("句%d 的 plain 里还有标签" % s["id"])
        text = s.get(text_field)
        if not isinstance(text, str) or not text.strip():
            problems.append("句%d 没有 %s 文本" % (s.get("id"), text_field))
        elif not v5_ab.strip_tags(text).strip():
            problems.append("句%d 的 %s 只有标签" % (s.get("id"), text_field))
    if len(SEEDS) != 3 or len(set(SEEDS)) != 3:
        problems.append("seed 应为 3 个互不相同的值：%r" % (SEEDS,))
    refs = data.get("ref_wavs", [])
    if expected_refs is not None and refs != list(expected_refs):
        problems.append("参考音不是 %r：%r" % (list(expected_refs), refs))
    if not refs:
        problems.append("没有参考音")
    for name in refs:
        if not (Path(ref_dir) / name).is_file():
            problems.append("参考音不存在：%s" % (Path(ref_dir) / name))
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

    # 条件名解析：五种写法都要认，别的要报错
    cases = {
        "ctrl": {"kind": "ctrl", "ref_wavs": True},
        "p1250": {"kind": "embed", "step": 1250},
        "l100e": {"kind": "lora", "step": 100, "arm": "e"},
        "l800r": {"kind": "lora", "step": 800, "arm": "r"},
        "b100e": {"kind": "baseline", "step": 100, "arm": "e"},
    }
    for name, expected in cases.items():
        try:
            got = parse_condition(name)
        except ValueError as e:
            problems.append("条件名 %r 解析失败：%s" % (name, e))
            continue
        if got != expected:
            problems.append("条件名 %r 解析成 %r，期望 %r" % (name, got, expected))
    for bad in ("l100", "l100x", "p", "x1", ""):
        try:
            parse_condition(bad)
            problems.append("非法条件名 %r 没被拒绝" % bad)
        except ValueError:
            pass

    # LoRA：存点目录、嵌入依赖、条件组合
    if lora_steps:
        if set(lora_arms) - {"e", "r"} or not lora_arms:
            problems.append("--lora-arms 只能是 e/r 的组合：%r" % lora_arms)
        if "e" in lora_arms:
            embed = speaker_path(ckpt_dir, embed_step)
            if not embed.is_file():
                problems.append("l*e 要用的嵌入不存在：%s" % embed)
        for step in lora_steps:
            path = lora_dir_for(lora_dir, step)
            if not is_adapter_dir(path):
                problems.append("LoRA 存点不是适配器目录：%s" % path)
    if base_lora_steps:
        if base_embed is None or not base_embed.is_file():
            problems.append("基线嵌入不存在：%s" % base_embed)
        for step in base_lora_steps:
            path = lora_dir_for(base_lora_dir, step)
            if not is_adapter_dir(path):
                problems.append("基线 LoRA 存点不是适配器目录：%s" % path)
    # 台词（推荐点用）：L01/L02 哭、L12 平静，都必须有带标签原文和英文风格描述
    if DEFAULT_SCENE_DATA.is_file():
        try:
            lines = scene_lines(["L01", "L02", "L12"], DEFAULT_SCENE_DATA)
        except SystemExit as e:
            lines = []
            problems.append("台词文件不对：%s" % e)
        for line in lines:
            if not line.get("ja_tagged", "").strip():
                problems.append("%s 没有 ja_tagged" % line.get("id"))
            if "[" not in line.get("ja_tagged", ""):
                problems.append("%s 的 ja_tagged 没有标签" % line.get("id"))
            if not line.get("style_en", "").strip():
                problems.append("%s 没有 style_en" % line.get("id"))
        try:
            scene_lines(["L99"], DEFAULT_SCENE_DATA)
            problems.append("不存在的台词 id 没被拒绝")
        except SystemExit:
            pass
    else:
        problems.append("台词文件不存在：%s" % DEFAULT_SCENE_DATA)

    built = conditions(ckpt_dir, steps, lora_dir, lora_steps, lora_arms, embed_step,
                       base_lora_dir, base_lora_steps, base_embed)
    names = [name for name, _ in built]
    if len(names) != len(set(names)):
        problems.append("条件名重复：%r" % names)
    if not built or built[0][0] != "ctrl":
        problems.append("ctrl 必须排在第一个条件")
    for name, kwargs in built:
        info = parse_condition(name)
        if info["kind"] == "ctrl" and not kwargs.get("ref_wavs"):
            problems.append("ctrl 没带参考音")
        if info["kind"] == "embed" and not kwargs.get("ref_embed"):
            problems.append("%s 没带 ref_embed" % name)
        if info["kind"] == "lora":
            if not kwargs.get("lora_adapter"):
                problems.append("%s 没带 lora_adapter" % name)
            # 每个条件只能有一个音色来源
            sources = [k for k in ("ref_wavs", "ref_embed") if kwargs.get(k)]
            if len(sources) != 1:
                problems.append("%s 的音色来源不唯一：%r" % (name, sources))
        if info["kind"] == "baseline":
            if not kwargs.get("lora_adapter"):
                problems.append("%s 没带 lora_adapter" % name)
            if not kwargs.get("ref_embed"):
                problems.append("%s 没带 ref_embed" % name)
            sources = [k for k in ("ref_wavs", "ref_embed") if kwargs.get(k)]
            if len(sources) != 1:
                problems.append("%s 的音色来源不唯一：%r" % (name, sources))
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

    refs = [str(Path(args.ref_dir) / n) for n in data["ref_wavs"]]
    conds = conditions(Path(args.ckpt_dir), args.steps, Path(args.lora_dir),
                       args.lora_steps, args.lora_arms, args.embed_step,
                       Path(args.baseline_lora_dir), args.baseline_lora_steps,
                       Path(args.baseline_embed))
    sampler = v5_ab.GpuSampler()
    sampler.start()
    try:
        for cond_name, speaker_args in conds:
            if args.conditions and cond_name not in args.conditions:
                continue
            for s in data["sentences"]:
                text = s.get(args.text_field) if args.text_field else None
                text = text or s["plain"]
                for seed in SEEDS:
                    kwargs = {"text": text, "seed": int(seed)}
                    if speaker_args.get("ref_wavs"):
                        kwargs["ref_wavs"] = refs
                    else:
                        kwargs["ref_embed"] = speaker_args["ref_embed"]
                    if speaker_args.get("lora_adapter"):
                        kwargs["lora_adapter"] = speaker_args["lora_adapter"]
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
                        "text": text,
                        "speaker_source": ("ref_wavs" if speaker_args.get("ref_wavs")
                                           else speaker_args["ref_embed"]),
                        "lora_adapter": speaker_args.get("lora_adapter"),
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


# ---------------------------------------------------------------- 时长偏差（时长预测器）

VALID_KEYS = ("002", "024", "037", "039", "070")


def duration_bias(args) -> int:
    """对 5 条验证音频：时长预测器给它们的原文（带标签）+ 第一条 style caption 预测的秒数
    除以真实秒数。条件：参考音对照、嵌入单挂、每个 l*e。

    写 <out>/duration_bias.json：{条件: {每条的预测/真实/比值, 总和比值}}。
    """
    sys.path.insert(0, str(V5))
    from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey, SamplingRequest

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    manifest = TTS / "irodori-v5" / "data" / "albion" / "valid.jsonl"
    rows = [json.loads(l) for l in manifest.read_text(encoding="utf-8").splitlines() if l.strip()]
    data = v5_ab.load_data(Path(args.data))
    refs = [str(Path(args.ref_dir) / n) for n in data["ref_wavs"]]

    key = RuntimeKey(
        checkpoint=str(Path(args.checkpoint).resolve()),
        model_device="cuda", codec_device="cuda",
        model_precision="bf16", codec_precision="bf16",
    )
    runtime = InferenceRuntime.from_key(key)
    conds = [("ctrl", {"ref_wavs": refs}),
             ("p%d" % args.embed_step,
              {"ref_embed": str(speaker_path(Path(args.ckpt_dir), args.embed_step))})]
    for step in args.lora_steps:
        conds.append(("l%de" % step, {
            "ref_embed": str(speaker_path(Path(args.ckpt_dir), args.embed_step)),
            "lora_adapter": str(lora_dir_for(Path(args.lora_dir), step)),
        }))
    if args.conditions:
        conds = [(n, k) for n, k in conds if n in args.conditions]

    result = {}
    try:
        for cond_name, speaker_args in conds:
            per_clip = []
            for row in rows:
                clip = Path(row["latent_path"]).stem
                if clip not in VALID_KEYS:
                    continue
                real = float(row["num_frames"]) / 25.0
                kwargs = {"text": row["text"], "style_caption": row["style_captions"][0]}
                kwargs.update(speaker_args)
                predicted = runtime.predict_seconds(SamplingRequest(**kwargs))
                per_clip.append({"clip": clip, "real_s": round(real, 3),
                                 "predicted_s": round(float(predicted), 3),
                                 "ratio": round(float(predicted) / real, 4)})
            total_pred = sum(c["predicted_s"] for c in per_clip)
            total_real = sum(c["real_s"] for c in per_clip)
            result[cond_name] = {
                "clips": per_clip,
                "sum_ratio": round(total_pred / total_real, 4),
                "mean_ratio": round(sum(c["ratio"] for c in per_clip) / len(per_clip), 4),
            }
            print("[bias] %-8s sum_ratio=%.4f" % (cond_name, result[cond_name]["sum_ratio"]),
                  flush=True)
    finally:
        runtime.unload()
    (out_dir / "duration_bias.json").write_text(
        json.dumps({"manifest": str(manifest), "embed_step": args.embed_step,
                    "conditions": result}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("[bias] 写好 %s" % (out_dir / "duration_bias.json"))
    return 0


def scene_lines(ids, path: Path) -> list[dict]:
    """v5_scene_lines.json 里的指定台词（ja_tagged + style_en）。"""
    lines = json.loads(path.read_text(encoding="utf-8"))
    by = {L["id"]: L for L in lines}
    missing = [i for i in ids if i not in by]
    if missing:
        raise SystemExit("台词不存在：%r（可选 %r）" % (missing, sorted(by)))
    return [by[i] for i in ids]


def render_scene(args) -> int:
    """推荐点渲 L01/L02/L12：ja_tagged + style_en，确认能出声、标签没被念出来。"""
    sys.path.insert(0, str(V5))
    from irodori_tts.inference_runtime import (
        InferenceRuntime, RuntimeKey, SamplingRequest, save_wav)

    out_dir = Path(args.out)
    scene_dir = Path(args.scene_dir) if args.scene_dir else out_dir / "scene"
    scene_dir.mkdir(parents=True, exist_ok=True)
    lines = scene_lines(args.scene_lines, path_of(args.scene_data))
    info = parse_condition(args.scene_cond)
    built = dict(conditions(Path(args.ckpt_dir), args.steps, Path(args.lora_dir),
                            args.lora_steps, args.lora_arms, args.embed_step,
                            Path(args.baseline_lora_dir), args.baseline_lora_steps,
                            Path(args.baseline_embed)))
    if args.scene_cond not in built:
        raise SystemExit("条件 %r 不在本次构建的条件里：%r"
                         % (args.scene_cond, sorted(built)))
    speaker_args = built[args.scene_cond]
    refs = [str(Path(args.ref_dir) / n) for n in v5_ab.load_data(Path(args.data))["ref_wavs"]]

    key = RuntimeKey(
        checkpoint=str(Path(args.checkpoint).resolve()),
        model_device="cuda", codec_device="cuda",
        model_precision="bf16", codec_precision="bf16",
    )
    runtime = InferenceRuntime.from_key(key)
    probes = []
    try:
        for line in lines:
            kwargs = {"text": line["ja_tagged"], "style_caption": line["style_en"],
                      "seed": int(args.scene_seed)}
            if speaker_args.get("ref_wavs"):
                kwargs["ref_wavs"] = refs
            else:
                kwargs["ref_embed"] = speaker_args["ref_embed"]
            if speaker_args.get("lora_adapter"):
                kwargs["lora_adapter"] = speaker_args["lora_adapter"]
            result = runtime.synthesize(SamplingRequest(**kwargs), log_fn=None)
            name = "%s_%s_seed%d.wav" % (line["id"], args.scene_cond, args.scene_seed)
            save_wav(str(scene_dir / name), result.audio, result.sample_rate)
            dur = float(result.audio.shape[-1]) / float(result.sample_rate)
            probes.append({"id": line["id"], "cond": args.scene_cond, "file": name,
                           "text": line["ja_tagged"], "style_caption": line["style_en"],
                           "seconds": round(dur, 3), "seed": int(args.scene_seed)})
            print("[scene] %-26s %5.2fs" % (name, dur), flush=True)
    finally:
        runtime.unload()
    (scene_dir / "probe.jsonl").write_text(
        "".join(json.dumps(p, ensure_ascii=False) + "\n" for p in probes), encoding="utf-8")
    print("[scene] 写好 %s" % (scene_dir / "probe.jsonl"))
    return 0


def path_of(value) -> Path:
    return value if isinstance(value, Path) else Path(str(value))


def main() -> int:
    ap = argparse.ArgumentParser(description="v5 挑点样音（音色嵌入 / LoRA）")
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--ref-dir", default=str(REF_DIR), help="参考音目录（默认 albion）")
    ap.add_argument("--ref-wavs", default="", help="覆盖数据文件里的 ref_wavs（逗号分隔）")
    ap.add_argument("--text-field", default="plain",
                    help="用数据文件里的哪一列当台词（plain/tagged；亲密句用 tagged）")
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--checkpoint", default=str(DEFAULT_CKPT))
    ap.add_argument("--ckpt-dir", default=str(DEFAULT_CKPT_DIR))
    ap.add_argument("--steps", default="", help="音色嵌入的点（逗号分隔；默认不渲）")
    ap.add_argument("--lora-dir", default=str(DEFAULT_LORA_DIR))
    ap.add_argument("--lora-steps", default="",
                    help="LoRA 的步数（逗号分隔），如 100,200,…,800")
    ap.add_argument("--lora-arms", default="e", help="e=LoRA+嵌入，r=LoRA+参考音，可写 er")
    ap.add_argument("--embed-step", type=int, default=DEFAULT_EMBED_STEP,
                    help="l*e 与时长偏差用的音色嵌入步数")
    ap.add_argument("--baseline-lora-dir", default=str(DEFAULT_BASELINE_LORA_DIR),
                    help="基线组合 b*e 的旧 LoRA 目录")
    ap.add_argument("--baseline-lora-steps", default="",
                    help="基线组合 b*e 的旧 LoRA 步数（逗号分隔，如 100）")
    ap.add_argument("--baseline-embed", default=str(DEFAULT_BASELINE_EMBED),
                    help="基线组合 b*e 的旧音色嵌入文件")
    ap.add_argument("--conditions", default="", help="只渲染这些条件（逗号分隔，ctrl/p1250/l100e…）")
    ap.add_argument("--duration-bias", action="store_true",
                    help="只算时长偏差（时长预测器 vs 5 条验证音频），不渲染")
    ap.add_argument("--scene-lines", default="",
                    help="用 --scene-cond 渲这些台词（逗号分隔，如 L01,L02,L12）")
    ap.add_argument("--scene-cond", default="", help="渲台词用的条件（如 l800e）")
    ap.add_argument("--scene-seed", type=int, default=44)
    ap.add_argument("--scene-dir", default="", help="台词 wav 的输出目录（默认 <out>/scene）")
    ap.add_argument("--scene-data", default=str(DEFAULT_SCENE_DATA))
    ap.add_argument("--selftest", action="store_true", help="不需要 GPU 的自检")
    args = ap.parse_args()
    args.steps = [int(x) for x in str(args.steps).split(",") if x.strip()]
    args.lora_steps = [int(x) for x in str(args.lora_steps).split(",") if x.strip()]
    args.baseline_lora_steps = [int(x) for x in str(args.baseline_lora_steps).split(",")
                                if x.strip()]
    args.conditions = {c.strip() for c in str(args.conditions).split(",") if c.strip()}
    args.scene_lines = [c.strip() for c in str(args.scene_lines).split(",") if c.strip()]

    data = v5_ab.load_data(Path(args.data))
    if args.ref_wavs:
        data["ref_wavs"] = [x.strip() for x in str(args.ref_wavs).split(",") if x.strip()]
    expected_refs = None if args.ref_wavs else [
        "004.wav", "016.wav", "019.wav", "021.wav", "022.wav", "071.wav"]
    problems = selftest(data, Path(args.ckpt_dir), args.steps, Path(args.lora_dir),
                        args.lora_steps, args.lora_arms, args.embed_step,
                        Path(args.baseline_lora_dir), args.baseline_lora_steps,
                        Path(args.baseline_embed),
                        ref_dir=Path(args.ref_dir), expected_refs=expected_refs,
                        text_field=args.text_field)
    if args.selftest:
        for p in problems:
            print("[selftest] FAIL " + p)
        if problems:
            print("[selftest] %d 项不通过" % len(problems))
            return 1
        print("[selftest] OK：8 句无标签文本、6 条参考音、%d 个嵌入点、%d 个 LoRA 存点（%s）、%d 个基线点"
              % (len(args.steps), len(args.lora_steps), args.lora_arms,
                 len(args.baseline_lora_steps)))
        return 0
    if problems:
        for p in problems:
            print("[selftest] FAIL " + p, file=sys.stderr)
        return 2
    if args.scene_lines:
        if not args.scene_cond:
            raise SystemExit("--scene-lines 要给 --scene-cond")
        return render_scene(args)
    if args.duration_bias:
        return duration_bias(args)

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    probe_path = out_dir / "probe.jsonl"
    rendering = {
        name for name, _ in conditions(
            Path(args.ckpt_dir), args.steps, Path(args.lora_dir), args.lora_steps,
            args.lora_arms, args.embed_step, Path(args.baseline_lora_dir),
            args.baseline_lora_steps, Path(args.baseline_embed))
        if not args.conditions or name in args.conditions
    }
    probes: list = []
    if probe_path.is_file():          # 分次补测：只丢掉这次要重渲的条件
        probes = [json.loads(l) for l in probe_path.read_text(encoding="utf-8").splitlines()
                  if l.strip()]
        probes = [p for p in probes if p.get("cond") not in rendering]

    meta = {}
    meta["environment"] = {
        "script": str(HERE), "python": sys.executable,
        "python_version": sys.version.split()[0],
        "checkpoint": str(Path(args.checkpoint)), "ckpt_dir": str(Path(args.ckpt_dir)),
        "lora_dir": str(Path(args.lora_dir)), "lora_steps": list(args.lora_steps),
        "lora_arms": args.lora_arms, "embed_step": args.embed_step,
        "baseline_lora_dir": str(Path(args.baseline_lora_dir)),
        "baseline_lora_steps": list(args.baseline_lora_steps),
        "baseline_embed": str(Path(args.baseline_embed)),
        "ref_dir": str(Path(args.ref_dir)),
        "text_field": args.text_field,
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
