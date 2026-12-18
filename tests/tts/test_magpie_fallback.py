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
        with patch.dict(os.environ, {"TTS_TRANSLATE_CC_FALLBACK": "0"}, clear=False), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_magpie_once", return_value=("おはよう。", "")) as once:
            self.assertEqual(bridge._ask_magpie("早啊。", "commandcode/ds"), "おはよう。")
            self.assertEqual(once.call_count, 1)

    def test_first_leg_failure_falls_back_once(self):
        """首腿空 ⇒ 用退路模型再打一次，并把退路的译文交回去。"""
        calls = []

        def fake_once(payload, timeout=None):
            calls.append(payload["model"])
            if payload["model"] == "group/ds":
                return '{"ja":"おはよう。"}', ""
            return "", "HTTPError"

        with patch.dict(os.environ, {"TTS_TRANSLATE_CC_FALLBACK": "0"}, clear=False), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            out = bridge._ask_magpie("早啊。", "commandcode/ds")
        self.assertTrue(out.startswith("{"))
        self.assertEqual(calls[-1], "group/ds")
        self.assertEqual(calls.count("group/ds"), 1)

    def test_no_fallback_configured_keeps_old_behaviour(self):
        """有外部老腿且不配 `TTS_TRANSLATE_MAGPIE_FALLBACK_MODEL`（默认）⇒ 只打一次返回空串交外部腿。"""
        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", ""), \
                patch.object(bridge, "_cc_keys", return_value=["k"]), \
                patch.object(bridge, "_magpie_once", return_value=("", "HTTPError")) as once:
            self.assertEqual(bridge._ask_magpie("早啊。", "commandcode/ds"), "")
            self.assertEqual(once.call_count, 1)

    # ---- 3. 超时不再试第二种写法 ---------------------------------------------------
    def test_compress_timeout_does_not_burn_a_second_full_timeout(self):
        """有外部老腿时：压思考超时只打一次并进冷却，同一句不再白等首腿第二个超时。"""
        calls = []

        def fake_once(payload, timeout=None):
            calls.append(payload["model"])
            return "", "TimeoutError"

        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_cc_keys", return_value=["k"]), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            bridge._ask_magpie("早啊。", "commandcode/ds")
            first_round = list(calls)
            # 首腿已在冷却里，只该打退路
            calls.clear()
            bridge._magpie_fb_down_until = 0.0
            bridge._ask_magpie("早啊。", "commandcode/ds")

        self.assertEqual(first_round, ["commandcode/ds", "group/ds"],
                         "压思考超时后不该再打一次不压思考的同一腿")
        self.assertEqual(calls, ["group/ds"],
                         "冷却期内直接走退路，不该再白等首腿")

    def test_non_timeout_empty_does_not_set_primary_cooldown(self):
        """空译文（不是超时）⇒ 仍按老规矩只冷却压思考；别把首腿整体冷却掉。"""
        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", ""), \
                patch.object(bridge, "_cc_keys", return_value=["k"]), \
                patch.object(bridge, "_magpie_once", return_value=("", "空译文")):
            bridge._ask_magpie("早啊。", "commandcode/ds")
        self.assertEqual(bridge._magpie_down_until, 0.0)
        self.assertGreater(bridge._magpie_compress_down_until, 0.0)

    # ---- 4. 2026-12-08：以截止时间为准的串行交替重试 ---------------------------------
    def _prod_env(self):
        """生产配置：固定 magpie 首腿 + group/ds 串行退路 + 关 CC 直连 + 无 Codex。"""
        return {
            "TTS_TRANSLATE_ROUTE_PROVIDER": "magpie",
            "TTS_TRANSLATE_ROUTE_MODEL": "commandcode/deepseek/deepseek-v4.1-flash",
            "TTS_TRANSLATE_CC_FALLBACK": "0",
        }

    def _mk_req(self, unit_id, text):
        return bridge_v2.PrepareRequest(
            session_id="s-turn", generation=1, unit_id=unit_id, voice="albion",
            source_range=(0, len(text)), speech_text=text, plan_version=4)

    def _fake_clock(self, start=1000.0):
        """假单调时钟与假 sleep：测试毫秒跑完，精确核对每次超时与总耗时。"""
        clock = [start]

        def mono():
            return clock[0]

        def sleep(dt):
            clock[0] += dt

        return clock, mono, sleep

    def test_primary_timeout_fallback_succeeds_first_try_and_leads_next_sentence(self):
        """① 首腿超时、退路第一次成功 ⇒ 本句出声；下一句因首腿刚失败先试退路。"""
        clock, mono, sleep = self._fake_clock()
        calls = []
        in_flight = [0]
        max_in_flight = [0]
        ok_json = '{"ja":"指揮官、お疲れ様です。","arousal":0.3,"intensity":0.4,"valence":0.5,"phonation":"voiced"}'

        def fake_once(payload, timeout=None):
            in_flight[0] += 1
            max_in_flight[0] = max(max_in_flight[0], in_flight[0])
            try:
                calls.append((payload["model"], payload.get("reasoning_effort"), timeout))
                if payload["model"] == "commandcode/deepseek/deepseek-v4.1-flash":
                    clock[0] += timeout
                    return "", "TimeoutError"
                clock[0] += 1.7
                return ok_json, ""
            finally:
                in_flight[0] -= 1

        svc = bridge_v2.PrepareService(translate=bridge.to_japanese, translate_ex=bridge.to_japanese_ex,
                                       retry_empty=False)
        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_TIMEOUT", 25.0), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "MAGPIE_FALLBACK_TIMEOUT", 15.0), \
                patch.object(bridge, "MAGPIE_BUDGET", 55.0), \
                patch.object(bridge, "_mono", side_effect=mono), \
                patch.object(bridge, "_sleep", side_effect=sleep), \
                patch("time.time", side_effect=mono), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            r0 = asyncio.run(svc._translate_unit(self._mk_req("u:0", "指挥官，辛苦啦。"), time.monotonic()))
            t_after_r0 = clock[0] - 1000.0
            r1 = asyncio.run(svc._translate_unit(self._mk_req("u:1", "先歇一会儿吧。"), time.monotonic()))

        self.assertEqual(r0.status, "ready")
        self.assertEqual(r1.status, "ready")
        self.assertAlmostEqual(t_after_r0, 26.7, places=2)
        self.assertEqual(max_in_flight[0], 1, "任何时刻只能有一个请求在路上")
        self.assertEqual([c[0] for c in calls], [
            "commandcode/deepseek/deepseek-v4.1-flash",
            "group/ds",
            "group/ds",
        ])
        self.assertEqual([c[2] for c in calls], [25.0, 15.0, 15.0])
        self.assertGreater(bridge._magpie_down_until, 0.0)
        self.assertEqual(bridge._magpie_fb_down_until, 0.0)

    def test_both_fail_first_round_third_try_primary_succeeds_before_deadline(self):
        """② 首腿(25s)与退路(15s)前两次全失败，第 3 次（首腿 15s）在截止前成功并清冷却。"""
        clock, mono, sleep = self._fake_clock()
        calls = []
        in_flight = [0]
        max_in_flight = [0]
        ok_json = '{"ja":"はい、指揮官。","arousal":0.2,"intensity":0.3,"valence":0.4,"phonation":"voiced"}'

        def fake_once(payload, timeout=None):
            in_flight[0] += 1
            max_in_flight[0] = max(max_in_flight[0], in_flight[0])
            try:
                calls.append((payload["model"], payload.get("reasoning_effort"), timeout))
                if len(calls) <= 2:
                    clock[0] += timeout
                    return "", "TimeoutError"
                clock[0] += 6.0
                return ok_json, ""
            finally:
                in_flight[0] -= 1

        svc = bridge_v2.PrepareService(translate=bridge.to_japanese, translate_ex=bridge.to_japanese_ex,
                                       retry_empty=False)
        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_TIMEOUT", 25.0), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "MAGPIE_FALLBACK_TIMEOUT", 15.0), \
                patch.object(bridge, "MAGPIE_BUDGET", 55.0), \
                patch.object(bridge, "_mono", side_effect=mono), \
                patch.object(bridge, "_sleep", side_effect=sleep), \
                patch("time.time", side_effect=mono), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            r0 = asyncio.run(svc._translate_unit(self._mk_req("u:0", "第一句。"), time.monotonic()))
            elapsed = clock[0] - 1000.0

        self.assertEqual(r0.status, "ready")
        self.assertAlmostEqual(elapsed, 46.0, places=2)
        self.assertLessEqual(elapsed, 55.0)
        self.assertEqual(max_in_flight[0], 1)
        self.assertEqual(calls, [
            ("commandcode/deepseek/deepseek-v4.1-flash", "low", 25.0),
            ("group/ds", None, 15.0),
            ("commandcode/deepseek/deepseek-v4.1-flash", "low", 15.0),
        ])
        self.assertEqual(bridge._magpie_down_until, 0.0, "首腿成功必须清其冷却")
        self.assertGreater(bridge._magpie_fb_down_until, 0.0)
        self.assertEqual(bridge._magpie_compress_down_until, 0.0, "超时不该关压思考")

    def test_both_legs_always_fail_stops_within_deadline_and_next_unit_still_tries(self):
        """③ 两条腿一直超时：总耗时不超截止(55s)；剩余 <5s 不再发；下一句仍会轮换试到恢复。"""
        clock, mono, sleep = self._fake_clock()
        calls = []
        in_flight = [0]
        max_in_flight = [0]
        ok_json = '{"ja":"大丈夫ですよ。","arousal":0.2,"intensity":0.3,"valence":0.4,"phonation":"voiced"}'

        def fake_once(payload, timeout=None):
            in_flight[0] += 1
            max_in_flight[0] = max(max_in_flight[0], in_flight[0])
            try:
                calls.append((payload["model"], timeout))
                if len(calls) <= 3:
                    clock[0] += timeout
                    return "", "TimeoutError"
                clock[0] += 2.0
                return ok_json, ""
            finally:
                in_flight[0] -= 1

        svc = bridge_v2.PrepareService(translate=bridge.to_japanese, translate_ex=bridge.to_japanese_ex,
                                       retry_empty=False)
        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_TIMEOUT", 25.0), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "MAGPIE_FALLBACK_TIMEOUT", 15.0), \
                patch.object(bridge, "MAGPIE_BUDGET", 55.0), \
                patch.object(bridge, "_mono", side_effect=mono), \
                patch.object(bridge, "_sleep", side_effect=sleep), \
                patch("time.time", side_effect=mono), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            r0 = asyncio.run(svc._translate_unit(self._mk_req("u:0", "第一句。"), time.monotonic()))
            u0_elapsed = clock[0] - 1000.0
            r1 = asyncio.run(svc._translate_unit(self._mk_req("u:1", "第二句。"), time.monotonic()))

        self.assertEqual(r0.status, "failed")
        self.assertLessEqual(u0_elapsed, 55.0, "总耗时不得超过单句截止预算")
        self.assertAlmostEqual(u0_elapsed, 55.0, places=2)
        self.assertEqual(r1.status, "ready", "双腿都冷却时下一句绝不能 0ms 放弃")
        self.assertEqual(max_in_flight[0], 1, "严格串行，任何时刻仅一个请求在路上")
        # u0: 首腿 25 -> 退路 15 -> 首腿 15(达 55s 截止停)；u1: 两条都冷却但退路先失败/先解冷 ⇒ 先试 group/ds
        self.assertEqual(calls, [
            ("commandcode/deepseek/deepseek-v4.1-flash", 25.0),
            ("group/ds", 15.0),
            ("commandcode/deepseek/deepseek-v4.1-flash", 15.0),
            ("group/ds", 15.0),
        ])

    def test_stops_when_remaining_below_min_try_sec(self):
        """剩余时间不足 MAGPIE_MIN_TRY_SEC(5s) 时直接停，不发注定超时的短请求。"""
        clock, mono, sleep = self._fake_clock()
        calls = []

        def fake_once(payload, timeout=None):
            calls.append((payload["model"], timeout))
            # 25 + 15 + 11 = 51s ⇒ 剩 4s < 5s，第 4 次不该发
            clock[0] += 11.0 if len(calls) == 3 else timeout
            return "", "HTTPError(502)" if len(calls) == 3 else "TimeoutError"

        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_TIMEOUT", 25.0), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "MAGPIE_FALLBACK_TIMEOUT", 15.0), \
                patch.object(bridge, "MAGPIE_BUDGET", 55.0), \
                patch.object(bridge, "_mono", side_effect=mono), \
                patch.object(bridge, "_sleep", side_effect=sleep), \
                patch("time.time", side_effect=mono), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            self.assertEqual(bridge.to_japanese_ex("测试。"), ("", None))

        self.assertEqual(len(calls), 3)
        self.assertAlmostEqual(clock[0] - 1000.0, 51.0, places=2)

    def test_fast_502_alternates_with_backoff_and_respects_max_attempts(self):
        """双腿快速 502 时按退避交替重试，到第 4 次恢复即出声；全坏也不越 MAGPIE_MAX_ATTEMPTS。"""
        clock, mono, sleep = self._fake_clock()
        sleeps = []
        calls = []

        def fake_sleep(dt):
            sleeps.append(dt)
            sleep(dt)

        def fake_once(payload, timeout=None):
            calls.append(payload["model"])
            clock[0] += 0.2
            if len(calls) == 4:
                return '{"ja":"おはよう。","arousal":0.2,"intensity":0.3,"valence":0.4,"phonation":"voiced"}', ""
            return "", "HTTPError(502)"

        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_mono", side_effect=mono), \
                patch.object(bridge, "_sleep", side_effect=fake_sleep), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            ja, emo = bridge.to_japanese_ex("早安。")

        self.assertEqual(ja, "おはよう。")
        self.assertIsNotNone(emo)
        self.assertEqual(calls, [
            "commandcode/deepseek/deepseek-v4.1-flash",
            "group/ds",
            "commandcode/deepseek/deepseek-v4.1-flash",
            "group/ds",
        ])
        self.assertTrue(sleeps, "同腿快速连败之间应有短暂退避，避免空转打爆上游")

        # 全坏场景：应停在 MAGPIE_MAX_ATTEMPTS，不会死循环
        calls.clear()
        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_mono", side_effect=mono), \
                patch.object(bridge, "_sleep", side_effect=fake_sleep), \
                patch.object(bridge, "_magpie_once", side_effect=lambda p, timeout=None: (calls.append(p["model"]) or "", "HTTPError(502)")):
            self.assertEqual(bridge.to_japanese_ex("全挂。"), ("", None))
        self.assertEqual(len(calls), bridge.MAGPIE_MAX_ATTEMPTS)

    def test_refusal_switches_leg_without_cooldown_and_all_refused_stops_fast(self):
        """安全拒绝（refusal）不置冷却且本句不再重问该腿，立刻换退路；双拒立刻静音。"""
        refusal = "I cannot fulfill this request. I am unable to translate this."
        ok_json = '{"ja":"んっ……あっ。","arousal":0.8,"intensity":0.8,"valence":0.5,"phonation":"breathy"}'
        calls = []

        def primary_refuses(payload, timeout=None):
            calls.append(payload["model"])
            if payload["model"] == "group/ds":
                return ok_json, ""
            return refusal, ""

        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_magpie_once", side_effect=primary_refuses):
            ja, emo = bridge.to_japanese_ex("嗯……啊。")
        self.assertEqual(ja, "んっ……あっ。")
        self.assertIsNotNone(emo)
        self.assertEqual(calls, ["commandcode/deepseek/deepseek-v4.1-flash", "group/ds"])
        self.assertEqual(bridge._magpie_down_until, 0.0, "安全拒绝不是服务故障，不该把首腿冷却 60s")
        self.assertEqual(bridge._magpie_compress_down_until, 0.0)

        # 两条都拒：各试一次即停，不拖满 55s
        calls.clear()
        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_magpie_once", side_effect=lambda p, timeout=None: (calls.append(p["model"]) or refusal, "")):
            self.assertEqual(bridge.to_japanese_ex("双拒测试。"), ("", None))
        self.assertEqual(calls, ["commandcode/deepseek/deepseek-v4.1-flash", "group/ds"])

    def test_empty_reply_switches_leg_and_recovers(self):
        """空译文算失败，立刻切退路出声。"""
        calls = []
        ok_json = '{"ja":"こんにちは。","arousal":0.2,"intensity":0.3,"valence":0.4,"phonation":"voiced"}'

        def fake_once(payload, timeout=None):
            calls.append(payload["model"])
            return (ok_json, "") if payload["model"] == "group/ds" else ("", "空译文")

        with patch.dict(os.environ, self._prod_env(), clear=False), \
                patch.object(bridge, "HEDGE_S", 0.0), \
                patch.object(bridge, "CODEX_BIN", ""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds"), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            ja, _ = bridge.to_japanese_ex("你好。")
        self.assertEqual(ja, "こんにちは。")
        self.assertEqual(calls, ["commandcode/deepseek/deepseek-v4.1-flash", "group/ds"])

    def test_magpie_once_classifies_http_code_and_wrapped_timeout(self):
        """HTTP 502 带状态码且不关压思考；URLError(TimeoutError) 归一化成 TimeoutError。"""
        err502 = urllib.error.HTTPError("http://127.0.0.1:3425/v1/chat/completions", 502, "Bad Gateway", {}, None)
        with patch("urllib.request.urlopen", side_effect=err502):
            self.assertEqual(bridge._magpie_once({"model": "m", "messages": []}), ("", "HTTPError(502)"))
        err_wrap = urllib.error.URLError(TimeoutError("timed out"))
        with patch("urllib.request.urlopen", side_effect=err_wrap):
            self.assertEqual(bridge._magpie_once({"model": "m", "messages": []}), ("", "TimeoutError"))

        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", ""), \
                patch.object(bridge, "_cc_keys", return_value=["k"]), \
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

    # ---- 4. 退路压思考（FALLBACK_EFFORT，2026-12-08） --------------------------------
    def _fallback_payload(self, effort):
        seen = []

        def fake_once(payload, timeout=None):
            seen.append(payload)
            return "おはよう。", ""

        with patch.object(bridge, "MAGPIE_FALLBACK_EFFORT", effort), \
                patch.object(bridge, "_magpie_once", side_effect=fake_once):
            bridge._magpie_try_fallback("早啊。", "commandcode/ds", "group/ds")
        self.assertEqual(len(seen), 1)
        return seen[0]

    def test_fallback_effort_set_is_sent(self):
        self.assertEqual(self._fallback_payload("low").get("reasoning_effort"), "low")

    def test_fallback_effort_unset_adds_no_field(self):
        self.assertNotIn("reasoning_effort", self._fallback_payload(""))


if __name__ == "__main__":
    unittest.main(verbosity=2)
