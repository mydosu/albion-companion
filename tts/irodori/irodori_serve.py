# -*- coding: utf-8 -*-
"""Irodori-TTS 后端服务（v2）：调用方只发文本，**风格全由后端自动决定**。

设计要点
1) 自动风格：对每一行/句判断情绪（emoji → 拟声词/暧昧词 → 关键词规则），自动生成日语 caption
   并设置对应的 cfg-scale-caption（风格强度）。调用方不需要懂 caption。
2) 常驻模型：monkeypatch 掉 InferenceRuntime.from_key 做缓存 → 模型只加载一次，
   每句仍走官方 infer.py 完整逻辑（LoRA / 参考音 / caption 都不变）。单句约 2-5 秒。
3) 新旧合成端点共用 render_queue；规划由 scene_plan 提供，句间保留 0.10s 静音。
4) 兼容 GPT-SoVITS /tts 协议（voice 名 albion-irodori），也支持情感覆盖字段 style_override。
"""
import glob
import json
import os
import sys
import tempfile

ROOT = os.path.dirname(os.path.abspath(__file__))  # 相对本文件，搬到哪都能用
os.chdir(ROOT)
sys.path.insert(0, ROOT)
os.environ.setdefault("HF_ENDPOINT", "https://hf-mirror.com")

# 参考音（各船目录）在 tts/ref_audio/，站点级资产不入库；换位置用 local.env 的 ALBION_REF_AUDIO
AUDIO_ROOT = os.environ.get("ALBION_REF_AUDIO") or os.path.join(os.path.dirname(os.path.dirname(ROOT)), "tts", "ref_audio")
SHIPS = ("albion", "taihou", "shinano", "brest", "jinshi")
DEFAULT_SHIP = os.environ.get("TTS_DEFAULT_VOICE", "albion").strip().lower() or "albion"  # 换角色：设此环境变量，默认 albion

# 2026-12-18：v4.1 已下线，引擎只留 v5（config/local.env 的 ALBION_TTS_ENGINE=v5 / irodori）。
# 填 v4 或未知值时打一行提示并按 v5 跑，不报错。
import tts_engine
ENGINE = tts_engine.engine_name()
if not tts_engine.engine_known():
    _raw_engine = tts_engine.engine_raw()
    if _raw_engine == "v4":
        print("[irodori] ALBION_TTS_ENGINE=v4（v4.1 已下线），改按 v5 跑", flush=True)
    else:
        print("[irodori] 未知 ALBION_TTS_ENGINE=%r，按 v5 跑（合法值：v5 / irodori）"
              % _raw_engine, flush=True)


# ---------------- 船只列表与参考音：ships.json 可追加新船名 ----------------
SHIPS_JSON = os.path.join(ROOT, "ships.json")
_ships_cfg = (None, {})                 # (mtime, 文件内容)


def _load_ships_json():
    """读 ships.json（改了自动生效）；文件不存在 → 空表，全部走代码内默认。"""
    global _ships_cfg
    try:
        mt = os.path.getmtime(SHIPS_JSON)
    except OSError:
        mt = None
    if mt != _ships_cfg[0]:
        cfg = {}
        if mt is not None:
            try:
                with open(SHIPS_JSON, encoding="utf-8-sig") as f:
                    cfg = json.load(f)
                print(f"[irodori] ships.json 已载入（覆盖 {len(cfg)} 船）", flush=True)
            except Exception as e:      # 编辑到一半/写坏：用上次的配置，别把服务带崩
                print(f"[irodori] ships.json 读取失败（沿用上次配置）: {e}", flush=True)
                _ships_cfg = (None, _ships_cfg[1])
                return _ships_cfg[1]
        _ships_cfg = (mt, cfg)
    return _ships_cfg[1]


def all_ships():
    """默认五船 + ships.json 里新增的船（默认在前）"""
    return list(SHIPS) + [k for k in _load_ships_json() if k not in SHIPS and not k.startswith("_")]


def refs_for_ship(ship: str):
    """该船的兜底参考音列表（来自 `tts/ref_audio/<ship>/`）。"""
    au = os.path.join(AUDIO_ROOT, ship)
    pref = [os.path.join(au, f) for f in ("004.wav", "068.wav", "072.wav", "003.wav")]
    refs = [r for r in pref if os.path.isfile(r)]
    if not refs:
        refs = sorted(glob.glob(os.path.join(au, "*.wav")))[:4]
    return refs


# ---------------- 常驻模型（v5） ----------------
import engine_v5 as _engine_v5
_V5 = _engine_v5.Engine(refs_for_ship=refs_for_ship)
CKPT = _V5.cfg["checkpoint"]        # token 守卫与 /health 跟着 v5 的 checkpoint
print("[irodori] 引擎=v5（v5 目录 %s；ALBION_IRODORI_V5 可改）" % _V5.cfg["root"], flush=True)


def _run_infer(text, caption, cfg_caption, out_wav, ship=DEFAULT_SHIP, seed=None,
               min_seconds=None, duration_report=None, text_tagged=None):
    return _V5.run_infer(text, caption, cfg_caption, out_wav, ship, seed=seed,
                         min_seconds=min_seconds, duration_report=duration_report,
                         text_tagged=text_tagged)


from fastapi import FastAPI
import time
import uvicorn

PORT = 9889
app = FastAPI()


@app.get("/health")
def health():
    out = {s: _V5.ship_status(s, refs_for_ship(s)) for s in all_ships()}
    return {"ok": True, "engine": ENGINE, "model_loaded": _V5._runtime is not None, "ships": out}


# ── v2 接线（P8）：新 /v2/*；旧 /tts、/tts_stream 先摘后挂，排同一条 GPU 队列 ──
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import render_queue as _rq, scene_plan as _sp, serve_v2 as _sv2         # noqa: E402
_queue = _rq.RenderQueue(
    synth=lambda unit, out_wav: _rq.run_infer_synth(unit, out_wav, _run_infer, DEFAULT_SHIP))
_rq.install(app, _queue, all_ships=all_ships())
# v5 的两处口径：男声漂移按段判（v5_scene_ab 同一套判据）；token 预算按 v5 底模
# （max_text_len=1024）；正文长度上限 400 字（桥 v5 切段上限 120 朗读字）。
_rq.MALE_GUARD_MODE = "segment"
_rq.TOKEN_COUNT = _V5.token_count
_rq.TOKEN_LIMIT = _V5.token_limit()
_rq.MAX_TEXT_CHARS = 400
_sp.install(app)          # /v2/plan —— 漏了 S 侧第一步就 404（P7 真机实测踩到）
_sv2.install(app, _queue, all_ships=all_ships(), default_ship=DEFAULT_SHIP)


def _warmup():
    """启动监听前走生产规划与合成腿，预热 WAV 用完即删。"""
    segs, plan, scenes, styles = _sv2.legacy_plan("こんにちは。")
    with tempfile.TemporaryDirectory(prefix="irodori_warmup_") as directory:
        for i, seg in enumerate(segs):
            unit = _sv2._seg_unit(i, seg, plan, styles, scenes, DEFAULT_SHIP)
            _rq.run_infer_synth(unit, os.path.join(directory, "seg.wav"), _run_infer, DEFAULT_SHIP)


if __name__ == "__main__":
    print(f"[irodori] 引擎={ENGINE} 船: {', '.join(all_ships())}  (单进程常驻 v5 模型)", flush=True)
    for s in all_ships():
        st = _V5.ship_status(s, refs_for_ship(s))
        print(f"  {s:8s} lora={'有(%s)' % st['lora_path'] if st['lora'] else '无'} "
              f"embed={'有(%s)' % st['embed_path'] if st['ref_embed'] else '无'} "
              f"兜底refs={st['refs']}", flush=True)
    # 冷启动预热：模型是懒加载的，不预热的话第一个用户单元要独自承担模型加载。
    # ponytail: 用真实合成而不是空跑 —— 只有真跑才触发同一套加载路径；不碰任何模型质量参数。
    _t_warm = time.monotonic()
    try:
        print("[irodori] 预热中（加载模型 + 首推理）…", flush=True)
        _warmup()
        st_default = _V5.ship_status(DEFAULT_SHIP, refs_for_ship(DEFAULT_SHIP))
        print("[irodori] 预热完成 %.1fs（model_loaded=%s lora_loaded=%s）—— 此后首个请求不再承担模型加载"
              % (time.monotonic() - _t_warm, _V5._runtime is not None, st_default["lora_loaded"]),
              flush=True)
    except Exception as e:
        print("[irodori] 预热失败: %s: %s" % (type(e).__name__, str(e)[:160]), flush=True)
        # **必须**让本次启动失败：否则端口可用会被当成模型就绪，而实际上第一个请求仍要承担加载。
        # 「服务 up 即已就绪」这句承诺只有在预热真的成功时才成立（codex 复核）。
        raise
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning", access_log=False)
