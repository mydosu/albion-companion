# -*- coding: utf-8 -*-
"""中性句换标签：v5 到底听不听句内标签（2026-12-16，任务 #58）。

4 句内容中性的台词，只改**后半段**的标签，前半段永远是 `[calm, composed]`：

    文本 = "[calm, composed]" + first + (后半标签 or "") + second

6 种后半变体（含无标签对照）× 2 套参数 × 6 seed × 4 句 = 288 条：
    P1 = 默认（cfg-scale-tag 5、cfg-scale-speaker 5）
    P2 = tag 7、speaker 3（官方 docs/inference.md：标签被忽略时调到 6–7，同时降 speaker）
seed：11 / 22 / 33 / 44 / 55 / 66。

复用 `v5_ab.py` 的常量与 `GpuSampler`（不复制一份加载/显存采样代码）。

用法（v5 的 venv）：
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_tag_swap.py --selftest
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_tag_swap.py            # 渲染 288 条
    python tests/tts/eval/v5_tag_swap.py --blind                                      # 只做盲听包

产物（tests/output/tts-v5-tagswap-20261216/）：
    s<句>_<变体>_<参数>_seed<种子>.wav   288 条
    probe.jsonl                          每条的条件/时长/耗时/显存
    blind/b001.wav … b072.wav            盲听包（72 条，打乱命名）
    blind_key.json                       盲听包答案（在 blind/ 外面）
"""
from __future__ import annotations

import argparse
import csv
import json
import os
import random
import shutil
import sys
import time
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
TESTS = ROOT / "tests"
TTS = ROOT / "tts"
V5 = TTS / "irodori-v5"
sys.path.insert(0, str(HERE.parent))

import v5_ab as AB  # noqa: E402  复用 REF_DIR / strip_tags / GpuSampler / DEFAULT_CKPT

DEFAULT_DATA = TESTS / "tts" / "data" / "v5_tag_swap.json"
DEFAULT_OUT = TESTS / "output" / "tts-v5-tagswap-20261216"
TAGS_CSV = V5 / "docs" / "tags.csv"
BLIND_SEED = 20261216          # 打乱用的固定种子（可复现，不泄漏在 blind/ 里）
BLIND_MTIME = 1765900000       # 盲听包统一 mtime（2025-12-16 附近），避免按写入顺序看出答案


# ---------------------------------------------------------------- 文本与数据

def sentence_text(sentence: dict, variant: dict, prefix: str) -> str:
    """前半段用固定开头标签，后半段用变体标签（none 时什么都不加）。"""
    return "%s%s%s%s" % (prefix, sentence["first"],
                         variant["tag"] or "", sentence["second"])


def plain_sentence(sentence: dict) -> str:
    return sentence["first"] + sentence["second"]


def load(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def load_tiers(path: Path = TAGS_CSV) -> dict:
    """tags.csv → {小写词条: tier(int)}（上游词频表；tier 1 最常用）。"""
    tiers = {}
    with open(path, encoding="utf-8", newline="") as f:
        for row in csv.DictReader(f):
            tag = (row.get("tag") or "").strip().lower()
            try:
                tiers[tag] = int((row.get("tier") or "0").strip())
            except ValueError:
                continue
    return tiers


def tag_descriptors(tag: str) -> list[str]:
    """`[calm, composed]` → ["calm", "composed"]（按逗号/and 拆）。"""
    body = tag.strip().lstrip("[").rstrip("]")
    parts = []
    for chunk in body.replace(" and ", ",").split(","):
        chunk = chunk.strip().lower()
        if chunk:
            parts.append(chunk)
    return parts


# ---------------------------------------------------------------- 自检（不需要 GPU）

def selftest(data: dict) -> list[str]:
    """不需要 GPU：剥标签逐字等于原句、标签都在 tags.csv tier 1/2、盲听映射一一对应。"""
    problems: list[str] = []
    prefix = data["prefix_tag"]
    tiers = load_tiers()

    if len(data["sentences"]) != 4:
        problems.append("句子数 %d != 4" % len(data["sentences"]))
    if len(data["variants"]) != 6:
        problems.append("变体数 %d != 6" % len(data["variants"]))
    if [v["id"] for v in data["variants"]].count("none") != 1:
        problems.append("变体里必须恰好有一个 none（对照）")
    if sorted(data["seeds"]) != [11, 22, 33, 44, 55, 66]:
        problems.append("seeds 应为 11/22/33/44/55/66，实际 %r" % (data["seeds"],))
    if sorted(data["params"]) != ["P1", "P2"]:
        problems.append("参数应只有 P1/P2，实际 %r" % (sorted(data["params"]),))

    used_tags = [prefix] + [v["tag"] for v in data["variants"] if v["tag"]]
    for tag in used_tags:
        descs = tag_descriptors(tag)
        if not descs:
            problems.append("空标签：%r" % tag)
        for d in descs:
            tier = tiers.get(d)
            if tier is None:
                problems.append("标签词 %r（来自 %r）不在 tags.csv" % (d, tag))
            elif tier not in (1, 2):
                problems.append("标签词 %r 是 tier %d，不是 1/2" % (d, tier))

    # 剥标签后逐字等于原句；每个变体都要成立
    for s in data["sentences"]:
        want = plain_sentence(s)
        for v in data["variants"]:
            text = sentence_text(s, v, prefix)
            if AB.strip_tags(text) != want:
                problems.append("句%d/%s 剥标签后 != 原句\n  剥: %s\n  原: %s"
                                % (s["id"], v["id"], AB.strip_tags(text), want))
            if AB._ANY_ANGLE.search(text) or AB._SCOPED_TAG.search(text):
                problems.append("句%d/%s 里出现了 scoped 标签（这次只用 [..]）：%r"
                                % (s["id"], v["id"], text))

    # 288 个组合、文件名不重复
    names = set()
    for p in data["params"]:
        for s in data["sentences"]:
            for v in data["variants"]:
                for seed in data["seeds"]:
                    name = wav_name(s["id"], v["id"], p, seed)
                    if name in names:
                        problems.append("文件名重复：%s" % name)
                    names.add(name)
    if len(names) != 288:
        problems.append("组合数 %d != 288" % len(names))

    # 参考音：6 条都在
    for n in data["ref_wavs"]:
        if not (AB.REF_DIR / n).is_file():
            problems.append("参考音不存在：%s" % (AB.REF_DIR / n))

    # 盲听包映射：一一对应、数量和选择的 seed 对得上
    picks = blind_picks(data)
    if len(picks) != 72:
        problems.append("盲听包应 72 条，实际 %d" % len(picks))
    keys = {(p["sentence"], p["variant"], p["param"], p["seed"]) for p in picks}
    if len(keys) != len(picks):
        problems.append("盲听包有重复项：%d 条里只有 %d 个唯一组合" % (len(picks), len(keys)))
    for p in picks:
        if p["variant"] not in [v["id"] for v in data["variants"]]:
            problems.append("盲听包变体非法：%r" % (p["variant"],))
        if p["param"] not in data["params"]:
            problems.append("盲听包参数非法：%r" % (p["param"],))
    return problems


def wav_name(sid: int, variant: str, param: str, seed: int) -> str:
    return "s%d_%s_%s_seed%d.wav" % (sid, variant, param, seed)


def blind_picks(data: dict) -> list[dict]:
    """盲听包清单：P1 的 seed 11/22 + P2 的 seed 11，4 句 × 6 变体。"""
    picks = []
    for param, seeds in data["blind"].items():
        for seed in seeds:
            for s in data["sentences"]:
                for v in data["variants"]:
                    picks.append({"sentence": s["id"], "variant": v["id"],
                                  "param": param, "seed": int(seed)})
    return picks


# ---------------------------------------------------------------- 渲染

def render(data: dict, out_dir: Path, args, probes: list, meta: dict) -> None:
    sys.path.insert(0, str(V5))
    import torch
    from irodori_tts.inference_runtime import (
        InferenceRuntime, RuntimeKey, SamplingRequest, save_wav)

    key = RuntimeKey(
        checkpoint=str(Path(args.checkpoint).resolve()),
        model_device="cuda",
        codec_device=args.codec_device,
        model_precision="bf16",
        codec_precision="bf16",
        codec_repo="Aratako/Semantic-DACVAE-Japanese-32dim",
    )
    t_load = time.perf_counter()
    runtime = InferenceRuntime.from_key(key)
    meta["v5_load_seconds"] = round(time.perf_counter() - t_load, 2)
    meta["v5_after_load_allocated_mb"] = round(torch.cuda.memory_allocated() / 2**20, 1)

    refs = [str(AB.REF_DIR / n) for n in data["ref_wavs"]]
    sampler = AB.GpuSampler()
    sampler.start()
    t_all = time.perf_counter()
    try:
        for param, cfg in data["params"].items():
            for s in data["sentences"]:
                for seed in data["seeds"]:
                    for v in data["variants"]:
                        text = sentence_text(s, v, data["prefix_tag"])
                        req = SamplingRequest(
                            text=text, ref_wavs=refs, seed=int(seed),
                            cfg_scale_tag=float(cfg["cfg_scale_tag"]),
                            cfg_scale_speaker=float(cfg["cfg_scale_speaker"]),
                        )
                        t0 = time.perf_counter()
                        try:
                            result = runtime.synthesize(req, log_fn=None)
                        except Exception as e:
                            probes.append({"sentence": s["id"], "variant": v["id"],
                                           "param": param, "seed": seed,
                                           "failed": "%s: %s" % (type(e).__name__,
                                                                 str(e)[:300]),
                                           "text": text})
                            print("[tagswap] 失败 %s: %s" % (text[:20], e), flush=True)
                            continue
                        elapsed = time.perf_counter() - t0
                        name = wav_name(s["id"], v["id"], param, seed)
                        save_wav(str(out_dir / name), result.audio, result.sample_rate)
                        dur = float(result.audio.shape[-1]) / float(result.sample_rate)
                        probes.append({
                            "sentence": s["id"], "variant": v["id"], "param": param,
                            "seed": seed, "file": name, "text": text,
                            "tag": v["tag"], "cfg_scale_tag": cfg["cfg_scale_tag"],
                            "cfg_scale_speaker": cfg["cfg_scale_speaker"],
                            "used_seed": int(result.used_seed),
                            "sample_rate": int(result.sample_rate),
                            "seconds": round(dur, 3), "elapsed_s": round(elapsed, 3),
                            "ref_wavs": data["ref_wavs"],
                        })
            print("[tagswap] %s 完成（%d 条）" % (param, len(probes)), flush=True)
    finally:
        meta["v5_gpu_peak_smi_mb"] = sampler.stop()
        meta["v5_gpu_peak_torch_allocated_mb"] = round(
            torch.cuda.max_memory_allocated() / 2**20, 1)
        meta["total_render_seconds"] = round(time.perf_counter() - t_all, 1)
        runtime.unload()


# ---------------------------------------------------------------- 盲听包

def make_blind(data: dict, out_dir: Path) -> dict:
    """打乱 72 条成 b001…b072，答案写 blind_key.json（在 blind/ 外面）。"""
    import soundfile as sf
    import numpy as np

    picks = blind_picks(data)
    rng = random.Random(BLIND_SEED)
    rng.shuffle(picks)
    blind_dir = out_dir / "blind"
    if blind_dir.is_dir():
        shutil.rmtree(blind_dir)
    blind_dir.mkdir(parents=True)

    key = {}
    for i, p in enumerate(picks, start=1):
        src = out_dir / wav_name(p["sentence"], p["variant"], p["param"], p["seed"])
        if not src.is_file():
            raise SystemExit("盲听包源文件缺失：%s" % src)
        # 重新写一遍（soundfile 只写纯 PCM 头，没有 RIFF INFO/comment 这类元数据）
        audio, sr = sf.read(str(src), dtype="float32", always_2d=True)
        name = "b%03d.wav" % i
        sf.write(str(blind_dir / name), audio, sr, subtype="FLOAT")
        key[name] = {"sentence": p["sentence"], "variant": p["variant"],
                     "param": p["param"], "seed": p["seed"]}
    # 统一 mtime：按文件名排序看不出写入先后
    for name in key:
        os.utime(blind_dir / name, (BLIND_MTIME, BLIND_MTIME))
    os.utime(blind_dir, (BLIND_MTIME, BLIND_MTIME))
    return key


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="中性句换标签：v5 听不听标签")
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--checkpoint", default=str(AB.DEFAULT_CKPT))
    ap.add_argument("--codec-device", default="cuda", choices=("cuda", "cpu"))
    ap.add_argument("--selftest", action="store_true")
    ap.add_argument("--blind", action="store_true", help="只做盲听包（不需要 GPU）")
    ap.add_argument("--limit-seeds", type=int, default=0, help="冒烟：只跑前 N 个 seed")
    args = ap.parse_args()

    data = load(Path(args.data))
    problems = selftest(data)
    if args.selftest:
        for p in problems:
            print("[selftest] FAIL " + p)
        if problems:
            print("[selftest] %d 项不通过" % len(problems))
            return 1
        print("[selftest] OK：4 句剥标签逐字等于原句；标签词都在 tags.csv tier 1/2；"
              "288 个文件名唯一；盲听包 72 条映射一一对应")
        return 0
    if problems:
        for p in problems:
            print("[selftest] FAIL " + p, file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)

    if args.blind:
        key = make_blind(data, out_dir)
        (out_dir / "blind_key.json").write_text(
            json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
        print("[tagswap] 盲听包 %d 条 → %s；答案 → %s"
              % (len(key), out_dir / "blind", out_dir / "blind_key.json"))
        return 0

    if args.limit_seeds:
        data["seeds"] = data["seeds"][: args.limit_seeds]

    probe_path = out_dir / "probe.jsonl"
    probes = []
    if probe_path.is_file():  # 分次跑（例如先冒烟后全量）时合并记录，失败项丢掉重跑
        probes = [json.loads(l) for l in probe_path.read_text(encoding="utf-8").splitlines()
                  if l.strip()]
        probes = [p for p in probes if not p.get("failed")]
    meta_path = out_dir / "render_meta.json"
    meta = json.loads(meta_path.read_text(encoding="utf-8")) if meta_path.is_file() else {}
    meta["environment"] = {
        "script": str(HERE), "python": sys.executable,
        "python_version": sys.version.split()[0],
        "v5_dir": str(V5), "v5_commit": AB._git_head(V5),
        "checkpoint": str(Path(args.checkpoint)),
        "ref_wavs": data["ref_wavs"], "seeds": data["seeds"],
        "params": data["params"], "codec_device": args.codec_device,
    }

    try:
        import torch  # noqa: F401
        meta["torch_version"] = torch.__version__
        try:
            import transformers
            meta["transformers_version"] = transformers.__version__
        except Exception:
            pass
    except Exception as e:
        print("[tagswap] 这个 python 里没有 torch（要用 tts/irodori-v5/.venv）：%s" % e,
              file=sys.stderr)
        return 3

    render(data, out_dir, args, probes, meta)
    # 同 key 后写覆盖先写（先冒烟后全量时不会留下重复行）
    dedup = {}
    for p in probes:
        dedup[(p.get("param"), p.get("sentence"), p.get("variant"), p.get("seed"))] = p
    probes = list(dedup.values())
    probes.sort(key=lambda p: (p.get("param", ""), p.get("sentence", 0),
                               p.get("variant", ""), p.get("seed", 0)))
    with open(probe_path, "w", encoding="utf-8") as f:
        for p in probes:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")

    ok = [p for p in probes if not p.get("failed")]
    bad = [p for p in probes if p.get("failed")]
    print("\n[tagswap] 成功 %d 条，失败 %d 条 → %s" % (len(ok), len(bad), out_dir))
    for p in bad:
        print("  失败：%s" % p)
    return 0 if not bad else 4


if __name__ == "__main__":
    raise SystemExit(main())
