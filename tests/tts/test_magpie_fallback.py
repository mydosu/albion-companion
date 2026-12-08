# -*- coding: utf-8 -*-
"""magpie 首腿：浏览器 UA + 串行退路 + 「超时不再试第二种写法」（2026-11-29）。

背景
----
`group/ds` 的成员网关是 Tailscale 上的三台机器，11-29 全不可达 ⇒ 每句白等 20s，然后
「所有腿都没拿到译文，这句不念」⇒ 用户看到的现象是**有字幕没声音**（壳走 caption 兜底）。
翻 magpie 的 app.log 才看清另一件事：magpie 把**调用方的 User-Agent 原样转给上游**，
Command Code 那边有 Cloudflare 的浏览器签名检查（error 1010），`Python-urllib/3.10`
一律 403 —— 不是 key 的问题，440ms 就回。所以三段一起测：

1. 请求必须带浏览器 UA（否则 commandcode/* 全 403）；
2. 首腿没成时**串行**走 `TTS_TRANSLATE_MAGPIE_FALLBACK_MODEL` 一次，首腿成了不许发；
3. 压思考**超时**之后本句不再试"不压思考那一跑"（11-09 定的规矩），直接进退路 ——
   原来首腿 20s 超时后 `to_japanese` 还会再打一次，一句话白等 40s。
"""
from pathlib import Path
import asyncio
import io
import json
import os
import sys
import time
import unittest
import urllib.error
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tts/irodori"), str(ROOT / "tts/stream")]
import bridge
import bridge_v2


class _Resp(io.BytesIO):
    """够 urlopen 用的假响应：`with ... as resp: resp.read()`。"""

    def __enter__(self):
        return self

    def __exit__(self, *exc):
        return False


def _reply(txt):
    return _Resp(json.dumps({"choices": [{"message": {"content": txt}}]}).encode("utf-8"))


class MagpieFallback(unittest.TestCase):
    def setUp(self):
        bridge._magpie_down_until = 0.0
        bridge._magpie_compress_down_until = 0.0
        bridge._magpie_fb_down_until = 0.0

    # ---- 1. UA ------------------------------------------------------------------
    def test_request_carries_a_browser_ua(self):
        """`Python-urllib/x.y` 会被 Command Code 的 Cloudflare 拦成 403（error 1010）。"""
        seen = {}

        def fake_urlopen(req, timeout=None):
            seen["ua"] = req.get_header("User-agent") or req.get_header("User-Agent")
            return _reply("{}")

        with patch("urllib.request.urlopen", side_effect=fake_urlopen):
            bridge._magpie_once({"model": "commandcode/deepseek/deepseek-v4.1-flash",
                                 "messages": [{"role": "user", "content": "x"}]})
        self.assertTrue(seen["ua"], "请求里没有 User-Agent")
        self.assertNotIn("Python-urllib", seen["ua"])
        self.assertIn("Mozilla/5.0", seen["ua"])

    # ---- 2. 串行退路 --------------------------------------------------------------
    def test_first_leg_ok_never_calls_fallback(self):
        """首腿正常回来 ⇒ 退路一次都不发（串行，不是两个付费调用同时打）。"""
        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "grok-2/grok-4.7"), \
                patch.object(bridge, "_magpie_once", return_value=("おはよう。", "")) as once:
            self.assertEqual(bridge._ask_magpie("早啊。", "commandcode/ds"), "おはよう。")
            self.assertEqual(once.call_count, 1)

    def test_first_leg_failure_falls_back_once(self):
        """首腿空 ⇒ 用退路模型再打一次，并把退路的译文交回去。"""
        calls = []

        def fake_once(payload, timeout=None):
            calls.append(payload["model"])
            if payload["model"] == "grok-2/grok-4.7":
                return '{"ja":"おはよう。"}', ""
            return "", "HTTPError"

        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "grok-2/grok-4.7"), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            out = bridge._ask_magpie("早啊。", "commandcode/ds")
        self.assertTrue(out.startswith("{"))
        self.assertEqual(calls[-1], "grok-2/grok-4.7")
        self.assertEqual(calls.count("grok-2/grok-4.7"), 1)

    def test_no_fallback_configured_keeps_old_behaviour(self):
        """不配 `TTS_TRANSLATE_MAGPIE_FALLBACK_MODEL`（默认）⇒ 行为和以前一模一样：空串。"""
        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", ""), \
                patch.object(bridge, "_magpie_once", return_value=("", "HTTPError")) as once:
            self.assertEqual(bridge._ask_magpie("早啊。", "commandcode/ds"), "")
            self.assertEqual(once.call_count, 1)

    # ---- 3. 超时不再试第二种写法 ---------------------------------------------------
    def test_compress_timeout_does_not_burn_a_second_full_timeout(self):
        """压思考超时 ⇒ 只打一次，立刻进冷却 + 退路；不再让老路径白等第二个超时。"""
        calls = []

        def fake_once(payload, timeout=None):
            calls.append(payload["model"])
            return "", "TimeoutError"

        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "grok-2/grok-4.7"), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            bridge._ask_magpie("早啊。", "commandcode/ds")
            first_round = list(calls)
            # 同一句紧接着走老路径（to_japanese）：首腿已在冷却里，只该打退路
            calls.clear()
            bridge._magpie_fb_down_until = 0.0   # 退路的冷却单独测，这里只看首腿会不会被重打
            bridge._ask_magpie("早啊。", "commandcode/ds")

        self.assertEqual(first_round, ["commandcode/ds", "grok-2/grok-4.7"],
                         "压思考超时后不该再打一次不压思考的同一腿")
        self.assertEqual(calls, ["grok-2/grok-4.7"],
                         "冷却期内直接走退路，不该再白等首腿")

    def test_non_timeout_empty_does_not_set_primary_cooldown(self):
        """空译文（不是超时）⇒ 仍按老规矩只跳下一次；别把首腿整体冷却掉。"""
        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", ""), \
                patch.object(bridge, "_magpie_once", return_value=("", "空译文")):
            bridge._ask_magpie("早啊。", "commandcode/ds")
        self.assertEqual(bridge._magpie_down_until, 0.0)
        self.assertGreater(bridge._magpie_compress_down_until, 0.0)

    # ---- 4. 2026-12-08：双腿超时后不得 0ms 判死后续句子 -----------------------------
    def _prod_env(self):
        """贴近 2026-12-08 生产配置：固定 magpie 首腿 + grok 串行退路 + 关 CC 直连 + 无 Codex。"""
        return {
            "TTS_TRANSLATE_ROUTE_PROVIDER": "magpie",
            "TTS_TRANSLATE_ROUTE_MODEL": "commandcode/deepseek/deepseek-v4.1-flash",
            "TTS_TRANSLATE_CC_FALLBACK": "0",
        }

    def _mk_req(self, unit_id, text):
        return bridge_v2.PrepareRequest(
            session_id="s-turn", generation=1, unit_id=unit_id, voice="albion",
            source_range=(0, len(text)), speech_text=text, plan_version=4)

    def test_both_legs_timeout_unit0_retries_and_recovers_in_same_turn(self):
        """首句首腿超时 + 退路超时 ⇒ 本句重试探活首腿即恢复，后续句直接走首腿（不再踩坏退路）。"""
        calls = []
        in_flight = [0]
        max_in_flight = [0]

        def fake_once(payload, timeout=None):
            in_flight[0] += 1
            max_in_flight[0] = max(max_in_flight[0], in_flight[0])
            try:
                calls.append((payload["model"], payload.get("reasoning_effort"), timeout))
                if len(calls) == 1:
                    return "", "TimeoutError"      # 首句第 1 次首腿超时
                if payload["model"] == "grok-2/grok-4.7":
                    return "", "TimeoutError"      # 退路也超时（进入冷却）
                return '{"ja":"指揮官、お疲れ様です。","arousal":0.3,"intensity":0.4,"valence":0.5,"phonation":"voiced"}', ""
            finally:
                in_flight[0] -= 1

        svc = bridge_v2.PrepareService(translate=bridge.to_japanese, translate_ex=bridge.to_japanese_ex)
        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_TIMEOUT", 20.0), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "grok-2/grok-4.7"), \
                patch.object(bridge, "MAGPIE_FALLBACK_TIMEOUT", 20.0), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            r0 = asyncio.run(svc._translate_unit(self._mk_req("u:0", "指挥官，辛苦啦。"), time.monotonic()))
            r1 = asyncio.run(svc._translate_unit(self._mk_req("u:1", "先歇一会儿吧。"), time.monotonic()))

        self.assertEqual(r0.status, "ready")
        self.assertEqual(r1.status, "ready")
        self.assertEqual(max_in_flight[0], 1, "两条付费腿必须严格串行，不得并发")
        # 顺序：首腿超时 -> 退路超时 -> 本句探活首腿(超时封顶 15s，仍带 reasoning_effort=low) -> 下一句直接走首腿
        self.assertEqual([c[0] for c in calls], [
            "commandcode/deepseek/deepseek-v4.1-flash",
            "grok-2/grok-4.7",
            "commandcode/deepseek/deepseek-v4.1-flash",
            "commandcode/deepseek/deepseek-v4.1-flash",
        ])
        self.assertEqual(calls[2][1], "low", "超时后不该关闭压思考")
        self.assertEqual(calls[2][2], bridge.MAGPIE_PROBE_CAP, "探活超时应封顶，避免总耗时越过 60s")
        self.assertEqual(bridge._magpie_down_until, 0.0, "首腿恢复后应立即清除首腿冷却")
        self.assertGreater(bridge._magpie_fb_down_until, 0.0, "坏掉的退路仍应保持冷却")

    def test_unit0_total_failure_does_not_0ms_kill_subsequent_units(self):
        """首句双腿全超时且探活仍挂 ⇒ 首句失败，但后两句绝不 0ms 判死，首腿一恢复立刻出译文。"""
        calls = []

        def fake_once(payload, timeout=None):
            calls.append((payload["model"], payload.get("reasoning_effort"), timeout))
            # 前 3 次全超时：u0 首腿 + u0 退路 + u0 重试探活首腿；第 4 次（u1 探活）首腿恢复
            if len(calls) <= 3:
                return "", "TimeoutError"
            if payload["model"] == "grok-2/grok-4.7":
                return "", "HTTPError(502)"
            return '{"ja":"はい、指揮官。","arousal":0.2,"intensity":0.3,"valence":0.4,"phonation":"voiced"}', ""

        svc = bridge_v2.PrepareService(translate=bridge.to_japanese, translate_ex=bridge.to_japanese_ex)
        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_TIMEOUT", 20.0), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "grok-2/grok-4.7"), \
                patch.object(bridge, "MAGPIE_FALLBACK_TIMEOUT", 20.0), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            r0 = asyncio.run(svc._translate_unit(self._mk_req("u:0", "第一句。"), time.monotonic()))
            r1 = asyncio.run(svc._translate_unit(self._mk_req("u:1", "第二句。"), time.monotonic()))
            r2 = asyncio.run(svc._translate_unit(self._mk_req("u:2", "第三句。"), time.monotonic()))

        self.assertEqual(r0.status, "failed")
        self.assertEqual(r1.status, "ready", "第 2 句必须重新探活首腿，不能被冷却 0ms 判死")
        self.assertEqual(r2.status, "ready", "首腿恢复后第 3 句应直接成功")
        self.assertEqual([c[0] for c in calls], [
            "commandcode/deepseek/deepseek-v4.1-flash",
            "grok-2/grok-4.7",
            "commandcode/deepseek/deepseek-v4.1-flash",
            "commandcode/deepseek/deepseek-v4.1-flash",
            "commandcode/deepseek/deepseek-v4.1-flash",
        ])
        self.assertEqual([c[1] for c in calls if c[0] != "grok-2/grok-4.7"], ["low", "low", "low", "low"])

    def test_magpie_once_classifies_http_code_and_wrapped_timeout(self):
        """HTTP 502 带状态码且不关压思考；URLError(TimeoutError) 归一化成 TimeoutError。"""
        err502 = urllib.error.HTTPError("http://127.0.0.1:3425/v1/chat/completions", 502, "Bad Gateway", {}, None)
        with patch("urllib.request.urlopen", side_effect=err502):
            self.assertEqual(bridge._magpie_once({"model": "m", "messages": []}), ("", "HTTPError(502)"))
        err_wrap = urllib.error.URLError(TimeoutError("timed out"))
        with patch("urllib.request.urlopen", side_effect=err_wrap):
            self.assertEqual(bridge._magpie_once({"model": "m", "messages": []}), ("", "TimeoutError"))

        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", ""), \
                patch.object(bridge, "_magpie_once", return_value=("", "HTTPError(502)")):
            self.assertEqual(bridge._ask_magpie("早啊。", "commandcode/ds"), "")
        self.assertGreater(bridge._magpie_down_until, 0.0)
        self.assertEqual(bridge._magpie_compress_down_until, 0.0, "502 是上游瞬态故障，不该关掉压思考")

    def test_unconfigured_codex_bin_stays_quiet(self):
        """未配置 TTS_TRANSLATE_CODEX_BIN 时静默返回 False，不再打印误导性的文件不存在日志。"""
        with patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "_CODEX_MISSING_LOGGED", False), \
                patch("builtins.print") as printed:
            self.assertFalse(bridge._codex_available())
            printed.assert_not_called()


if __name__ == "__main__":
    unittest.main(verbosity=2)
