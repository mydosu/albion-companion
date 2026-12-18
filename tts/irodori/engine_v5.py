# -*- coding: utf-8 -*-
"""Irodori v5 合成腿（2026-12-17）：9889 进程里**只换「合成这一句」**。

为什么用 v5 自己的 venv 跑同一份 `irodori_serve.py`：v5 与 v4.1 的 python 包同名
（都叫 `irodori_tts`），同一进程只能有一套。9889 的 HTTP 契约、单 GPU 队列、渲后守卫、
日志全部复用原来那套；这里只提供同签名的 `run_infer(...)`，内部调 v5 的
`InferenceRuntime`（常驻，不每句重载）—— 写法照 `tests/tts/eval/v5_scene_ab.py`
里已经跑通的 `v5_runtime()` / `render_n_attempt()`。

配置（全部可用环境变量覆盖，默认值就是阿尔比恩定稿那套，见 `config/local.env.example`）：
  * `ALBION_IRODORI_V5`   v5 目录（自带 .venv 与权重；默认 `<仓库>/tts/irodori-v5`）
  * `ALBION_V5_CHECKPOINT` 底模（默认 `checkpoints/v5-Small/model.safetensors`）
  * `ALBION_V5_LORA`      阿尔比恩 LoRA 目录（默认 `outputs/albion_lora/checkpoint_0000100`）
  * `ALBION_V5_EMBED`     阿尔比恩说话人嵌入（默认 `outputs/albion_si/checkpoint_0001250.speaker.safetensors`）
  * `ALBION_V5_CFG_TEXT / CFG_TAG / CFG_SPEAKER / CFG_STYLE`（默认 5 / 5 / 5 / 5）
  * `ALBION_V5_STEPS`（默认 40）、`ALBION_V5_DURATION_SCALE`（默认 1.0）
  * `ALBION_V5_CODEC_DEVICE`（默认 cuda）、`ALBION_V5_CODEC_PRECISION`（默认 bf16）
路径类配置写相对路径时相对 v5 目录解析；写绝对路径就用它。

音色：albion 用上面的嵌入 + LoRA（缺文件就退回参考音 / 不挂 LoRA，并打一行日志）；
别的船用 v4.1 现有的参考音列表（`refs_for_ship` 传进来），不挂 LoRA。
"""
import os
import secrets
import sys
import time

import voice_caption

HERE = os.path.dirname(os.path.abspath(__file__))
DEFAULT_V5_ROOT = os.path.join(os.path.dirname(HERE), "irodori-v5")

DEFAULTS = {
    "checkpoint": "checkpoints/v5-Small/model.safetensors",
    "lora": "outputs/albion_lora/checkpoint_0000100",
    "embed": "outputs/albion_si/checkpoint_0001250.speaker.safetensors",
    "cfg_text": 5.0,
    "cfg_tag": 5.0,
    "cfg_speaker": 5.0,
    "cfg_style": 5.0,
    "num_steps": 40,
    "duration_scale": 1.0,
    "codec_device": "cuda",
    "codec_precision": "bf16",
}
ENV_NAMES = {
    "root": "ALBION_IRODORI_V5",
    "checkpoint": "ALBION_V5_CHECKPOINT",
    "lora": "ALBION_V5_LORA",
    "embed": "ALBION_V5_EMBED",
    "cfg_text": "ALBION_V5_CFG_TEXT",
    "cfg_tag": "ALBION_V5_CFG_TAG",
    "cfg_speaker": "ALBION_V5_CFG_SPEAKER",
    "cfg_style": "ALBION_V5_CFG_STYLE",
    "num_steps": "ALBION_V5_STEPS",
    "duration_scale": "ALBION_V5_DURATION_SCALE",
    "codec_device": "ALBION_V5_CODEC_DEVICE",
    "codec_precision": "ALBION_V5_CODEC_PRECISION",
}
_PATH_KEYS = ("checkpoint", "lora", "embed")
_FLOAT_KEYS = ("cfg_text", "cfg_tag", "cfg_speaker", "cfg_style", "duration_scale")
_INT_KEYS = ("num_steps",)
# 显式关掉某个可选资产（lora / embed）的写法：解析成空串 = 不挂 / 不用
_DISABLED = ("none", "off", "null", "disabled", "base")


def _resolve_path(value, root):
    value = str(value or "").strip()
    if not value:
        return ""
    return value if os.path.isabs(value) else os.path.join(root, value)


def _num(env, key, default):
    raw = str(env.get(ENV_NAMES[key], "") or "").strip()
    if not raw:
        return default
    try:
        return int(raw) if key in _INT_KEYS else float(raw)
    except ValueError:
        raise ValueError("%s=%r 不是数字" % (ENV_NAMES[key], raw))


def config(environ=None):
    """v5 的全部可配项（已解析成绝对路径 / 数值）。配置写错就抛 ValueError，不默默用默认值。"""
    env = os.environ if environ is None else environ
    root = str(env.get(ENV_NAMES["root"], "") or "").strip() or DEFAULT_V5_ROOT
    root = os.path.abspath(root)
    out = {"root": root}
    for key in ("checkpoint", "lora", "embed"):
        raw = str(env.get(ENV_NAMES[key], "") or "").strip() or DEFAULTS[key]
        if key in ("lora", "embed") and raw.lower() in _DISABLED:
            out[key] = ""             # 显式不挂 LoRA / 不用嵌入（空=关，不是"用默认"）
        else:
            out[key] = _resolve_path(raw, root)
    for key in _FLOAT_KEYS:
        out[key] = float(_num(env, key, float(DEFAULTS[key])))
    for key in _INT_KEYS:
        out[key] = int(_num(env, key, int(DEFAULTS[key])))
    for key in ("codec_device", "codec_precision"):
        out[key] = str(env.get(ENV_NAMES[key], "") or "").strip() or DEFAULTS[key]
    if out["codec_device"] not in ("cpu", "cuda"):
        raise ValueError("%s 只认 cpu/cuda（收到 %r）"
                         % (ENV_NAMES["codec_device"], out["codec_device"]))
    if out["codec_precision"] not in ("fp32", "bf16"):
        raise ValueError("%s 只认 fp32/bf16（收到 %r）"
                         % (ENV_NAMES["codec_precision"], out["codec_precision"]))
    if out["codec_device"] == "cpu" and out["codec_precision"] == "bf16":
        raise ValueError("codec 放 CPU 时 bf16 不可用（v5 要求 fp32 或 cuda+bf16）")
    if out["num_steps"] <= 0:
        raise ValueError("%s 必须 > 0（收到 %r）" % (ENV_NAMES["num_steps"], out["num_steps"]))
    if out["duration_scale"] <= 0:
        raise ValueError("%s 必须 > 0（收到 %r）"
                         % (ENV_NAMES["duration_scale"], out["duration_scale"]))
    return out


def resolve_assets(ship, cfg, refs, warn=None):
    """这一条船用哪套音色资产：返回 `{"lora": 路径或 None, "embed": 路径或 None, "refs": [...]}`。

    albion：配置里的嵌入 + LoRA（文件/目录不在就退回参考音 / 不挂 LoRA，并说一声）；
    别的船：各自的参考音列表（v4.1 现有那份），不挂 LoRA。
    """
    ship = (ship or "albion").strip().lower()
    if ship != "albion":
        return {"lora": None, "embed": None, "refs": list(refs or [])}
    embed = cfg.get("embed") if cfg.get("embed") and os.path.isfile(cfg["embed"]) else None
    lora = cfg.get("lora") if cfg.get("lora") and os.path.isdir(cfg["lora"]) else None
    if warn:
        if cfg.get("embed") and not embed:
            warn("[irodori/v5] 说话人嵌入不存在，albion 退回参考音：%s" % cfg.get("embed"))
        if cfg.get("lora") and not lora:
            warn("[irodori/v5] LoRA 目录不存在，albion 不挂 LoRA：%s" % cfg.get("lora"))
    return {"lora": lora, "embed": embed, "refs": [] if embed else list(refs or [])}


def _strip_emoji(text):
    """兜底剥除所有 emoji（v5 未训 emoji，OOV 字节 token 会合成怪异杂音）。"""
    clean, _ = voice_caption.strip_emoji(text or "")
    return clean


def request_kwargs(text, text_tagged, style_caption, seed, cfg, assets):
    """`SamplingRequest` 的 kwargs（纯函数，不 import torch，测试直接调）。

    文本优先用 `text_tagged`（桥写了标签才有），没有就用 `text`；送入前统一剥一次 emoji
    兜底；现有的日文 caption 当 Style caption 传；四个 cfg、步数、时长倍率都来自配置。
    """
    tagged_clean = _strip_emoji(text_tagged) if (text_tagged or "").strip() else ""
    plain_clean = _strip_emoji(text)
    chosen = tagged_clean if tagged_clean.strip() else plain_clean
    kw = {"text": chosen, "seed": seed}
    if style_caption:
        kw["style_caption"] = style_caption
    if assets.get("embed"):
        kw["ref_embed"] = assets["embed"]
    elif assets.get("refs"):
        kw["ref_wavs"] = list(assets["refs"])
    if assets.get("lora"):
        kw["lora_adapter"] = assets["lora"]
    kw.update({
        "cfg_scale_text": cfg["cfg_text"],
        "cfg_scale_tag": cfg["cfg_tag"],
        "cfg_scale_speaker": cfg["cfg_speaker"],
        "cfg_scale_style": cfg["cfg_style"],
        "num_steps": int(cfg["num_steps"]),
    })
    if float(cfg.get("duration_scale") or 1.0) != 1.0:
        kw["duration_scale"] = float(cfg["duration_scale"])
    return kw


def _check_import_root(root):
    """已经导入了 `irodori_tts` 时，确认它来自 v5 目录；来自别处才报错。

    2026-12-17：`token_count()` 自己会先导入 v5 的这个包 ⇒ 「先数 token、后加载模型」时
    `sys.modules` 里已经有 `irodori_tts` 了，原来那条「有就报错」会误伤。只有包**不在**
    v5 目录下时才不允许同进程共用。
    """
    mod = sys.modules.get("irodori_tts")
    where = getattr(mod, "__file__", None) if mod is not None else None
    if not where:
        return
    real_root = os.path.normcase(os.path.abspath(root))
    real_file = os.path.normcase(os.path.abspath(where))
    try:
        inside = os.path.commonpath([real_root, real_file]) == real_root
    except ValueError:          # 不同盘符等
        inside = False
    if not inside:
        raise RuntimeError("irodori_tts 已经按别的版本导入过（%s）：必须使用 %s 下的 v5 包"
                           % (where, root))


class Engine:
    """常驻 v5 运行时与一步合成封装。"""

    def __init__(self, refs_for_ship=None, environ=None, log=print):
        self._cfg = None
        self._env = environ
        self._refs_for_ship = refs_for_ship or (lambda ship: [])
        self._log = log
        self._runtime = None
        self._torch = None
        self._meta_cache = None
        self._tok = {}
        self._n = 0

    def ship_status(self, ship, refs=()):
        """该船在 v5 下实际挂上的资产路径与加载状态（供 /health 与启动打印共用）。"""
        assets = resolve_assets(ship, self.cfg, refs)
        loaded_adapters = getattr(self._runtime, "_lora_adapter_names", None)
        lora_loaded = bool(
            assets["lora"]
            and isinstance(loaded_adapters, dict)
            and any(os.path.normcase(os.path.abspath(p)) == os.path.normcase(os.path.abspath(assets["lora"]))
                    for p in loaded_adapters)
        )
        return {
            "lora": bool(assets["lora"]),
            "lora_path": assets["lora"],
            "lora_loaded": lora_loaded,
            "ref_embed": bool(assets["embed"]),
            "embed_path": assets["embed"],
            "refs": len(assets["refs"]),
        }

    # ---------------- 配置 / 路径 ----------------
    @property
    def cfg(self):
        if self._cfg is None:
            self._cfg = config(self._env)
        return self._cfg

    def _ensure_path(self):
        root = self.cfg["root"]
        if not os.path.isdir(root):
            raise RuntimeError("v5 目录不存在：%s（设 %s 指到它）" % (root, ENV_NAMES["root"]))
        if root in sys.path:
            sys.path.remove(root)
        sys.path.insert(0, root)
        _check_import_root(root)       # 已经导入的包必须是 v5 这份（token_count 可能已先导入）

    def _meta(self):
        """v5 checkpoint 的 config_json（只读 safetensors 头，不加载模型）。"""
        if self._meta_cache is None:
            import json
            import struct
            with open(self.cfg["checkpoint"], "rb") as f:
                n = struct.unpack("<Q", f.read(8))[0]
                head = json.loads(f.read(n))
            self._meta_cache = json.loads(head["__metadata__"]["config_json"])
        return self._meta_cache

    def token_limit(self):
        """正文 token 上限（含 BOS；v5 的 encode_strict 直接拿 max_text_len 卡）。"""
        return int(self._meta().get("max_text_len") or 1024)

    def token_count(self, text):
        """正文 token 数（含 BOS）。懒加载 checkpoint 旁的本地 tokenizer（离线、只读 JSON 头）。

        v5 的 tokenizer 没有 v4.1 的 `batch_encode`：`encode()` 直接给 (tokens,) 的 id 向量。
        """
        if "count" not in self._tok:
            self._ensure_path()
            from irodori_tts.tokenizer import PretrainedTextTokenizer
            from irodori_tts.text_normalization import normalize_text
            cfg = self._meta()
            root = os.path.dirname(self.cfg["checkpoint"])
            tokdir = next(p for p in (os.path.join(root, "tokenizer"),
                                      os.path.join(os.path.dirname(root), "tokenizer"))
                          if os.path.exists(os.path.join(p, "tokenizer_config.json")))
            tok = PretrainedTextTokenizer.from_pretrained(
                str(tokdir), add_bos=bool(cfg.get("text_add_bos")), local_files_only=True)

            def _c(t):
                return int(tok.encode(normalize_text(t).strip()).numel())
            self._tok["count"] = _c
        return self._tok["count"](text)

    # ---------------- 加载（只一次，常驻） ----------------
    def _load(self):
        if self._runtime is not None:
            return self._runtime
        self._ensure_path()             # 含「已导入的 irodori_tts 必须是 v5 这份」的检查
        # 分配器少留碎片（整卡 8GB，v5 渲染峰值曾到 7838MB，其中缓存占了大头）；Windows 上
        # 这个开关不支持（torch 会打 warning），所以只在别的平台设。
        if sys.platform != "win32":
            os.environ.setdefault("PYTORCH_CUDA_ALLOC_CONF", "expandable_segments:True")
        import torch
        if not torch.cuda.is_available():
            raise RuntimeError("v5 这个 python 看不到 CUDA：要用 tts/irodori-v5/.venv 启动")
        from irodori_tts.inference_runtime import InferenceRuntime, RuntimeKey
        cfg = self.cfg
        # 编解码器跟 v5_scene_ab 一样放卡上（bf16）：2026-12-17 实测 codec 放 CPU（fp32）时
        # 单句 9.2~9.4s，放卡上 2.5~2.6s（慢 3.5 倍），而整卡峰值 5700 vs 5716 MiB 几乎一样
        # （峰值由采样阶段的模型决定，每句渲完 empty_cache 已经把它还回去了）⇒ 默认放卡上。
        # 想要更省显存：ALBION_V5_CODEC_DEVICE=cpu + ALBION_V5_CODEC_PRECISION=fp32。
        # 权重先在内存里 load 完再 move 到卡（from_key 就是这条路）。
        key = RuntimeKey(checkpoint=cfg["checkpoint"], model_device="cuda",
                         codec_device=cfg["codec_device"],
                         model_precision="bf16", codec_precision=cfg["codec_precision"])
        t0 = time.perf_counter()
        runtime = InferenceRuntime.from_key(key)
        torch.cuda.reset_peak_memory_stats()
        self._runtime = runtime
        self._torch = torch
        self._log("[irodori/v5] 引擎=v5 模型常驻 %.1fs（checkpoint=%s，加载后 allocated=%.0fMB）"
                  % (time.perf_counter() - t0, os.path.basename(cfg["checkpoint"]),
                     torch.cuda.memory_allocated() / 2 ** 20))
        return runtime

    def warmup(self):
        """启动时预热（irodori_serve 的真合成预热会调到这里；这里只保证模型已上卡）。"""
        self._load()

    # ---------------- 合成 ----------------
    def run_infer(self, text, caption, cfg_caption, out_wav, ship="albion", seed=None,
                  min_seconds=None, duration_report=None, text_tagged=None, cfg=None):
        """一句 → 一个 wav。签名与 v4.1 `_run_infer` 一致（多收 `text_tagged`）。

        `cfg_caption` / `min_seconds` / `duration_report` 是 v4.1 的旋钮：v5 用自己的四个 cfg、
        时长倍率与时长预测器，收到就忽略（保持调用契约不变）。
        `cfg`（可选，调参用）：传一份 `config()` 同形的配置覆盖本次调用的参数，模型不重载；
        生产不传，用实例自己的配置。
        """
        runtime = self._load()             # 先把 v5 的路径放进 sys.path，再 import 同名包
        from irodori_tts.inference_runtime import SamplingRequest, save_wav
        cfg = self.cfg if cfg is None else cfg
        assets = resolve_assets(ship, cfg, self._refs_for_ship(ship), warn=self._log)
        used_seed = int(seed) if seed is not None else secrets.randbelow(2 ** 31)
        kw = request_kwargs(text, text_tagged, caption, used_seed, cfg, assets)
        req = SamplingRequest(**kw)
        t0 = time.perf_counter()
        try:
            res = runtime.synthesize(req, log_fn=None)
            wall = time.perf_counter() - t0
            save_wav(out_wav, res.audio, res.sample_rate)
        finally:
            self._release_vram()
        self._n += 1
        self._log("[irodori/v5] ship=%s seed=%s audio=%.2fs wall=%.2fs text=%s%s"
                  % (ship, used_seed, float(res.audio.shape[-1]) / float(res.sample_rate),
                     wall, "tagged" if (text_tagged or "").strip() else "plain",
                     " lora=%s" % os.path.basename(assets["lora"]) if assets.get("lora") else ""))
        return out_wav

    def _release_vram(self):
        """每句渲完把缓着的显存还回去（整卡 8GB，别让缓存把别的程序挤到共享内存）。"""
        try:
            torch = self._torch
            if torch is None or not torch.cuda.is_available():
                return
            peak = torch.cuda.max_memory_reserved() / 2 ** 20
            torch.cuda.empty_cache()
            torch.cuda.reset_peak_memory_stats()
            if self._n < 3 or self._n % 20 == 0:
                self._log("[irodori/v5/vram] 本句峰值 reserved=%.0fMB 还回后 allocated=%.0fMB "
                          "reserved=%.0fMB" % (peak, torch.cuda.memory_allocated() / 2 ** 20,
                                               torch.cuda.memory_reserved() / 2 ** 20))
        except Exception:      # noqa: BLE001 — 记账失败不能让合成失败
            pass
