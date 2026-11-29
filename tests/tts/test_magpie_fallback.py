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
import io
import json
import os
import sys
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tts/irodori"), str(ROOT / "tts/stream")]
import bridge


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


if __name__ == "__main__":
    unittest.main(verbosity=2)
