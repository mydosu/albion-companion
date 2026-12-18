# -*- coding: utf-8 -*-
"""渲染队列与 `/v2/render`（P3 第二部分，规格见方案 §3.4）。

解决 I 侧三个真问题：
1. **没有互斥**：`_run_infer()` 靠改全局 `sys.argv` 调 `infer.main()`，同进程并发进来会互踩（而且
   GPU 只有一块）→ 这里做**全局单 GPU 队列**，同一时刻只有一段在推理；
2. **临时文件重名**：老路径写死 `irodori_{ship}_seg_{i}.wav`，两个会话同时到第 i 段就互相覆盖
   → 每段用 `mkdtemp()` 唯一目录，读完立刻删；
3. **没有取消语义**：老 SSE 生成器一旦开始就只能跑到尾 → 这里按 `{session_id, generation}` 支持取消：
   未起跑的段立刻出队、正在跑的 GPU 段跑完（独占不能中断）但**结果丢弃**、旧世代事件一律不发出。

取消契约（与监督方敲定，逐条实现）：
- 取消是**幂等**的，按 `{session_id, generation}` 定位；
- 未起跑的段从队列移除；正在跑的 GPU 段继续独占到推理返回，随后丢弃结果；
- SSE 还连着时发 `render.cancelled`；连接已断则不依赖该事件；
- 旧 generation 的事件一律不播放、不更新字幕（由调用方按 generation 判，服务端这一层直接不发）；
- 取消既不算 `unit.failed`，也不算成功完成。
"""
import asyncio
import base64
import collections
from contextlib import asynccontextmanager
import os
import re
import secrets
import shutil
import tempfile
import time
import unicodedata
import uuid

import scene_plan as SP          # family/caption/cfg 的标准表就在这里（纯 CPU，无副作用）
import emotion_codebook as CB    # v3 白名单码本（同样纯 CPU）

PLAN_VERSION = 2

DEFAULT_SHIP = os.environ.get("TTS_DEFAULT_VOICE", "albion").strip().lower() or "albion"  # 与 irodori_serve.DEFAULT_SHIP 同值：单元没带 voice 时用于自检与日志

# ---- 每块念的日语进日志（2026-10-30）：默认关 ------------------------------------
# 桥那边只记译文哈希；出事时要能对上"第几块音频念的是哪句日语"（上句尾巴有没有串过来）。
# 后端 stdout 是 cp936（irodori.log 里的 caption 已经乱码），所以单独写 UTF-8 文件，共用同一个开关。
_TEXT_LOG = os.path.join(os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
                         "logs", "tts", "_speech.log")


def log_text_on() -> bool:
    return os.environ.get("TTS_LOG_TEXT", "").strip().lower() in ("1", "true", "yes")


def speech_log(unit_id: str, text: str) -> None:
    try:
        os.makedirs(os.path.dirname(_TEXT_LOG), exist_ok=True)
        with open(_TEXT_LOG, "a", encoding="utf-8") as f:
            f.write("%s [speech] unit=%s %s\n" % (time.strftime("%Y-%m-%dT%H:%M:%S"), unit_id, text))
    except OSError:
        pass                            # 日志写不进去也绝不影响合成


def speech_logged_text(unit) -> str:
    """`speech_log` 落盘的那一行文本：有 `text_tagged` 时把实际送引擎的带标签文本一起记（2026-12-17）。

    12-17 D11 v5 两段只看到 `text=tagged`，`_speech.log` 里没有标签原文，事后回溯不了模型
    到底标了 `[tearful, trembling]` 还是偏弱的 `[wistful, breathy]`。没标签时与以前逐字相同。
    """
    u = unit if isinstance(unit, dict) else {}
    text = u.get("text") or ""
    tagged = u.get("text_tagged")
    if isinstance(tagged, str) and tagged.strip():
        return "%s tagged=%s" % (text, tagged)
    return text


# ---- 渲染后自检（2026-10-30）-----------------------------------------------------
# 生产不传 `--seed` ⇒ 每句随机采样。宣传片录制时听到两件偶发的事：同一条回复里某几句基频掉到
# 121–148Hz（正常 296–380Hz，听起来是男声），以及原始渲染把话截在响处（末 2ms 还有 -25～-28dBFS，
# 下一刻就是数字零）。后者 gap_shaper 无法用 30ms 淡出接（门槛过不了），只能硬接零。
# 这里渲完量两样，命中就换随机 seed 再渲，最多重渲**两次**（共 3 次尝试）；一旦干净就停，
# 三次都不达标时按「不男声 > 不截尾 > F0 更高」取最好的那次。
MALE_GUARD_SHIPS = ("albion",)   # 只查 albion：其他船的声线本来就不同，套这个阈值没意义
MALE_F0_MAX_HZ = 260.0           # 正常最低 274Hz；10-31 一句 226Hz 的半句漂移没拦住，260 取空档
# 2026-12-17：朗读字数 ≤3 的亲密族纯拟声/气声段（「はぁ……」）阈值降到 210Hz —— 低气声喘息的
# 基频天然落在 230–260Hz，12-17 I06 v4.1 `try1` 252Hz 的低气声喘息被 260 误判男声，
# 重渲成 395Hz 的高音惊呼。其余段仍是 `MALE_F0_MAX_HZ`。
MALE_F0_MAX_HZ_SHORT_INTIMATE = 210.0
MALE_SHORT_MAX_CHARS = 3
TAIL_CLIP_DB = 30.0              # 原始 wav 末 30ms 峰值 > 全段峰值 -30dB ⇒ 上游把话截在响处
TAIL_PROBE_S = 0.03              # 「末段」取多长（与 gap_shaper.FADE_GATE_DB 的 30ms 同口径）

# 男声漂移的两种口径（2026-12-17）：
#   "whole"   = v4.1 原样：整句 F0 中位 < 260Hz 才算（默认，行为一点不变）；
#   "segment" = v5：整句中位会被前半的正常部分拉回来，所以按 v5_scene_ab 的口径**按段判**
#               （≥0.3s 静音切段；每段 ≥0.5s 且有声比例 ≥0.15 的看段内 F0 中位；仍只查
#               MALE_GUARD_SHIPS）。由 9889 启动时按引擎设置（irodori_serve）。
MALE_GUARD_MODE = "whole"
DRIFT_MIN_GAP_S = 0.30
DRIFT_MIN_SEG_S = 0.50
DRIFT_MIN_VOICED_RATIO = 0.15

# ---- 时长下限：预测短了模型会吞掉句尾（2026-11-07）---------------------------------
# 复现（同文本同 seed 重渲 45 段）：时长预测器只按文本给一个帧预算，预算紧了模型不是放慢而是
# **丢尾**——90 字块 15.20s、尾静音 0.00s（全程有声到文件末尾）、whisper 转写缺最后一整句，
# 且 5 个 seed 全中；105 字块 3/5 个 seed 丢尾。完整块实测 3.85～5.54 字/秒，丢尾块 5.92～6.02，
# 故取 R 做下限：`min_seconds = max(0.5, 块内朗读字数 / R)`，封顶 30s（模型上限）。
# cps ≤ R 的块 min_seconds ≤ 预测时长 ⇒ 帧预算不变，行为与之前完全一致。
# 11-07 部署实测：R=5.3 时 90 字块 15.20→16.44s，whisper 转写**仍然**缺最后一句（5/5 seed），
# 105 字块丢尾从 3/5 降到 2/5 —— 说明 5.3 还不够，按预案降到 5.0（90 字块 ≈ 17.4s）。
TTS_MIN_CPS = 5.0
TTS_MIN_SECONDS = 0.5
TTS_MAX_SECONDS = 30.0

# ---- 尾巴太紧就重渲（2026-11-08）----------------------------------------------
# 11-08 现场：`s642d032b0fb8:1:2` 12.32s、`tail_sil_s=0.10`、cps 4.3 —— 模型一路念到预算末尾，
# 句尾被挤掉；cps 没到 5.0，字数下限管不着这种「贴着预算收尾」。渲完量一下原始音频的尾静音，
# 小于 `TAIL_TIGHT_S` 就**换一个新 seed、同样预算**再渲一次（复用同一套重渲/取消纪律）。
#
# 2026-11-08 晚：原来这里把目标时长 ×1.25（`TAIL_STRETCH=1.25`），实测是「头痛砍头」——40 句对照
# 证明预算就是语速旋钮（`Δ有声/Δ总长` 中位 0.97），多给 25% 预算 ≈ 这句念慢 25%，而尾巴不一定
# 变长（0.6s 余量的对照里甚至有块从 0.57s 变 0.00s）。紧尾巴看起来跟着 **seed** 走而不是跟着
# 句子走（同句换 seed 时紧时松），所以正确做法是**拒绝采样**：同预算换 seed 再抽一次。
# `TAIL_STRETCH` 留成常量只为可回退（设回 1.25 就恢复旧行为），默认 1.0 = 同预算。
TAIL_TIGHT_S = 0.30        # 尾部静音少于这个就算「贴着预算收尾」（正常句尾 0.3~1.1s）
TAIL_STRETCH = 1.0         # 重渲时的目标时长倍数；1.0 = 同一预算（只换 seed）


def _min_seconds_for(text):
    """这一块的时长下限（秒）：按「朗读字数 / 5.3」算，封顶 30s；没字数就退回默认 0.5s。"""
    chars = _spoken_chars(text)
    if not chars:
        return TTS_MIN_SECONDS
    return min(TTS_MAX_SECONDS, max(TTS_MIN_SECONDS, chars / TTS_MIN_CPS))


def run_infer_synth(unit, out_wav, run_infer, default_ship):
    """把**当前进程**的 `_run_infer` 包成队列要的合成腿：生产接线用这个。

    为什么不让队列自己去 `import irodori_serve`：I 服务支持以脚本方式启动，那时模块名是
    `__main__`，按名字导入会把同一个文件再导入一份（两套模块状态、两份模型缓存）。

    `unit["seed"]`（可选）原样透传 —— 只给听测配对种子用（astra-3 §4.1），不改生产默认行为。

    2026-11-07：同时按块内朗读字数传 `min_seconds`（时长下限，见 `_min_seconds_for`），
    并让 infer.py 写一份时长报告，返回值第三个元素带上「这块是不是被下限抬过」（floor）。
    老签名（测试桩只收 text/caption/cfg/out_wav/ship/seed）会 TypeError ⇒ 退回旧调用。

    2026-11-08：`unit["min_seconds"]`（可选）**优先**于字数下限 —— 只给「尾巴太紧就拉长重渲」
    用（见 `_render_one` 的 tail_tight 分支），生产请求里不会带这个字段。
    """
    import json
    import soundfile as sf
    ship = unit.get("voice") or default_ship
    report = out_wav + ".dur.json"
    floor = None
    min_s = unit.get("min_seconds")
    if not isinstance(min_s, (int, float)) or isinstance(min_s, bool) or min_s <= 0:
        min_s = _min_seconds_for(unit.get("text"))
    else:
        min_s = min(TTS_MAX_SECONDS, max(TTS_MIN_SECONDS, float(min_s)))
    extra = {}
    tagged = unit.get("text_tagged")
    if isinstance(tagged, str) and tagged.strip():
        # 2026-12-17：v5 念带标签的文本；v4.1 的 `_run_infer` 收下也忽略（只念 text）。
        # 桥没写标签时一个字段都不多传，v4.1 的调用与之前逐字节相同。
        extra["text_tagged"] = tagged
    report_ok = False
    try:
        run_infer(unit["text"], unit.get("caption") or "", unit.get("cfg") or 3.0, out_wav, ship,
                  seed=unit.get("seed"), min_seconds=min_s, duration_report=report, **extra)
        report_ok = True
    except TypeError:                                   # 旧签名/测试桩：保持原样，不加下限
        try:
            run_infer(unit["text"], unit.get("caption") or "", unit.get("cfg") or 3.0, out_wav,
                      ship, seed=unit.get("seed"), min_seconds=min_s, duration_report=report)
            report_ok = True
        except TypeError:
            run_infer(unit["text"], unit.get("caption") or "", unit.get("cfg") or 3.0, out_wav,
                      ship, seed=unit.get("seed"))
    if report_ok:
        try:
            with open(report, "r", encoding="utf8") as f:
                floor = bool(json.load(f).get("floor"))
        except (OSError, ValueError):
            floor = None                                # 拿不到就不在 final 行标 floor
        finally:
            try:
                os.remove(report)
            except OSError:
                pass
    d, sr = sf.read(out_wav, dtype="float32")
    return sr, d, floor


def _default_synth(unit, out_wav):
    """离线兜底合成腿（懒加载，测试环境不该被 torch 拖垮）。

    生产**别用它**——它按模块名导入 `irodori_serve`，脚本启动时会导到第二份模块；
    生产用 `RenderQueue(synth=functools.partial(run_infer_synth, ...))` 注入本进程的 `_run_infer`。
    """
    from irodori_serve import DEFAULT_SHIP, _run_infer
    return run_infer_synth(unit, out_wav, _run_infer, DEFAULT_SHIP)


def _default_encode(wave, sr, fmt):
    """单段波形 → 该格式的完整音频文件字节（与老 `/tts_stream` 同一套：wav 走 soundfile，其余 ffmpeg）。"""
    import io
    import numpy as np
    import soundfile as sf
    if fmt == "wav":
        buf = io.BytesIO()
        sf.write(buf, wave, sr, format="WAV", subtype="PCM_16")
        return buf.getvalue()
    import subprocess
    r = subprocess.run([os.environ.get("IRODORI_FFMPEG", "ffmpeg"), "-hide_banner", "-loglevel", "error",
                        "-f", "f32le", "-ar", str(sr), "-ac", "1", "-i", "pipe:0",
                        "-f", fmt, "pipe:1"],
                       input=np.ascontiguousarray(np.asarray(wave), dtype="<f4").tobytes(),
                       capture_output=True)
    if r.returncode != 0:
        raise RuntimeError("ffmpeg %s 失败: %s" % (fmt, r.stderr.decode("utf-8", "ignore")[:200]))
    return r.stdout


# ---- 渲染结果自检：量尾电平与 F0 ------------------------------------------------
# 纯 numpy（不加依赖），跑在 GPU 队列的合成线程里：一段几秒的音频只多几毫秒 CPU。

def _random_seed():
    """本模块自己挑 seed：`infer.py` 不传 `--seed` 时内部用 `secrets.randbits(63)` 随机采样，
    外面看不到到底用了什么。这里显式传一个同范围的随机值，日志里的 seed 才是**真用过**的。"""
    return secrets.randbelow(2 ** 31)          # 与 `_check_unit` 允许的 0..2^31-1 同范围


def _mono(wave):
    import numpy as np
    a = np.asarray(wave, dtype="float64")
    return a.mean(axis=1) if a.ndim > 1 else a


def _tail_db(wave, sr):
    """原始 wav 末 `TAIL_PROBE_S` 的峰值相对全段峰值（dB，≤0）；短于该窗或全零 → None。

    > `-TAIL_CLIP_DB` 就是「上游把话截在响处」：gap_shaper 的 30ms 淡出门槛用的是同一判据
    （`FADE_GATE_DB`），过不了门就只能硬接数字零，听起来是最后一个字被掐掉。
    """
    import numpy as np
    a = _mono(wave)
    n = int(TAIL_PROBE_S * sr) if sr > 0 else 0
    if n <= 0 or len(a) < n:
        return None
    peak = float(np.abs(a).max())
    if peak <= 0:
        return None
    return 20.0 * float(np.log10(max(float(np.abs(a[-n:]).max()), 1e-12) / peak))


# ---- 尾部包络探针（2026-11-08）-----------------------------------------------------
# 排查 11-08 的三句「尾音被截断」时发现：只看 final 行的 `tail=` 电平和 `cps` 分不清「模型少
# 念了收尾」和「链路上被掐」——两种情况的 wav 末尾都是静音。这里记「话说到第几秒」和「后面
# 还剩多少静音」，和 9885 整形后那份（字段名带 `_shaped`）对着看就能判层。
TAIL_FRAME_S = 0.01            # 帧长，与 gap_shaper 的 10ms 窗同粒度
TAIL_VOICED_REL_DB = 40.0      # 帧 RMS 低于全段峰值 40dB ⇒ 这一帧没声
TAIL_VOICED_FLOOR_DB = -55.0   # 且必须高于 -55dBFS（编码器底噪不算有声）
TAIL_PROFILE_FAILED = -1.0     # 量不出来记 -1：日志字段绝不能连累出声


def _tail_profile(wave, sr):
    """(最后一个有声帧离开头的秒数, 之后的静音秒数)；算不出来一律 (-1, -1)。

    判据与 gap_shaper 的有声判据同源（低于峰值 `TAIL_VOICED_REL_DB` 或低于
    `TAIL_VOICED_FLOOR_DB`dBFS 算没声），但用帧 **RMS** 而不是窗内峰值——峰值会被单个咔哒声
    骗过去。一次 reshape+mean 扫完，几秒的音频不到 1ms。
    """
    try:
        import numpy as np
        a = _mono(wave)
        if sr <= 0 or len(a) == 0:
            return TAIL_PROFILE_FAILED, TAIL_PROFILE_FAILED
        win = max(1, int(TAIL_FRAME_S * sr))
        frames = len(a) // win
        if frames <= 0:
            return TAIL_PROFILE_FAILED, TAIL_PROFILE_FAILED
        peak = float(np.abs(a).max())
        if peak <= 0:
            return TAIL_PROFILE_FAILED, TAIL_PROFILE_FAILED
        rms = np.sqrt((a[:frames * win].reshape(frames, win) ** 2).mean(axis=1))
        thr = max(peak * 10 ** (-TAIL_VOICED_REL_DB / 20.0),
                  10 ** (TAIL_VOICED_FLOOR_DB / 20.0))
        loud = np.flatnonzero(rms > thr)
        if not len(loud):
            return TAIL_PROFILE_FAILED, TAIL_PROFILE_FAILED
        voiced_end = (int(loud[-1]) + 1) * win / float(sr)
        return voiced_end, max(0.0, len(a) / float(sr) - voiced_end)
    except Exception:          # noqa: BLE001 - 量不出来只记 -1
        return TAIL_PROFILE_FAILED, TAIL_PROFILE_FAILED


# ---- 段尾残声（2026-12-17，两个引擎都生效）-------------------------------------
# 现场（主目录 tests/output/tts-v5-scene-20261216/o/raw/L11_seed44_s0.wav）：话说完后静了
# 0.86s，最后 0.12s 又冒出半声笑，没收住一直顶到文件末尾。规则（三条同时满足才裁）：
#   ① 文件末尾还在出声：最后 40ms 峰值 > −40 dBFS；
#   ② 这截声音短于 0.3s；
#   ③ 它前面有 ≥ 0.4s 静音（最后 40ms 之前的连续静音）。
# 正常句尾（文件末尾已经静下来）、长一点的气声/叹气（≥0.3s）、连续的说话（前面没有 0.4s 静音）
# 都不满足，一个样本都不动。裁完在裁点前做 5ms 淡出，免得接零有台阶。
TAIL_RESIDUE_FRAME_S = 0.01     # 判「有声/静音」的帧长，与 gap_shaper 的 10ms 窗同粒度
TAIL_RESIDUE_DB = 40.0          # −40 dBFS
TAIL_RESIDUE_PROBE_S = 0.04     # 末 40ms
TAIL_RESIDUE_MAX_S = 0.30       # 残声短于这个才裁
TAIL_RESIDUE_GAP_S = 0.40       # 残声前面至少静这么久
TAIL_RESIDUE_FADE_S = 0.005     # 裁点前淡出


def _trim_tail_residue(wave, sr):
    """裁掉文件末尾那截「静了很久之后又冒出来、还没说完就到文件末尾」的残声。

    返回 `(处理后的波形, {"cut_s": 裁掉秒数, "peak_db": 末 40ms 峰值 dBFS})`；条件不满足或
    量不出来一律原样返回、`cut_s=0`。这一步绝不抛异常（一段已经渲好的音频不能因此丢掉）。
    """
    info = {"cut_s": 0.0, "peak_db": None}
    try:
        import numpy as np
        arr = np.asarray(wave, dtype="float32")
        if sr <= 0 or arr.ndim == 0 or len(arr) == 0:
            return wave, info
        mono = _mono(arr)
        n = len(mono)
        probe = int(TAIL_RESIDUE_PROBE_S * sr)
        if probe <= 0 or n < probe:
            return wave, info
        amp = float(np.abs(mono[-probe:]).max())
        if amp <= 0:
            return wave, info
        db = 20.0 * float(np.log10(amp))
        if db <= -TAIL_RESIDUE_DB:
            return wave, info                     # 文件末尾已经静下来：不是残声
        thr = 10.0 ** (-TAIL_RESIDUE_DB / 20.0)
        win = max(1, int(TAIL_RESIDUE_FRAME_S * sr))
        frames = max(1, int(np.ceil(n / float(win))))
        padded = np.zeros(frames * win, dtype="float32")
        padded[:n] = np.abs(mono)
        loud = padded.reshape(frames, win).max(axis=1) > thr
        if not loud[-1]:
            return wave, info
        k = frames - 1
        while k >= 0 and loud[k]:
            k -= 1
        burst_start = (k + 1) * win
        burst_s = (n - burst_start) / float(sr)
        if burst_s >= TAIL_RESIDUE_MAX_S:
            return wave, info                     # 不是「一截短残声」
        g = k
        while g >= 0 and not loud[g]:
            g -= 1
        gap_s = ((k + 1) - (g + 1)) * win / float(sr)
        if gap_s < TAIL_RESIDUE_GAP_S:
            return wave, info                     # 前面没有够长的静音：是连续的话
        cut = int(burst_start)
        out = np.array(arr[:cut], copy=True)
        fade = min(int(TAIL_RESIDUE_FADE_S * sr), len(out))
        if fade > 1:
            ramp = np.linspace(1.0, 0.0, fade, dtype="float32")
            if out.ndim > 1:
                ramp = ramp[:, None]
            out[-fade:] = out[-fade:] * ramp
        info["cut_s"] = round((n - cut) / float(sr), 3)
        info["peak_db"] = round(db, 1)
        return out, info
    except Exception:          # noqa: BLE001 - 裁残声失败只是不裁，不能被连累出声
        return wave, info


def _f0_track(mono_a, sr, voicing=0.5, lo_hz=70.0, hi_hz=450.0):
    """逐帧 (f0_hz 或 None, rms)；40ms 窗 / 10ms 步、归一化自相关峰 ≥ voicing 才算有声。

    判据与 `tests/tts/probes/emotion_bench.f0_track` 一致（比峰值低 40dB 的帧当无声）。
    自相关走 FFT：这段代码在生产里每句都要跑，O(n²) 的 `np.correlate` 会把几秒的音频
    拖成秒级 CPU 开销，白占 GPU 队列。
    """
    import numpy as np
    if sr <= 0 or hi_hz <= lo_hz:
        return []
    fl, hop = max(2, int(0.04 * sr)), max(1, int(0.01 * sr))
    if len(mono_a) <= fl:
        return []
    peak = float(np.abs(mono_a).max())
    if peak <= 0:
        return []
    silent = max(peak * 10 ** (-40.0 / 20.0), 1e-3)
    lo = max(1, int(sr / hi_hz))
    hi = min(fl, int(sr / lo_hz))
    if hi - lo < 2:
        return []
    nfft = 1
    while nfft < 2 * fl:
        nfft <<= 1
    out = []
    for i in range(0, len(mono_a) - fl, hop):
        fr = mono_a[i:i + fl]
        rms = float(np.sqrt((fr ** 2).mean()))
        if rms < silent:
            continue
        fr = fr - fr.mean()
        spec = np.fft.rfft(fr, nfft)
        ac = np.fft.irfft(spec * np.conj(spec), nfft)[:fl]
        if ac[0] <= 0:
            out.append((None, rms))
            continue
        seg = ac[lo:hi] / ac[0]
        k = int(np.argmax(seg))
        out.append((sr / float(lo + k) if seg[k] >= voicing else None, rms))
    return out


def _f0_median(wave, sr, voicing=0.5, lo_hz=70.0, hi_hz=450.0):
    """自相关 F0 中位数（Hz）；无声段不计入，有效帧少于 5 个返回 None。"""
    import numpy as np
    out = [f0 for f0, _ in _f0_track(_mono(wave), sr, voicing, lo_hz, hi_hz) if f0 is not None]
    return float(np.median(out)) if len(out) >= 5 else None


# ---- v5 的分段男声漂移（2026-12-17，`MALE_GUARD_MODE == "segment"` 时生效）---------
# 判据照 tests/tts/eval/v5_scene_ab.py：≥0.3s 静音切段，每段 ≥0.5s 且有声比例 ≥0.15
# （耳语/气声不算）的看段内 F0 中位，低于 260Hz 就算漂移。仍只查 MALE_GUARD_SHIPS。
def _split_by_silence(wave, sr, min_gap=DRIFT_MIN_GAP_S):
    """按 ≥`min_gap` 秒静音切段，返回 `[(t0, t1), ...]`（秒，只含有声的段）。

    与 v5_scene_ab.split_by_silence 同一套判据（10ms 帧峰值；低于峰值 40dB 或低于 -55dBFS
    算静音），这里只用 numpy、不依赖 librosa。
    """
    try:
        import numpy as np
        a = _mono(wave)
        win = max(1, int(0.01 * sr)) if sr > 0 else 0
        if win <= 0 or len(a) < win:
            return []
        n = len(a) // win
        frames = np.abs(a[:n * win]).reshape(n, win).max(axis=1)
        peak = float(frames.max())
        if peak <= 0:
            return []
        thr = max(peak * 10 ** (-TAIL_VOICED_REL_DB / 20.0),
                  10 ** (TAIL_VOICED_FLOOR_DB / 20.0))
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
            if gap_run * 0.01 >= min_gap:
                spans.append((start * win / float(sr), (i - gap_run + 1) * win / float(sr)))
                nxt = np.flatnonzero(loud[i:])
                if not len(nxt):
                    return [sp for sp in spans if sp[1] > sp[0]]
                start, gap_run = i + int(nxt[0]), 0
        spans.append((start * win / float(sr), (int(idx[-1]) + 1) * win / float(sr)))
        return [(a0, b0) for a0, b0 in spans if b0 - a0 > 0.05]
    except Exception:          # noqa: BLE001 - 量不出来当没有段，不误判
        return []


def _male_f0_max(text=None, family=None):
    """这一段用的男声阈值：≤3 字的亲密族纯拟声/气声段降到 210Hz，其余仍是 `MALE_F0_MAX_HZ`。"""
    fam = str(family or "").strip().lower()
    chars = _spoken_chars(text)
    if fam == "intimate" and 0 < chars <= MALE_SHORT_MAX_CHARS:
        return MALE_F0_MAX_HZ_SHORT_INTIMATE
    return MALE_F0_MAX_HZ


def _segment_drift(wave, sr, max_hz=None):
    """v5 的分段漂移：返回 `(是否漂移, 诊断字符串或 None)`。

    每段：时长 ≥ `DRIFT_MIN_SEG_S`、有声比例（有声帧/有声段内非静音帧）≥ `DRIFT_MIN_VOICED_RATIO`
    才判 F0；F0 中位 < `max_hz`（默认 `MALE_F0_MAX_HZ`）算漂移。
    """
    try:
        import numpy as np
        a = _mono(wave)
        limit = MALE_F0_MAX_HZ if max_hz is None else float(max_hz)
        stats = []
        for t0, t1 in _split_by_silence(wave, sr):
            i0, i1 = int(round(t0 * sr)), int(round(t1 * sr))
            seg = a[i0:i1]
            if len(seg) < int(DRIFT_MIN_SEG_S * sr):
                continue
            track = _f0_track(seg, sr)
            if not track:
                continue
            voiced = [f0 for f0, _ in track if f0 is not None]
            if len(voiced) / float(len(track)) < DRIFT_MIN_VOICED_RATIO:
                continue
            if len(voiced) < 5:
                continue
            f0 = float(np.median(voiced))
            stats.append((t0, f0))
        if not stats:
            return False, None
        drift = [s for s in stats if s[1] < limit]
        note = "%d/%d段<%.0fHz" % (len(drift), len(stats), limit)
        if drift:
            worst = min(drift, key=lambda s: s[1])
            note += "(min=%.0fHz@%.1fs)" % (worst[1], worst[0])
        return bool(drift), note
    except Exception:          # noqa: BLE001 - 量不出来不判漂移（不误伤正常句）
        return False, None


def _quality(sr, wave, ship, mode=None, text=None, family=None):
    """一段渲染结果的两项自检。`male` 只对 `MALE_GUARD_SHIPS` 里的船成立。

    2026-11-08：多带一份尾部包络（`tail_voiced_s`/`tail_sil_s`），供「尾巴太紧就重渲」判据用。
    2026-12-17：`mode="segment"`（v5）时 `male` 改按段判（见 `_segment_drift`）；默认 "whole"
    与 v4.1 原样一致（整句 F0 中位）。`text`/`family` 只用来挑阈值：≤3 字的亲密族气声段
    （「はぁ……」）用 `MALE_F0_MAX_HZ_SHORT_INTIMATE`，其余一律 `MALE_F0_MAX_HZ`。
    """
    mode = MALE_GUARD_MODE if mode is None else mode
    limit = _male_f0_max(text, family)
    tail_db = _tail_db(wave, sr)
    f0 = _f0_median(wave, sr)
    voiced_end, tail_sil = _tail_profile(wave, sr)
    q = dict(tail_db=tail_db, f0_hz=f0, tail_voiced_s=voiced_end, tail_sil_s=tail_sil,
             male=bool(ship in MALE_GUARD_SHIPS and f0 is not None and f0 < limit),
             clip=bool(tail_db is not None and tail_db > -TAIL_CLIP_DB))
    if mode == "segment" and ship in MALE_GUARD_SHIPS:
        drift, note = _segment_drift(wave, sr, limit)
        q["male"] = bool(drift)
        if note:
            q["drift"] = note
    return q


def _tail_tight(q):
    """尾巴紧不紧：整形前原始音频的尾部静音 < `TAIL_TIGHT_S`（`-1` = 量不出来，不算）。

    11-08 现场：`s642d032b0fb8:1:2` 渲出来 12.32s、`tail_sil_s=0.10`、cps 4.3 —— 模型一路念到
    预算末尾，句尾的「ね」被时长预算挤掉了；cps 没碰到 5.0 的下限，原来的 floor 管不到它。
    """
    sil = q.get("tail_sil_s")
    return isinstance(sil, (int, float)) and 0.0 <= sil < TAIL_TIGHT_S


def _tail_rank(q):
    """重渲后怎么挑：「不男声 > 不截尾 > 尾巴更长」。与 `_rank` 同序，只把 F0 换成了尾静音长度。"""
    sil = q.get("tail_sil_s")
    return (0 if q.get("male") else 1, 0 if q.get("clip") else 1,
            -1.0 if not isinstance(sil, (int, float)) else float(sil))


def _stretch_seconds(prev, unit):
    """重渲时要的目标时长：上一遍实测时长 × `TAIL_STRETCH`，与字数下限取大、30s 封顶。

    `TAIL_STRETCH=1.0`（默认）时它等于「上一遍的预算」，重渲只是换 seed 再抽一次；设回 1.25
    就是旧的「拉长 25%」行为（可回退用）。
    """
    sr = float(prev.get("sr") or 0)
    wave = prev.get("wave")
    if sr <= 0 or wave is None or not len(wave):
        return _min_seconds_for(unit.get("text"))
    secs = len(wave) / sr
    base = _min_seconds_for(unit.get("text"))
    return min(TTS_MAX_SECONDS, max(base, secs * TAIL_STRETCH))


def _bad_reasons(q):
    return ",".join(k for k in ("male", "clip") if q.get(k))


def _rank(q):
    """「不男声 > 不截尾 > F0 更高」：元组逐项比较，平手保留原结果。

    male 平手时取 F0 中位最高的那次（三次都男声时至少别挑最低的）；F0 缺失排最后。
    """
    f0 = q.get("f0_hz")
    return (0 if q.get("male") else 1, 0 if q.get("clip") else 1,
            -1.0 if f0 is None else float(f0))


def _fmt_db(v):
    return "—" if v is None else "%.1fdB" % v


def _fmt_hz(v):
    return "—" if v is None else "%.0fHz" % v


def _quality_note(job, res):
    """最终日志行里的自检字段：caption/cfg + 每次尝试的 seed/尾电平/F0 + 是否重渲及原因。"""
    tries = res.get("quality")
    if not tries:
        return "seed=—"
    parts = []
    for i, t in enumerate(tries):
        flags = _bad_reasons(t)
        sil = t.get("tail_sil_s")
        extra = ""
        if t.get("drift"):
            extra += " drift=%s" % t["drift"]          # 只在 v5 的分段口径下出现
        cut = t.get("tail_cut_s")
        if isinstance(cut, (int, float)) and cut > 0:
            extra += " tail_cut=%.2fs" % cut
        parts.append("try%d(seed=%s tail=%s f0=%s sil=%s%s)%s"
                     % (i + 1, t.get("seed"), _fmt_db(t.get("tail_db")),
                        _fmt_hz(t.get("f0_hz")),
                        "—" if not isinstance(sil, (int, float)) or sil < 0 else "%.2fs" % sil,
                        " " + flags if flags else "", extra))
    note = "caption=%r cfg=%s %s picked=%s" % ((job.unit.get("caption") or "")[:40],
                                              job.unit.get("cfg"), " ".join(parts),
                                              res.get("picked"))
    if res.get("rerender_skipped"):
        note += " rerender=%s" % res["rerender_skipped"]
    elif res.get("explicit_seed"):
        note += " rerender=explicit_seed"
    elif res.get("rerender"):
        note += " rerender=%s" % res["rerender"]
    else:
        note += " rerender=none"
    if res.get("retry_error"):
        note += " retry_failed=%s" % res["retry_error"]
    return note


def _spoken_chars(text):
    """这一块实际要念的字数（空白和标点不出声，算进去会把 cps 抬高、看着像"多念"）。"""
    return sum(1 for ch in (text or "") if not ch.isspace() and ch.isalnum())


def _audio_note(job, res):
    """final 行补音频时长与语速（2026-11-03）：`secs` 比同字数常态短 ⇒ 模型吞字/少念。

    2026-11-08：再加 `tail_voiced_s`（最后有声帧离开头的秒数）与 `tail_sil_s`（之后的静音秒
    数），量的是**整形前**的原始音频；9885 整形后的那份走自己的日志行（字段带 `_shaped`）。

    用已经拿在手里的 `wave`/`sr` 算，不重读文件；失败/取消时拿不到就返回空串，绝不因此报错
    （一段已经渲好的音频不能因为日志字段丢掉）。
    """
    try:
        sr = int(res.get("sr") or 0)
        wave = res.get("wave")
        n = len(wave) if wave is not None else 0
        if sr <= 0 or n <= 0:
            return ""
        secs = n / float(sr)
        if secs <= 0:
            return ""
        note = "secs=%.2f" % secs
        chars = _spoken_chars(job.unit.get("text"))
        if chars:
            note += " cps=%.1f" % (chars / secs)
        if res.get("floor"):
            note += " floor=1"          # 这块的时长被字数下限抬过（复测时靠它认）
        # 2026-11-08：话说到第几秒 / 后面还剩多少静音（-1 = 量不出来）
        voiced_end, silence = _tail_profile(wave, sr)
        note += " tail_voiced_s=%.2f tail_sil_s=%.2f" % (voiced_end, silence)
        # 这块实际用的句尾余量（跟 irodori_tts 的 TTS_PRED_MARGIN_S 同一个进程环境变量）。
        # 之前这个值只在 runtime 的 return messages 里，落不进 logs/irodori.log，探针核不了。
        note += " margin=%.2fs" % _pred_margin_s()
        return note
    except Exception:              # noqa: BLE001 - 日志字段出错不能连累音频
        return ""


def _pred_margin_s():
    """本进程的句尾余量（秒）；读不到就当 0——日志字段绝不能连累出声。"""
    try:
        from irodori_tts.inference_runtime import pred_margin_seconds
        return float(pred_margin_seconds())
    except Exception:              # noqa: BLE001
        return 0.0


class _Job:
    __slots__ = ("session_id", "generation", "unit", "future", "queued_at", "state")

    def __init__(self, session_id, generation, unit, future):
        self.session_id, self.generation, self.unit, self.future = session_id, generation, unit, future
        self.queued_at = time.monotonic()  # 随 job 释放，取消/撤回不再留下全局计时记录。
        self.state = None

    @property
    def key(self):
        return (self.session_id, self.generation)


class RenderQueue:
    """进程内全局单 GPU 队列。同一时刻只跑一段推理，其余按提交顺序等。

    ponytail: 队列只在进程内、只有一个消费者（这块 GPU），不引 broker/外部队列——没有第二个消费者。
    """

    def __init__(self, synth=None, encode=None, tmp_root=None, max_queued=8,
                 max_sessions=128, lease_seconds=600, clock=time.monotonic, send_timeout=30):
        self._synth = synth or _default_synth
        self._encode = encode or _default_encode
        self._tmp_root = tmp_root or tempfile.gettempdir()
        self.max_queued = max_queued                   # 方案 §3.4：GPU 待发上限（不是无界队列）
        self._jobs = collections.deque()
        self._aborted_streams = 0
        self._dropped = {}                       # (session,generation) -> 断流时没送达的 unit_id
        self._wake = asyncio.Event()
        self._retired = {}                       # Only closing live sessions; never historical tombstones.
        self._sessions = {}
        self.max_sessions, self.lease_seconds = max_sessions, lease_seconds
        self._clock = clock
        self.send_timeout = send_timeout
        self.epoch = uuid.uuid4().hex
        self._sweeper = None
        self.expired_sessions = self.rejected_unknown = 0
        self._done_units = {}                    # (session_id, generation) -> 已渲染完成的 unit_id
        self._inflight = {}                      # 同上 -> 队列里/在跑的 unit_id（并发重发也只跑一次）
        self._cancel_events = {}                 # (session_id, generation) → asyncio.Event
        self._watch_refs = {}                    # 同世代可有多条 SSE，最后一条退出才释放信号。
        self._worker = None
        self._running = None
        self.stats = {"queued": 0, "started": 0, "ok": 0, "failed": 0, "rejected": 0,
                      "cancelled": 0, "duplicate": 0, "discarded_running": 0, "withdrawn": 0}

    def encode(self, wave, sr, fmt):
        """编码是纯 CPU（wav 走 soundfile、其余 ffmpeg），不必占着 GPU 槽。"""
        return self._encode(wave, sr, fmt)

    # ---------------- 队列 ----------------
    @property
    def queued(self):
        return len(self._jobs)

    @property
    def running(self):
        return None if self._running is None else dict(self._running.unit)

    def open(self, voice=None):
        """Only the backend issues IDs. Unknown IDs can never reactivate a session."""
        self.sweep()
        if len(self._sessions) >= self.max_sessions:
            raise OverflowError("render_session_capacity")
        sid = self.epoch + "-" + uuid.uuid4().hex
        self._sessions[sid] = dict(generation=1, voice=voice, touched=self._clock(),
                                   closed=False, cancelled=False, expired=False)
        try:
            loop = asyncio.get_running_loop()
        except RuntimeError:
            pass
        else:
            if self._sweeper is None or self._sweeper.done():
                self._sweeper = loop.create_task(self._sweep_loop())
        return sid, 1

    def accepts(self, sid, generation, voice=None):
        state = self._sessions.get(sid) if isinstance(sid, str) else None
        return bool(state and type(generation) is int and generation == state["generation"]
                    and not state["closed"] and not state["cancelled"]
                    and (voice is None or state["voice"] in (None, voice)))

    def _release(self, sid, generation):
        state = self._sessions.get(sid)
        key = (sid, generation)
        if (state and state["closed"] and not self._watch_refs.get(key)
                and not any(j.key == key for j in self._jobs)
                and not (self._running and self._running.key == key)):
            self._sessions.pop(sid, None)
            self._retired.pop(sid, None)
            self._drop_ledgers(sid, generation)
            self._cancel_events.pop(key, None)

    def sweep(self):
        for sid, state in list(self._sessions.items()):
            if not state["expired"] and self._clock() - state["touched"] >= self.lease_seconds:
                state["expired"] = True
                self.expired_sessions += 1
                self.cancel(sid, state["generation"])

    async def _sweep_loop(self):
        while True:
            await asyncio.sleep(30)
            self.sweep()

    async def aclose(self):
        for sid, state in list(self._sessions.items()):
            self.cancel(sid, state["generation"])
        # A running GPU thread cannot be stopped. Keep its state until it returns.
        while self._running is not None:
            await asyncio.sleep(0.01)
        tasks = [t for t in (self._worker, self._sweeper) if t is not None]
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)

    def resources(self):
        return dict(active_sessions=len(self._sessions),
                    closing_sessions=sum(s["closed"] for s in self._sessions.values()),
                    retired_entries=len(self._retired), watchers=sum(self._watch_refs.values()),
                    inflight_units=sum(map(len, self._inflight.values())),
                    done_units=sum(map(len, self._done_units.values())),
                    dropped_units=sum(map(len, self._dropped.values())),
                    expired_sessions=self.expired_sessions, rejected_unknown=self.rejected_unknown,
                    epoch=self.epoch, render_lifecycle_version=2)

    def is_cancelled(self, session_id, generation):
        """Unknown or cancelled sessions cannot emit. INPUT_CLOSED still drains accepted work."""
        state = self._sessions.get(session_id) if isinstance(session_id, str) else None
        return not state or generation != state["generation"] or state["cancelled"]

    def watch(self, session_id, generation):
        """取该世代的取消信号（SSE 端等它来收尾）。"""
        key = (session_id, generation)
        if not self.accepts(session_id, generation):
            raise ValueError("unknown_or_closed_render_session")
        self._sessions[session_id]["touched"] = self._clock()
        self._watch_refs[key] = self._watch_refs.get(key, 0) + 1
        return self._cancel_events.setdefault(key, asyncio.Event())

    def unwatch(self, session_id, generation):
        key = (session_id, generation)
        refs = self._watch_refs.get(key, 0) - 1
        if refs > 0:
            self._watch_refs[key] = refs
        else:
            self._watch_refs.pop(key, None)
            self._cancel_events.pop(key, None)
        self._release(session_id, generation)

    def submit(self, session_id, generation, unit):
        """把一段排进 GPU 队列，返回 Future（结果只可能是 ok / failed / cancelled）。"""
        loop = asyncio.get_event_loop()
        fut = loop.create_future()
        if not isinstance(generation, int) or isinstance(generation, bool):
            fut.set_result({"status": "failed", "error": "bad_generation: 必须是整数"})
            return fut
        if not self.accepts(session_id, generation, unit.get("voice")):
            self.rejected_unknown += 1
            fut.set_result({"status": "failed", "error": "unknown_or_closed_render_session"})
            return fut
        self._sessions[session_id]["touched"] = self._clock()
        uid = unit.get("unit_id")
        key = (session_id, generation)
        if uid and uid in self._dropped.get(key, ()):
            # 断流时没送达的段：不算"已完成"，重发要真的再合成一次（下面会把它从作废账里划掉）
            self._dropped[key].discard(uid)
            self._done_units.get(key, set()).discard(uid)
        elif uid and (uid in self._done_units.get(key, ()) or uid in self._inflight.get(key, ())):
            # 同世代同 unit 只渲染一次：已完成的和**正在途中的**都算（并发重发也只跑一次推理）
            self.stats["duplicate"] += 1
            fut.set_result({"status": "duplicate", "unit_id": uid})
            return fut
        if len(self._jobs) >= self.max_queued:
            # 方案 §3.4 的待发上限：宁可明确拒绝一段，也不让队列无界堆积
            self.stats["rejected"] += 1
            fut.set_result({"status": "failed",
                            "error": "queue_full: %d 段在等（上限 %d）" % (len(self._jobs), self.max_queued)})
            return fut
        if uid:
            self._inflight.setdefault((session_id, generation), set()).add(uid)   # 登记在途，失败/取消时释放
        job = _Job(session_id, generation, dict(unit), fut)
        job.state = self._sessions[session_id]
        self._jobs.append(job)
        self.stats["queued"] += 1
        self._ensure_worker()
        self._wake.set()
        return fut

    def _retire(self, session_id, generation):
        """把该世代标记为退役（取消或显式 close），此后同世代的新段一律拒绝。

        语义（与方案 §3.3 的会话状态机对齐）：**一个世代 = 一个回合**，回合内单元会**陆续到达**，
        所以同一个 generation 允许送多批 `/v2/render`；收尾由协调器显式 `close`（或 `cancel`）宣告，
        不拿"某批发完 done"当回合结束——那只代表这一批渲染完了。
        """
        self._retired[session_id] = max(self._retired.get(session_id, generation), generation)

    def close(self, session_id, generation):
        """Close input; drain accepted work/watchers before releasing the registration."""
        if not self.accepts(session_id, generation):
            return False
        self._sessions[session_id]["closed"] = True
        self._retire(session_id, generation)
        self._release(session_id, generation)
        return True

    def _drop_ledgers(self, session_id, generation):
        self._done_units.pop((session_id, generation), None)
        self._inflight.pop((session_id, generation), None)
        self._dropped.pop((session_id, generation), None)      # 作废账同生共死

    def cancel(self, session_id, generation):
        """幂等取消：未起跑的段出队（结果置 cancelled），在跑的段跑完丢结果，SSE 端收到信号。"""
        if not isinstance(generation, int) or isinstance(generation, bool):
            raise ValueError("generation 必须是整数（世代单调递增，不能拿字符串当世代）")
        key = (session_id, generation)
        state = self._sessions.get(session_id) if isinstance(session_id, str) else None
        if not state or generation != state["generation"] or state["cancelled"]:
            return False
        state["cancelled"] = state["closed"] = True
        self._retire(session_id, generation)
        self._drop_ledgers(session_id, generation)        # 取消也清账：退役的世代不再收新段，账本没用
        for job in list(self._jobs):
            if job.key == key:
                self._jobs.remove(job)
                self.stats["cancelled"] += 1
                if not job.future.done():
                    job.future.set_result({"status": "cancelled"})
        ev = self._cancel_events.get(key)
        if ev is not None:
            ev.set()
        self._release(session_id, generation)
        return True

    def withdraw(self, future):
        """摘掉**还没起跑**的 job（中断的那条流）：在跑的摘不掉，跑完丢结果。

        在途登记要一起释放——否则同 `unit_id` 重发会被判 duplicate 静默吞掉（复核二轮问题 1）。
        """
        for job in list(self._jobs):
            if job.future is future:
                self._jobs.remove(job)
                uid = job.unit.get("unit_id")
                if uid:
                    self._inflight.get(job.key, set()).discard(uid)
                if not job.future.done():
                    job.future.set_result({"status": "cancelled"})
                self.stats["withdrawn"] += 1
                self._release(job.session_id, job.generation)
                return True
        return False

    def _ensure_worker(self):
        if self._worker is None or self._worker.done():
            self._worker = asyncio.get_event_loop().create_task(self._run())

    async def _run(self):
        while True:
            if not self._jobs:
                self._wake.clear()
                await self._wake.wait()
                continue
            job = self._jobs.popleft()
            if job.state["cancelled"]:
                if not job.future.done():
                    job.future.set_result({"status": "cancelled"})
                continue
            self._running = job
            self.stats["started"] += 1
            _uid = job.unit.get("unit_id") or "-"
            _t_run = time.monotonic()
            _mode = caption_mode_of(job.unit)      # free 实验单元在日志里一眼能看出来
            print("[render_queue] %s unit=%s queue_ms=%d%s"
                  % (job.session_id, _uid, int((_t_run - job.queued_at) * 1000),
                     " caption_mode=%s" % _mode if _mode else ""), flush=True)
            if log_text_on():                  # 块序号 → 这块实际念的日语（默认关；有标签时连标签一起记）
                speech_log(_uid, speech_logged_text(job.unit))
            try:
                res = await asyncio.to_thread(self._render_one, job)
            except Exception as e:
                res = {"status": "failed", "error": "%s: %s" % (type(e).__name__, str(e)[:200])}
            finally:
                self._running = None
            if job.state["cancelled"]:
                # 在跑的 GPU 段不能中断，但**结果丢弃**（旧世代一律不播）
                self.stats["discarded_running"] += 1
                res = {"status": "cancelled"}
            else:
                self.stats["ok" if res["status"] == "ok" else "failed"] += 1
                uid = job.unit.get("unit_id")
                if uid:
                    self._inflight.get(job.key, set()).discard(uid)     # 一出结果就放掉在途登记
                    if res["status"] == "ok":
                        # 同世代同 unit 只渲染一次：同一回合可以分多批请求，重发的那份不能再出一次声
                        self._done_units.setdefault(job.key, set()).add(uid)
            if not job.future.done():
                # 最终状态（codex：S 断流后 I 侧继续跑的任务也必须有结局记录，否则看不出
                # 后续请求是不是被一个已超时但仍在跑的任务堵住）。synth_ms 是**合成调用墙钟耗时**，
                # 含 `_run_infer` 与其文件读写，不是纯 GPU 时间。secs/cps 见 `_audio_note`。
                note = " ".join(p for p in (_audio_note(job, res), _quality_note(job, res)) if p)
                print("[render_queue] %s unit=%s final=%s synth_ms=%s wall_ms=%d cancelled=%s %s"
                      % (job.session_id, _uid, res.get("status"), res.get("synth_ms"),
                         int((time.monotonic() - _t_run) * 1000),
                         self.is_cancelled(job.session_id, job.generation),
                         note), flush=True)
                job.future.set_result(res)
            self._release(job.session_id, job.generation)

    # ---------------- 单段渲染 ----------------
    def _render_one(self, job):
        """一段 = 一个唯一临时目录；读完立刻删（两个会话不会互相覆盖文件）。

        渲完先自检（2026-10-30）：原始 wav 截在响处、或 albion 的 F0 中位掉进男声区，就换随机
        seed 再渲，最多重渲**两次**（共 3 次尝试）；哪次既不男声也不截尾就立刻停。三次都不达标
        时按「不男声 > 不截尾 > F0 更高」取最好的那次。

        2026-11-08：另加一条独立判据 —— 第一遍既没截尾也不是男声，但**尾部静音 < 0.3s**（模型念
        到预算末尾，句尾被挤掉，11-08 现场 `1:2` 只有 0.10s），就把目标时长 ×1.25 再渲**一次**
        （`min_seconds` 覆盖，见 `_stretch_seconds`），最终行标 `rerender=tail_tight`；重渲后仍紧
        就按「尾巴更长」挑。这条只加一次尝试，不占用上面男声/截尾那两次重渲的名额。
        单元显式带 seed（听测配对）时原样透传、**不重渲**：那是别人量过的条件，不能偷偷换。
        日志里的 seed 是真正传给 `_run_infer` 的值（见 `_random_seed`）。
        """
        d = tempfile.mkdtemp(prefix="irodori_%s_" % _safe_name(job.unit.get("unit_id") or "u"),
                             dir=self._tmp_root)
        try:
            unit = job.unit
            ship = str(unit.get("voice") or DEFAULT_SHIP).strip().lower()
            fixed = unit.get("seed")
            tries = []
            _t_synth = time.monotonic()

            def attempt(n, extra=None):
                seed = fixed if (n == 1 and fixed is not None) else _random_seed()
                got = self._synth(dict(unit, seed=seed, **(extra or {})), os.path.join(d, "seg%d.wav" % n))
                # 合成腿可能返回 2 元组（老接口/测试桩）或 3 元组（多了「被时长下限抬过」标记）
                sr, wave = got[0], got[1]
                floor = got[2] if len(got) > 2 else None
                # 2026-12-17：段尾残声（静了很久又冒出半声笑）在两个引擎都裁掉；裁完再自检，
                # 免得残声被当成「截在响处」白重渲一次。
                wave, trim = _trim_tail_residue(wave, sr)
                q = _quality(sr, wave, ship, text=unit.get("text"),
                             family=unit.get("family") or unit.get("style"))
                q["tail_cut_s"] = trim["cut_s"]
                tries.append(dict(q, seed=seed, sr=sr, wave=wave, floor=floor))
                return tries[-1]

            first = attempt(1)
            reason = _bad_reasons(first)
            retry_error = None
            skipped = None
            if fixed is None and reason:
                sid, gen = getattr(job, "session_id", None), getattr(job, "generation", None)
                if sid is not None and self.is_cancelled(sid, gen):
                    # 这一段已经取消了：重渲出来的结果照样会被丢弃，别再白烧 GPU（OBS 抢卡时尤其贵）
                    skipped = "skipped_cancelled"
                else:
                    for n in (2, 3):
                        try:
                            cur = attempt(n)
                        except Exception as e:      # noqa: BLE001 - 重渲失败不能连累已经拿到的那几次
                            retry_error = "%s: %s" % (type(e).__name__, str(e)[:120])
                            print("[render_queue] %s unit=%s rerender=%s 失败，保留已拿到的结果: %s"
                                  % (getattr(job, "session_id", "-"),
                                     job.unit.get("unit_id") or "-", reason, retry_error), flush=True)
                            break
                        if not _bad_reasons(cur):
                            break                   # 不男声也不截尾：立刻停，不再往下渲
            elif fixed is None and _tail_tight(first):
                # 2026-11-08：模型贴着预算收尾（尾静音 < 0.3s）⇒ **换 seed、同预算**再抽一次
                # （TAIL_STRETCH=1.0；拒绝采样，不靠放慢语速）。重渲用的 seed 由 attempt() 现取
                # （n≥2 一律 `_random_seed()`），所以两遍不再是同一个 seed。
                # 取消过的块不重渲（结果反正会被丢）；最多一次，重渲后仍紧就按「尾巴更长」挑。
                sid, gen = getattr(job, "session_id", None), getattr(job, "generation", None)
                reason = "tail_tight"
                if sid is not None and self.is_cancelled(sid, gen):
                    skipped = "skipped_cancelled"
                else:
                    try:
                        attempt(2, {"min_seconds": _stretch_seconds(first, unit)})
                    except Exception as e:          # noqa: BLE001 - 重渲失败保留第一次的结果
                        retry_error = "%s: %s" % (type(e).__name__, str(e)[:120])
                        print("[render_queue] %s unit=%s rerender=tail_tight 失败，保留已拿到的结果: %s"
                              % (getattr(job, "session_id", "-"),
                                 job.unit.get("unit_id") or "-", retry_error), flush=True)
            if reason == "tail_tight":
                picked = max(range(len(tries)), key=lambda i: _tail_rank(tries[i]))
            else:
                picked = max(range(len(tries)), key=lambda i: _rank(tries[i]))
            best = tries[picked]
            return {"status": "ok", "sr": best["sr"], "wave": best["wave"],
                    "floor": best.get("floor"),
                    "synth_ms": int((time.monotonic() - _t_synth) * 1000),
                    "seed": best["seed"],
                    "quality": [{k: t.get(k) for k in ("seed", "tail_db", "f0_hz", "male", "clip",
                                                       "tail_sil_s", "drift", "tail_cut_s")}
                                for t in tries],
                    "picked": picked + 1, "rerender": reason,
                    "rerender_skipped": skipped,
                    "retry_error": retry_error,
                    "explicit_seed": fixed is not None}
        finally:
            shutil.rmtree(d, ignore_errors=True)

    # ---------------- 事件流 ----------------
    async def events(self, session_id, generation, units, fmt="wav"):
        """逐段产出事件（SSE 用）：audio_chunk 成组、unit.failed 明确原因、done 汇总、render.cancelled 收尾。"""
        key = (session_id, generation)
        cancel_ev = self.watch(session_id, generation)
        cancel_task = asyncio.ensure_future(cancel_ev.wait())   # 不给 wait() 传协程（3.11 起移除）
        done_units = failed = chunks = 0
        delivered_idx = 0         # 已交付到第几个单元（**在发帧那一处**推进，别拿 chunks 反推）
        finished = False          # 正常收尾（发完 done）才置 True；否则视为断线/中断 → 只作废这一段
        cur_fut = None
        try:
            for i, u in enumerate(units):
                if self.is_cancelled(session_id, generation):
                    yield self._ev("render.cancelled", {"session_id": session_id,
                                                        "generation": generation, "emitted": chunks})
                    return
                fut = self.submit(session_id, generation, u)
                cur_fut = fut
                await asyncio.wait([fut, cancel_task], return_when=asyncio.FIRST_COMPLETED)
                if self.is_cancelled(session_id, generation) or not fut.done():
                    yield self._ev("render.cancelled", {"session_id": session_id,
                                                        "generation": generation, "emitted": chunks})
                    return
                res = fut.result()
                base = {"unit_id": u.get("unit_id"), "sub_index": u.get("sub_index", i),
                        "session_id": session_id, "generation": generation}
                if res["status"] == "cancelled":
                    yield self._ev("render.cancelled", dict(base, emitted=chunks))
                    return
                if res["status"] == "duplicate":
                    delivered_idx = i + 1     # 早先那条流已经送达过：不算"未交付"
                    continue          # 同世代同 unit 已出过声：不当失败，也不重发音频
                if res["status"] == "failed":
                    failed += 1
                    delivered_idx = i + 1     # 失败已明确报给客户端（unit.failed），也不算"未交付"
                    yield self._ev("unit.failed", dict(base, error=res.get("error"),
                                                       text=(u.get("text") or "")[:60]))
                    continue
                try:
                    _t_enc = time.monotonic()
                    audio = await asyncio.to_thread(self._encode, res["wave"], res["sr"], fmt)
                    print("[render_queue] %s unit=%s encode_ms=%d"
                          % (session_id, u.get("unit_id") or "-",
                             int((time.monotonic() - _t_enc) * 1000)), flush=True)
                except Exception as e:
                    failed += 1
                    delivered_idx = i + 1
                    yield self._ev("unit.failed", dict(base, error="encode: %s: %s"
                                                       % (type(e).__name__, str(e)[:160])))
                    continue
                if self.is_cancelled(session_id, generation):
                    # 编码期间被取消：编码结果必须丢掉，一个字节都不发（复核发现的问题 1）
                    yield self._ev("render.cancelled", dict(base, emitted=chunks))
                    return
                chunks += 1
                done_units += 1
                delivered_idx = i + 1          # 这一段的帧**真的发出去了**才算交付
                yield self._ev("audio_chunk", dict(
                    base, format=fmt, sr=res["sr"], samples=len(res["wave"]),
                    style=u.get("style") or u.get("family"), scene=u.get("scene_id"),
                    audio_base64=base64.b64encode(audio).decode()))
            if self.is_cancelled(session_id, generation):
                yield self._ev("render.cancelled", {"session_id": session_id,
                                                    "generation": generation, "emitted": chunks})
                return
            yield self._ev("done", {"session_id": session_id, "generation": generation,
                                    "units": len(units), "audio": done_units, "failed": failed,
                                    "status": "partial" if failed else "complete"})
            finished = True
        finally:
            if not finished:
                # 断线 / 生成器被关闭 / 中途异常：**只作废这一段**——在跑的 GPU 段跑完、结果丢弃、
                # 一个字节都不发；**世代不失效**（原来这里调 cancel()，等于客户端断一次就把整轮
                # 后续单元全判死）。v2 契约下世代由协调器**显式** close/cancel 决定；单个单元流被
                # 中断（例如单元预算到点）不能毒死同回合剩下的单元——P4 集成时发现。
                self._aborted_streams += 1
                if cur_fut is not None and not cur_fut.done():
                    self.withdraw(cur_fut)     # 还没起跑的段直接摘掉：不许白烧一次 GPU（复核二轮问题 1）
                # 还没送达的段记进"作废账"：合成过也可能，但帧没到客户端 ⇒ 同世代重发**要真的再
                # 合成一次**，不能被判 duplicate 静默吞掉。按**遍历位置**记，不能拿出音频数反推
                # （遇到 duplicate 跳过或 unit.failed 时两者不等 —— 复核二轮问题 2）。
                if self.accepts(session_id, generation):
                    dropped = self._dropped.setdefault(key, set())
                    for u in units[delivered_idx:]:
                        if u.get("unit_id"):
                            dropped.add(u["unit_id"])
            cancel_task.cancel()
            # Release synchronously before another cancellation can interrupt cleanup awaits.
            self.unwatch(session_id, generation)
            await asyncio.gather(cancel_task, return_exceptions=True)

    @staticmethod
    def _ev(name, payload):
        import json
        return "event: %s\ndata: %s\n\n" % (name, json.dumps(payload, ensure_ascii=False))


def _safe_name(name):
    """临时目录名必须**文件系统安全**：unit_id 形如 `会话:世代:序号`，Windows 上 `:` 直接报
    WinError 123（P4 联调时真撞到：整条链路都通了，卡在建临时目录）。"""
    return re.sub(r"[^0-9A-Za-z_.-]", "_", str(name))[:24] or "u"


def _mount(app, path, endpoint, methods):
    """挂路由：**先删同路径的旧路由**再挂。

    生产 app 里早就注册过 `/tts`、`/tts_stream`（也许还有 `/v2/render`），而 FastAPI 不会用后注册的
    覆盖先注册的——"装上了新接线，请求却仍走旧处理函数"就是这么来的（复核发现的问题 1）。
    """
    app.router.routes = [r for r in app.router.routes if getattr(r, "path", None) != path]
    app.add_api_route(path, endpoint, methods=methods)


TOKEN_COUNT = None       # 由服务进程注入真 tokenizer 计数（见 irodori_serve._token_count）；None = 不检查
# token / 字数上限：默认是 v4.1 底模（max_text_len=256 含 BOS ⇒ 正文 255；200 字是队列自己的
# 守卫）；v5 底模 max_text_len=1024，启动时由 irodori_serve 按引擎调大（`TOKEN_LIMIT`/`MAX_TEXT_CHARS`）。
TOKEN_LIMIT = SP.TOKEN_LIMIT
MAX_TEXT_CHARS = 200

# ---- 实验用自由描述（caption_mode="free"）----------------------------------------
# 生产为什么要白名单：**为音质**，不是为安全（后端只听 127.0.0.1，网关也不会发这个字段）。
# 训练集外的 caption 是分布外条件，模型只能"猜"—— 所以默认路径必须继续只认 7 条训练锚。
# 但"能不能听懂"这件事本身要能量：这个 opt-in 模式只为评测台开关，不进任何生产路径。
CAPTION_MODES = ("free",)
FREE_CAPTION_MAX = 120          # 自由描述上限（字）。底模 caption 预算 512 token，120 字远在以内。
FREE_CFG_MIN, FREE_CFG_MAX = 1.5, 7.0


def caption_mode_of(u):
    """单元上的实验模式：None = 生产码本路径；"free" = 自由描述实验路径。"""
    mode = (u or {}).get("caption_mode")
    return mode if isinstance(mode, str) and mode in CAPTION_MODES else None


def _codebook_version_for(plan_version):
    """该计划版本该用哪个码本号（v4 起是 v2 码本）。"""
    return (CB.CODEBOOK_VERSION_V2 if plan_version >= SP.PLAN_VERSION_V4
            else CB.CODEBOOK_VERSION)


def free_caption_error(caption):
    """自由描述能不能进推理：非空、≤120 字、无控制字符（Cc/Cf/Cs）。返回原因或 None。"""
    if not isinstance(caption, str) or not caption.strip():
        return "必须是非空字符串"
    if len(caption) > FREE_CAPTION_MAX:
        return "过长（%d 字 > %d），先压短再送" % (len(caption), FREE_CAPTION_MAX)
    if any(unicodedata.category(ch) in ("Cc", "Cf", "Cs") for ch in caption):
        return "含控制字符（换行/制表/零宽/代理）：只收可见字符"
    return None


def _finite_number(x):
    """合法数值：非 bool、可转 float、有限。"""
    if isinstance(x, bool):
        return None
    try:
        f = float(x)
    except (TypeError, ValueError):
        return None
    return None if (f != f or f in (float("inf"), float("-inf"))) else f


def _check_unit(u, i, plan_version=2):
    """校验一份计划单元：字段类型、数值范围、以及 family/caption/cfg **三者自洽**。

    "字段齐全"不等于"计划可信"（复核发现的问题 4）：caption/cfg 必须等于该 family 的标准值，
    否则任意 caption、越界或 NaN 的 cfg 都能进推理。

    v3（2026-09-28）：族与 caption 不再一一对应（同族有弱/强两条训练锚），所以改成
    **白名单校验** —— (family, caption) 必须是 `emotion_codebook` 里训过的组合，cfg 必须等于
    该族的规定值。v2 走下面原样不变的老路径（回归逐字节不变）。

    v2 码本之后（2026-10-26）：带 `caption_mode: "free"` 的单元走**实验路径** —— 放行任意
    自由描述（≤120 字、无控制字符）与 1.5–7.0 的任意 cfg，只为让评测台量"现有 LoRA 能不能
    听懂训练集外的描述"。**不带这个字段时行为逐条不变**（生产网关从不发它）；family 仍须合法，
    codebook_version 若给出仍要与计划版本对得上。
    """
    for k in ("unit_id", "text", "caption", "family"):
        if not isinstance(u.get(k), str) or not u[k].strip():
            return "unit[%d] 计划不可信：%s 必须是非空字符串" % (i, k)
    if len(u["text"]) > MAX_TEXT_CHARS:
        return "unit[%d] text 过长（%d 字符）" % (i, len(u["text"]))
    tagged = u.get("text_tagged")      # 2026-12-17：可选的带标签文本（v5 念它；v4.1 忽略）
    if tagged is not None and not isinstance(tagged, str):
        return "unit[%d] text_tagged 必须是字符串：%r" % (i, type(tagged).__name__)
    if TOKEN_COUNT is not None:
        # astra-3 §2.3.4：200 字符只是队列自己的守卫，**底模真正吃的是 token**（256 含 BOS）。
        # 超预算时模型会**静默右截断**（尾部条件整句丢失）—— 这里宁可显式失败，也不假装成功。
        try:
            n = TOKEN_COUNT(u["text"])
        except Exception as e:
            # 计数失败**不能**放过：本机实测 200 字符可达 801 token，放过就等于让它被底模
            # 静默右截断（尾部条件整句丢失）。宁可显式失败（Sol 第 6 轮第二反例）。
            return ("unit[%d] token 计数失败（%s: %s）：无法确认预算，拒绝放行"
                    % (i, type(e).__name__, str(e)[:80]))
        if n is not None and n > TOKEN_LIMIT:
            return ("unit[%d] text 超 token 预算（%d > %d）：模型会静默截断，"
                    "请先按句界切开再送" % (i, n, TOKEN_LIMIT))
    sd = u.get("seed")            # 可选：听测/实验用的配对随机种子（astra-3 §4.1）；生产默认不带
    if sd is not None and (isinstance(sd, bool) or not isinstance(sd, int)
                           or not 0 <= sd <= 2 ** 31 - 1):
        return "unit[%d] seed 非法：%r（要 0..2^31-1 的整数）" % (i, sd)
    fam = u["family"]
    if fam not in SP.FAMILIES:
        return "unit[%d] 未知 family %r（合法：%s）" % (i, fam, ",".join(sorted(SP.FAMILIES)))
    cfg = _finite_number(u.get("cfg"))
    if cfg is None or cfg <= 0 or cfg > 20:
        return "unit[%d] cfg 非法：%r" % (i, u.get("cfg"))
    mode = u.get("caption_mode")
    if mode is not None:
        if not isinstance(mode, str) or mode not in CAPTION_MODES:
            return ("unit[%d] caption_mode 非法：%r（只认 %s；缺省=生产码本路径）"
                    % (i, mode, "/".join(CAPTION_MODES)))
        why = free_caption_error(u["caption"])
        if why:
            return "unit[%d] free 模式 caption %s" % (i, why)
        if not FREE_CFG_MIN <= cfg <= FREE_CFG_MAX:
            return ("unit[%d] free 模式 cfg 越界：%s（允许 %.1f–%.1f；生产锚才锁族值）"
                    % (i, u.get("cfg"), FREE_CFG_MIN, FREE_CFG_MAX))
        if u.get("scene_id") is not None and _finite_number(u["scene_id"]) is None:
            return "unit[%d] scene_id 非法：%r" % (i, u.get("scene_id"))
        if u.get("codebook_version") is not None:
            cb_ver = _codebook_version_for(plan_version)
            if u["codebook_version"] != cb_ver:
                return ("unit[%d] codebook_version 与 plan_version 不匹配：%r 应为 %r"
                        % (i, u["codebook_version"], cb_ver))
        return None
    if plan_version >= SP.PLAN_VERSION_V3:
        cb_ver = _codebook_version_for(plan_version)
        if u.get("codebook_version") is not None and u["codebook_version"] != cb_ver:
            return ("unit[%d] codebook_version 与 plan_version 不匹配：%r 应为 %r"
                    % (i, u.get("codebook_version"), cb_ver))
        if cb_ver >= CB.CODEBOOK_VERSION_V2 and u.get("codebook_version") is None:
            # v4 必须**显式**声明码本号：缺字段就无从核对，不能默默按新码本放行（复核反例）
            return "unit[%d] plan v4 必须带 codebook_version（应为 %d）" % (i, cb_ver)
        want = CB.allowed_pairs(cb_ver).get((fam, u["caption"]))
        if want is None:
            return ("unit[%d] v3 码本外的条件：family=%s caption=%r（只允许训练集里出现过的锚）"
                    % (i, fam, u["caption"]))
        # cfg 必须等于**该族**的值，不是"某个族的值"：跨族组合是没训过的条件
        if abs(cfg - want) > 1e-6:
            return ("unit[%d] v3 cfg 与该族不符：family=%s 应为 cfg=%s，收到 cfg=%s"
                    % (i, fam, want, cfg))
        if u.get("scene_id") is not None and _finite_number(u["scene_id"]) is None:
            return "unit[%d] scene_id 非法：%r" % (i, u.get("scene_id"))
        return None
    cap, want_cfg = SP.FAMILIES[fam]
    if u["caption"] != cap or abs(cfg - want_cfg) > 1e-6:
        return ("unit[%d] 计划与 family 不符：family=%s 应为 caption=%r cfg=%s，"
                "收到 caption=%r cfg=%s" % (i, fam, cap, want_cfg, u["caption"], cfg))
    if u.get("scene_id") is not None and _finite_number(u["scene_id"]) is None:
        return "unit[%d] scene_id 非法：%r" % (i, u.get("scene_id"))
    return None


def install(app, queue=None, all_ships=None):
    """把 `/v2/render`、`/v2/render/cancel`、`/v2/render/stats` 挂到 I 已有 app 上。

    生产落地：`iq = RenderQueue(synth=...)` 后
    `render_queue.install(app, iq, all_ships=all_ships())`；
    旧的 `/tts`、`/tts_stream` 交给 `serve_v2.install` 重挂到同一条队列（本模块不管它们）。
    """
    from fastapi import Request
    from fastapi.responses import JSONResponse, StreamingResponse

    q = queue or RenderQueue()
    ships = {str(s).strip().lower() for s in (all_ships or ()) if str(s).strip()}

    class RenderResponse(StreamingResponse):
        async def stream_response(self, send):
            async def bounded_send(message):
                await asyncio.wait_for(send(message), timeout=q.send_timeout)
            try:
                await super().stream_response(bounded_send)
            finally:
                # A peer that stops reading cannot retain a watcher indefinitely.
                close = getattr(self.body_iterator, "aclose", None)
                if close is not None:
                    await close()

    async def v2_render_open(request: Request):
        try:
            body = await request.json()
            voice = body.get("voice")
            if not isinstance(voice, str) or (ships and voice not in ships):
                raise ValueError("unknown_voice")
            sid, generation = q.open(voice)
        except OverflowError:
            return JSONResponse({"ok": False, "error": "render_session_capacity"}, status_code=429)
        except (ValueError, TypeError, AttributeError):
            return JSONResponse({"ok": False, "error": "bad_request"}, status_code=400)
        return {"ok": True, "session_id": sid, "generation": generation,
                "epoch": q.epoch, "render_lifecycle_version": 2}

    async def v2_render(request: Request):
        try:
            body = await request.json()
        except Exception as e:
            return JSONResponse({"status": "failed", "stage": "render",
                                 "error": "bad_request: %s" % str(e)[:120]}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        session_id = body.get("session_id")
        generation = body.get("generation")
        units = body.get("units") or []
        if not isinstance(units, list) or any(not isinstance(u, dict) for u in units):
            return JSONResponse({"error": "bad_units"}, status_code=400)
        if session_id is None or generation is None or not units:
            return JSONResponse({"status": "failed", "stage": "render",
                                 "error": "missing session_id/generation/units"}, status_code=400)
        if not isinstance(generation, int) or isinstance(generation, bool):
            return JSONResponse({"status": "failed", "stage": "render",
                                 "error": "bad_generation: 必须是整数"}, status_code=400)
        if not isinstance(session_id, str):
            return JSONResponse({"error": "bad_session_id"}, status_code=400)
        if not q.accepts(session_id, generation, body.get("voice")):
            q.rejected_unknown += 1
            return JSONResponse({"error": "unknown_or_closed_render_session"}, status_code=410)
        pv = body.get("plan_version")
        if pv not in (PLAN_VERSION, SP.PLAN_VERSION_V3, SP.PLAN_VERSION_V4, SP.PLAN_VERSION_V5,
                      SP.PLAN_VERSION_V6):
            return JSONResponse({"status": "failed", "stage": "render",
                                 "error": "plan_version_mismatch: 需要 %d/%d/%d/%d/%d，收到 %r"
                                          % (PLAN_VERSION, SP.PLAN_VERSION_V3,
                                             SP.PLAN_VERSION_V4, SP.PLAN_VERSION_V5,
                                             SP.PLAN_VERSION_V6, pv)},
                                status_code=400)
        voice = str(body.get("voice") or "").strip().lower()
        if ships and voice not in ships:
            return JSONResponse({"status": "failed", "stage": "render",
                                 "error": "unknown_voice: %r（本机合法音色：%s）"
                                          % (voice, ",".join(sorted(ships)))}, status_code=400)
        for i, u in enumerate(units):
            bad = _check_unit(u, i, pv)
            if bad:
                return JSONResponse({"status": "failed", "stage": "render", "error": bad},
                                    status_code=400)
        fmt = body.get("format") or "wav"
        if not isinstance(fmt, str):
            return JSONResponse({"error": "bad_format"}, status_code=400)
        fmt = fmt.strip().lower()
        if fmt not in ("wav", "mp3", "ogg", "opus", "flac"):
            return JSONResponse({"status": "failed", "stage": "render",
                                 "error": "unsupported_format: %r" % fmt}, status_code=400)
        for u in units:
            u["voice"] = voice
        return RenderResponse(q.events(session_id, generation, units, fmt),
                                 media_type="text/event-stream",
                                 headers={"Cache-Control": "no-cache"})

    async def v2_render_cancel(request: Request):
        try:
            body = await request.json()
        except Exception as e:
            return JSONResponse({"ok": False, "error": "bad_request: %s" % str(e)[:120]}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        session_id, generation = body.get("session_id"), body.get("generation")
        if not isinstance(session_id, str) or generation is None:
            return JSONResponse({"ok": False, "error": "missing session_id/generation"}, status_code=400)
        if not isinstance(generation, int) or isinstance(generation, bool):
            return JSONResponse({"ok": False, "error": "bad_generation: 必须是整数"}, status_code=400)
        return JSONResponse({"ok": True, "cancelled": q.cancel(session_id, generation),
                             "queued": q.queued, "running": q.running is not None})

    async def v2_render_close(request: Request):
        """回合正常结束（方案 §3.3 的 session.finished）：世代退役，之后同世代不再收新段。

        与 `cancel` 的区别是语义：close 表示"这一回合我要的活儿已经发完了"，不丢结果、不发取消信号；
        协调器每回合收尾都要调它，否则 `_done_units` 会一直挂着这一代的账本。
        """
        try:
            body = await request.json()
        except Exception as e:
            return JSONResponse({"ok": False, "error": "bad_request: %s" % str(e)[:120]}, status_code=400)
        if not isinstance(body, dict):
            return JSONResponse({"error": "bad_request"}, status_code=400)
        session_id, generation = body.get("session_id"), body.get("generation")
        if not isinstance(session_id, str) or not isinstance(generation, int) or isinstance(generation, bool):
            return JSONResponse({"ok": False, "error": "missing/bad session_id or generation"},
                                status_code=400)
        changed = q.close(session_id, generation)
        return JSONResponse({"ok": True, "closed": changed, "session_id": session_id,
                             "generation": generation, "queued": q.queued})

    async def v2_render_stats():
        q.sweep()
        return {"ok": True, "queued": q.queued, "running": q.running is not None, "stats": q.stats,
                "max_queued": q.max_queued, **q.resources()}

    _mount(app, "/v2/render", v2_render, ["POST"])
    _mount(app, "/v2/render/open", v2_render_open, ["POST"])
    _mount(app, "/v2/render/cancel", v2_render_cancel, ["POST"])
    _mount(app, "/v2/render/close", v2_render_close, ["POST"])
    _mount(app, "/v2/render/stats", v2_render_stats, ["GET"])
    previous_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def lifespan(application):
        async with previous_lifespan(application) as state:
            try:
                yield state
            finally:
                await q.aclose()

    app.router.lifespan_context = lifespan
    return app
