# -*- coding: utf-8 -*-
"""v5 情感句内标签 A/B/C/D 对比样音渲染器（2026-12-16）。

四臂（同 8 句 × 2 seed，共 64 条）：
  A = 生产 v4.1（:9889 的 /v2/render，caption_mode=free、cfg 3.0，
      描述用 voice_caption.compose_caption(场景, "normal")，无标签文本）
  B = v5，无标签（cfg-scale-speaker 5，默认）
  C = v5，带标签（cfg-scale-speaker 5）
  D = v5，带标签（cfg-scale-speaker 3）
v5 其余参数全用上游默认（40 步、cfg_guidance_mode=independent、ref_wavs 多参考音）。

用法（v5 的 venv；A 臂需要 :9889 临时起来，v5 与 v4.1 不要同时占显存）：
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_ab.py --selftest
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_ab.py --arms BCD
    tts/irodori-v5/.venv/Scripts/python.exe tests/tts/eval/v5_ab.py --arms A

产物：
    <out>/s<句号>_<臂>_seed<种子>.wav     64 条样音
    <out>/probe.jsonl                    每条的臂/句/seed/文本/时长/耗时/参数
    <out>/render_meta.json               运行元信息（环境、参考音、显存峰值、失败项）
"""
from __future__ import annotations

import argparse
import base64
import io
import json
import os
import re
import sys
import threading
import time
import urllib.request
import wave
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]                       # D:\AI\Wife
TESTS = ROOT / "tests"
TTS = ROOT / "tts"
PROD_IRODORI = TTS / "irodori"               # 生产 v4.1（只读引用 voice_caption）
V5 = TTS / "irodori-v5"                      # v5 独立环境
REF_DIR = TTS / "ref_audio" / "albion"
DEFAULT_DATA = TESTS / "tts" / "data" / "v5_ab_20261216.json"
DEFAULT_OUT = TESTS / "output" / "tts-v5-ab-20261216"
DEFAULT_CKPT = V5 / "checkpoints" / "v5-Small" / "model.safetensors"
DEFAULT_SERVER = os.environ.get("ALBION_IRODORI_URL", "http://127.0.0.1:9889")

# v5 的七种 scoped 标签（上游 README）；别的 <...> 一律当写错了。
SCOPED_TAGS = ("soft", "whisper", "slow", "fast", "forceful", "emphasis", "stress")
_FREE_TAG = re.compile(r"\[[^\[\]]*\]")
_SCOPED_TAG = re.compile(r"</?(?:%s)>" % "|".join(SCOPED_TAGS))
_ANY_ANGLE = re.compile(r"</?[a-zA-Z][^<>]*>")

ARMS = {
    "A": "v4.1 生产（:9889 free caption, cfg 3.0）",
    "B": "v5 无标签（speaker cfg 5）",
    "C": "v5 带标签（speaker cfg 5）",
    "D": "v5 带标签（speaker cfg 3）",
}

# A 臂的 cfg 固定 3.0（任务口径），场景→族用生产 voice_caption.SCENE_FAMILY。
A_CFG = 3.0
A_CAPTION_LEVEL = "normal"


# ---------------------------------------------------------------- 标签与文本工具

def strip_tags(text: str) -> str:
    """去掉所有标签后的口语文本（只用于自检/测量，不送模型）。"""
    return _SCOPED_TAG.sub("", _FREE_TAG.sub("", text))


def spoken_index(text: str, anchor: str) -> int:
    """``anchor`` 在去掉标签后的文本里的字符位置（-1 = 没找到）。"""
    plain = strip_tags(text)
    i = plain.find(anchor)
    return i


def split_anchor(sentence: dict, tagged: bool):
    """该句的转折锚点：返回 (原样 anchor, 去掉标签后的 anchor)。"""
    turn = sentence.get("turn")
    if not turn:
        return None
    key = "tagged_after" if tagged else "plain_after"
    anchor = turn[key]
    return anchor, strip_tags(anchor)


def load_data(path: Path) -> dict:
    with open(path, encoding="utf-8") as f:
        return json.load(f)


def a_unit(sentence: dict, seed: int, voice_caption_mod) -> dict:
    scene = sentence["scene"]
    return {
        "text": sentence["plain"],
        "family": voice_caption_mod.SCENE_FAMILY[scene],
        "caption": voice_caption_mod.compose_caption(scene, A_CAPTION_LEVEL),
        "cfg": A_CFG,
        "caption_mode": "free",
        "seed": int(seed),
    }


# ---------------------------------------------------------------- 自检（不需要 GPU）

def selftest(data: dict, check_audio: bool = True) -> list[str]:
    """最小自检：8 句标签剥离后逐字等于无标签文本；标签/场景/参考音/转折锚都合法。

    返回问题列表（空 = 通过）。不 import torch / 不加载模型。
    """
    problems: list[str] = []
    if len(data.get("sentences", [])) != 8:
        problems.append("句子数 %d != 8" % len(data.get("sentences", [])))
    if sorted(data.get("seeds", [])) != [11, 22]:
        problems.append("seeds 应为 [11, 22]，实际 %r" % (data.get("seeds"),))

    sys.path.insert(0, str(PROD_IRODORI))
    import voice_caption as VC  # 只用纯函数，无第三方依赖

    for s in data["sentences"]:
        sid = s["id"]
        plain, tagged = s["plain"], s["tagged"]
        got = strip_tags(tagged)
        if got != plain:
            problems.append("句%d 标签剥离后 != plain\n  剥: %s\n  原: %s" % (sid, got, plain))
        if _FREE_TAG.search(tagged) is None:
            problems.append("句%d 带标签文本里没有任何 [..] 标签" % sid)
        # 标签内容：英文小写（不允许日文/中文/大写），scoped 标签必须在白名单里
        for m in _FREE_TAG.finditer(tagged):
            body = m.group(0)[1:-1]
            if not body.strip():
                problems.append("句%d 空标签 []" % sid)
            if not body.isascii():
                problems.append("句%d 标签不是英文：%r" % (sid, m.group(0)))
            elif body.strip() != body.strip().lower():
                problems.append("句%d 标签含大写：%r" % (sid, m.group(0)))
        for m in _ANY_ANGLE.finditer(tagged):
            name = m.group(0).strip("<>").lstrip("/")
            if name not in SCOPED_TAGS:
                problems.append("句%d 非法 scoped 标签：%r" % (sid, m.group(0)))
        # 场景必须能拼出合法描述，族也必须存在
        if s["scene"] not in VC.SCENE_FAMILY:
            problems.append("句%d 未知场景 %r" % (sid, s["scene"]))
        else:
            cap = VC.compose_caption(s["scene"], A_CAPTION_LEVEL)
            if VC.validate_caption(cap):
                problems.append("句%d A 臂描述非法：%s（%s）" % (sid, cap, VC.validate_caption(cap)))
        # 转折锚：plain 与 tagged 的口语文本里都必须唯一出现
        turn = s.get("turn")
        if turn:
            for key, tagged_side in (("plain_after", False), ("tagged_after", True)):
                anchor = turn[key]
                if anchor not in (tagged if tagged_side else plain):
                    problems.append("句%d %s 锚点 %r 不在文本里" % (sid, key, anchor))
            i_plain = spoken_index(plain, strip_tags(turn["plain_after"]))
            i_tag = spoken_index(tagged, strip_tags(turn["tagged_after"]))
            if i_plain < 0 or i_tag < 0:
                problems.append("句%d 转折锚剥标签后找不到（%r / %r）"
                                % (sid, strip_tags(turn["plain_after"]),
                                   strip_tags(turn["tagged_after"])))
            elif i_plain != i_tag:
                problems.append("句%d 转折点口语位置不一致：plain=%d tagged=%d"
                                % (sid, i_plain, i_tag))

    # 参考音：5–8 条、合计 40–60 秒、不含留作验证的 5 条
    refs = data.get("ref_wavs", [])
    if not 5 <= len(refs) <= 8:
        problems.append("参考音条数 %d 不在 5–8" % len(refs))
    banned = set(data.get("ref_excluded_valid", []))
    for name in refs:
        if name in banned:
            problems.append("参考音 %s 在留作验证的 5 条里" % name)
        if not (REF_DIR / name).is_file():
            problems.append("参考音不存在：%s" % (REF_DIR / name))
    if check_audio and all((REF_DIR / n).is_file() for n in refs):
        total = 0.0
        for name in refs:
            with wave.open(str(REF_DIR / name)) as w:
                total += w.getnframes() / w.getframerate()
        data["_ref_seconds"] = round(total, 2)
        if not 40.0 <= total <= 60.0:
            problems.append("参考音合计 %.1f 秒，不在 40–60" % total)
    return problems


# ---------------------------------------------------------------- 显存采样

class GpuSampler(threading.Thread):
    """后台每 0.5 s 记一次 nvidia-smi 的显存占用，给渲染报峰值。"""

    def __init__(self, interval=0.5):
        super().__init__(daemon=True)
        self.interval = interval
        self.peak = None
        self.samples: list[int] = []
        self._stop_event = threading.Event()

    def _read(self):
        import subprocess
        out = subprocess.run(
            ["nvidia-smi", "--query-gpu=memory.used", "--format=csv,noheader,nounits"],
            capture_output=True, text=True, timeout=10)
        vals = [int(x.strip()) for x in out.stdout.splitlines() if x.strip().isdigit()]
        return max(vals) if vals else None

    def run(self):
        while not self._stop_event.is_set():
            try:
                v = self._read()
                if v is not None:
                    self.samples.append(v)
                    self.peak = v if self.peak is None else max(self.peak, v)
            except Exception:
                pass
            self._stop_event.wait(self.interval)

    def stop(self):
        self._stop_event.set()
        self.join(timeout=5)
        return self.peak


# ---------------------------------------------------------------- v5 渲染（上游 Python 接口）

def render_v5(data: dict, out_dir: Path, args, probes: list, meta: dict) -> None:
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
    torch.cuda.reset_peak_memory_stats()
    meta["v5_after_load_allocated_mb"] = round(torch.cuda.memory_allocated() / 2**20, 1)

    refs = [str(REF_DIR / n) for n in data["ref_wavs"]]
    sampler = GpuSampler()
    sampler.start()
    try:
        for s in data["sentences"]:
            for seed in data["seeds"]:
                for arm in ("B", "C", "D"):
                    if arm not in args.arms:
                        continue
                    tagged = arm in ("C", "D")
                    text = s["tagged"] if tagged else s["plain"]
                    speaker_cfg = 3.0 if arm == "D" else 5.0
                    req = SamplingRequest(
                        text=text,
                        ref_wavs=refs,
                        seed=int(seed),
                        cfg_scale_speaker=speaker_cfg,
                    )
                    t0 = time.perf_counter()
                    try:
                        result = runtime.synthesize(req, log_fn=None)
                    except Exception as e:  # 单条失败不打断整批，写进 probe
                        probes.append({"arm": arm, "sentence": s["id"], "seed": seed,
                                       "failed": "%s: %s" % (type(e).__name__, str(e)[:300]),
                                       "text": text})
                        print("[v5] 失败 %s 句%d seed%d: %s" % (arm, s["id"], seed, e),
                              flush=True)
                        continue
                    elapsed = time.perf_counter() - t0
                    name = "s%d_%s_seed%d.wav" % (s["id"], arm, seed)
                    save_wav(str(out_dir / name), result.audio, result.sample_rate)
                    dur = float(result.audio.shape[-1]) / float(result.sample_rate)
                    probes.append({
                        "arm": arm, "sentence": s["id"], "seed": seed, "file": name,
                        "tagged": tagged, "text": text, "plain": s["plain"],
                        "scene": s["scene"], "cfg_scale_speaker": speaker_cfg,
                        "used_seed": int(result.used_seed), "sample_rate": int(result.sample_rate),
                        "seconds": round(dur, 3), "elapsed_s": round(elapsed, 3),
                        "total_to_decode": round(float(result.total_to_decode), 3),
                        "stage_timings": [[n, round(float(t), 3)] for n, t in result.stage_timings],
                        "ref_wavs": data["ref_wavs"],
                        "messages": list(result.messages)[:8],
                    })
                    print("[v5] %-28s %5.2fs 音频 %5.2fs 耗时 %5.2fs" % (
                        name, dur, elapsed, elapsed), flush=True)
    finally:
        peak = sampler.stop()
        meta["v5_gpu_peak_smi_mb"] = peak
        meta["v5_gpu_peak_torch_allocated_mb"] = round(
            torch.cuda.max_memory_allocated() / 2**20, 1)
        runtime.unload()


# ---------------------------------------------------------------- A 臂（生产 :9889）

def _post_sse(url, body, timeout=180):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    audio, events = b"", {}
    with urllib.request.urlopen(req, timeout=timeout) as r:
        name = None
        for raw in r:
            line = raw.decode("utf-8", "ignore").rstrip("\r\n")
            if line.startswith("event:"):
                name = line[6:].strip()
                events[name] = events.get(name, 0) + 1
            elif line.startswith("data:") and name == "audio_chunk":
                audio += base64.b64decode(json.loads(line[5:].strip()).get("audio_base64") or "")
    return audio, events


def render_a(data: dict, out_dir: Path, args, probes: list, meta: dict) -> None:
    """A 臂照 tests/tts/eval/ab_emotion.py 的调法：/v2/render/open + /v2/render + close。"""
    sys.path.insert(0, str(PROD_IRODORI))
    import voice_caption as VC
    base = args.server.rstrip("/")
    run_id = "v5ab%04x" % (os.getpid() & 0xFFFF)
    voice = "albion"
    sampler = GpuSampler()
    sampler.start()
    try:
        for s in data["sentences"]:
            for seed in data["seeds"]:
                unit_body = a_unit(s, seed, VC)
                sid = "%s-s%d-%d" % (run_id, s["id"], seed)
                t0 = time.perf_counter()
                try:
                    opened = json.loads(_http_post(base + "/v2/render/open", {"voice": voice}))
                    address = {"session_id": opened["session_id"],
                               "generation": opened["generation"]}
                    unit = dict(unit_body, unit_id="%s:0" % sid, sub_index=0,
                                scene_id=s["id"])
                    blob, events = _post_sse(base + "/v2/render", dict(
                        address, plan_version=2, voice=voice, format="wav", units=[unit]))
                    _http_post(base + "/v2/render/close", address)
                except Exception as e:
                    probes.append({"arm": "A", "sentence": s["id"], "seed": seed,
                                   "failed": "%s: %s" % (type(e).__name__, str(e)[:300]),
                                   "text": unit_body["text"]})
                    print("[A] 失败 句%d seed%d: %s" % (s["id"], seed, e), flush=True)
                    continue
                elapsed = time.perf_counter() - t0
                if not events.get("audio_chunk"):
                    probes.append({"arm": "A", "sentence": s["id"], "seed": seed,
                                   "failed": "no audio_chunk: %s" % events,
                                   "text": unit_body["text"]})
                    continue
                with wave.open(io.BytesIO(blob)) as w:
                    dur = w.getnframes() / w.getframerate()
                    sr = w.getframerate()
                name = "s%d_A_seed%d.wav" % (s["id"], seed)
                with open(out_dir / name, "wb") as f:
                    f.write(blob)
                probes.append({
                    "arm": "A", "sentence": s["id"], "seed": seed, "file": name,
                    "tagged": False, "text": unit_body["text"], "plain": s["plain"],
                    "scene": s["scene"], "family": unit_body["family"],
                    "caption": unit_body["caption"], "cfg": unit_body["cfg"],
                    "caption_mode": "free", "used_seed": int(seed),
                    "sample_rate": int(sr), "seconds": round(dur, 3),
                    "elapsed_s": round(elapsed, 3),
                })
                print("[A] %-28s %5.2fs 音频 %5.2fs 耗时 %5.2fs" % (
                    name, dur, elapsed, elapsed), flush=True)
    finally:
        meta["a_gpu_peak_smi_mb"] = sampler.stop()


def _http_post(url, body, timeout=30):
    req = urllib.request.Request(url, data=json.dumps(body).encode("utf-8"),
                                 headers={"Content-Type": "application/json"})
    with urllib.request.urlopen(req, timeout=timeout) as r:
        return r.read().decode("utf-8")


# ---------------------------------------------------------------- main

def main() -> int:
    ap = argparse.ArgumentParser(description="v5 句内标签 A/B/C/D 对比样音")
    ap.add_argument("--data", default=str(DEFAULT_DATA))
    ap.add_argument("--out", default=str(DEFAULT_OUT))
    ap.add_argument("--arms", default="BCD", choices=("A", "BCD", "all"),
                    help="BCD=v5（默认）；A=生产 v4.1（需 :9889）；all=全部")
    ap.add_argument("--checkpoint", default=str(DEFAULT_CKPT))
    ap.add_argument("--codec-device", default="cuda", choices=("cuda", "cpu"),
                    help="codec 显存不够时放 cpu")
    ap.add_argument("--server", default=DEFAULT_SERVER)
    ap.add_argument("--selftest", action="store_true", help="只跑不需要 GPU 的自检")
    ap.add_argument("--limit", type=int, default=0, help="只跑前 N 句（冒烟）")
    args = ap.parse_args()

    data = load_data(Path(args.data))
    problems = selftest(data)
    if args.selftest:
        for p in problems:
            print("[selftest] FAIL " + p)
        if problems:
            print("[selftest] %d 项不通过" % len(problems))
            return 1
        print("[selftest] OK：8 句标签剥离后逐字等于无标签文本；标签/场景/参考音/转折锚都合法")
        if "_ref_seconds" in data:
            print("[selftest] 参考音 %d 条合计 %.2f 秒：%s"
                  % (len(data["ref_wavs"]), data["_ref_seconds"], ", ".join(data["ref_wavs"])))
        return 0
    if problems:
        for p in problems:
            print("[selftest] FAIL " + p, file=sys.stderr)
        print("[v5_ab] 自检不通过，先修数据", file=sys.stderr)
        return 2

    out_dir = Path(args.out)
    out_dir.mkdir(parents=True, exist_ok=True)
    if args.limit:
        data["sentences"] = data["sentences"][: args.limit]

    arms = {"A": {"A"}, "BCD": {"B", "C", "D"}, "all": {"A", "B", "C", "D"}}[args.arms]
    probe_path = out_dir / "probe.jsonl"
    probes: list = []
    if probe_path.is_file():  # 分两次跑（先 BCD 再 A）时合并两边记录
        with open(probe_path, encoding="utf-8") as f:
            probes = [json.loads(line) for line in f if line.strip()]
        probes = [p for p in probes if p.get("arm") not in arms]
    meta_path = out_dir / "render_meta.json"
    meta = {}
    if meta_path.is_file():
        meta = json.loads(meta_path.read_text(encoding="utf-8"))
    meta.setdefault("environment", {})
    meta["environment"].update({
        "script": str(HERE), "python": sys.executable, "python_version": sys.version.split()[0],
        "v5_dir": str(V5), "v5_commit": _git_head(V5),
        "checkpoint": str(Path(args.checkpoint)),
        "ref_wavs": data["ref_wavs"], "ref_seconds": data.get("_ref_seconds"),
        "seeds": data["seeds"], "arms": sorted(arms),
        "codec_device": args.codec_device,
    })
    meta.setdefault("ran", [])
    if "BCD" in args.arms or "all" == args.arms:
        meta["ran"].append("BCD")
    if "A" in args.arms or "all" == args.arms:
        meta["ran"].append("A")

    if arms & {"B", "C", "D"}:
        try:
            import torch  # noqa: F401
            meta["torch_version"] = torch.__version__
            try:
                import transformers
                meta["transformers_version"] = transformers.__version__
            except Exception:
                pass
        except Exception as e:
            print("[v5_ab] 这个 python 里没有 torch（要用 tts/irodori-v5/.venv）：%s" % e,
                  file=sys.stderr)
            return 3
        render_v5(data, out_dir, args, probes, meta)
    if "A" in arms:
        render_a(data, out_dir, args, probes, meta)

    probes.sort(key=lambda p: (p.get("sentence", 0), p.get("seed", 0), p.get("arm", "")))
    with open(probe_path, "w", encoding="utf-8") as f:
        for p in probes:
            f.write(json.dumps(p, ensure_ascii=False) + "\n")
    meta_path.write_text(json.dumps(meta, ensure_ascii=False, indent=1), encoding="utf-8")

    ok = [p for p in probes if not p.get("failed")]
    bad = [p for p in probes if p.get("failed")]
    print("\n[v5_ab] 成功 %d 条，失败 %d 条 → %s" % (len(ok), len(bad), out_dir))
    for p in bad:
        print("  失败：arm=%s 句%s seed%s %s" % (p.get("arm"), p.get("sentence"),
                                                 p.get("seed"), p.get("failed")))
    return 0 if not bad else 4


def _git_head(path: Path) -> str:
    import subprocess
    try:
        out = subprocess.run(["git", "-C", str(path), "rev-parse", "HEAD"],
                             capture_output=True, text=True, timeout=10)
        return out.stdout.strip()
    except Exception:
        return ""


if __name__ == "__main__":
    raise SystemExit(main())
