# -*- coding: utf-8 -*-
"""翻译首腿对比探针（2026-12-08）：group/ds vs DS v4.1 flash，生产同款 payload，逐句交替串行各打一次。
首腿(group/ds)带 reasoning_effort=low（生产首腿口径）；退路(DS)不带。结果写 tests/output/。只在生产 magpie 上打一轮。
"""
from pathlib import Path
import json, statistics, sys, time
ROOT = Path(__file__).resolve().parents[3]
sys.path[:0] = [str(ROOT / "tts/irodori"), str(ROOT / "tts/stream")]
import bridge

# 参数 swap：group/ds 不带 effort、DS 带 low（对照组）；默认：group/ds 带 low、DS 不带（上一轮）
SWAP = "swap" in sys.argv[1:]
LEGS = [("group/ds", SWAP is False), ("commandcode/deepseek/deepseek-v4.1-flash", SWAP)]
ZH = ["指挥官，早上好，今天也要好好吃早饭哦。",
      "这么晚了还在看文件，要不要先休息一下，我去给你泡杯热茶？",
      "嗯，我知道了，这件事交给我吧，一定不会让你失望的。",
      "刚才的演习结束了，大家都平安回来了，你可以放心了。",
      "诶？今天的点心是你特地给我留的吗？谢、谢谢你，我会珍惜地吃掉的。",
      "外面下雨了呢，要是出门的话，请一定带上伞，别着凉了。",
      "今天的巡逻路线已经确认好了，如果遇到敌舰的话，我会第一时间通知你，请不要担心。"]
JA = ["日向で丸くなってうたた寝している猫ちゃんを見ていると、本当に眠気がうつってしまいそうですね",
      "体も眠気を感じてきたことですし、このまま素直にお布団に入りましょう。もう2時過ぎですよ、早くお休みになりませんか…？"]
jobs = [("zh2ja", t, bridge.TRANSLATE_PROMPT + bridge.EMOTION_PROMPT) for t in ZH] + \
       [("ja2zh", t, bridge.CAPTION_PROMPT) for t in JA]
rows = []
for kind, text, prompt in jobs:
    for model, effort in LEGS:
        p = {"model": model, "stream": False,
             "messages": [{"role": "system", "content": prompt}, {"role": "user", "content": text}]}
        if effort:
            p["reasoning_effort"] = bridge.MAGPIE_EFFORT or "low"
        t0 = time.monotonic()
        txt, why = bridge._magpie_once(p, timeout=60)
        dt = time.monotonic() - t0
        ok = False
        if kind == "zh2ja" and txt:
            ja, emo = bridge._parse_emotion_json(txt)
            ok = bool(ja) and emo is not None
        elif kind == "ja2zh":
            ok = bool(txt)
        rows.append(dict(kind=kind, model=model, sec=round(dt, 2), ok=ok, why=why, out_len=len(txt)))
        print(kind, model, round(dt, 2), ok, why, flush=True)
out = ROOT / ("tests/output/translate_leg_bench_20261208%s.json" % ("_swap" if SWAP else ""))
out.write_text(json.dumps(rows, ensure_ascii=False, indent=1), encoding="utf-8")
for model, _ in LEGS:
    s = sorted(r["sec"] for r in rows if r["model"] == model)
    print("SUMMARY", model, "n=%d p50=%.2f max=%.2f ok=%d/%d fail=%s" % (
        len(s), statistics.median(s), max(s), sum(r["ok"] for r in rows if r["model"] == model), len(s),
        [r["why"] for r in rows if r["model"] == model and r["why"]]))
