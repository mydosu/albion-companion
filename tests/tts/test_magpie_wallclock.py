# -*- coding: utf-8 -*-
"""`_magpie_once` 的墙钟硬截止（2026-12-08）。

背景：11-29 group/ds 当首腿时出现过「3.2s 首字节后 174s 零 token」——服务端先回响应头，再涓流或挂住。
`urlopen(timeout=)` 只是单次 socket 读的超时，涓流每秒一个字节就能一直续命，整句拖过腿超时、不念。
这里用本地假 HTTP 服务：首腿模型先发头再 ①涓流（每秒 1 字节）②挂住；退路模型正常回。
断言：单次尝试在腿超时 +1s 内返回 "TimeoutError"，且交替逻辑随后真的去打了退路腿。
"""
from pathlib import Path
import json
import socketserver
import sys
import threading
import time
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[2]
sys.path[:0] = [str(ROOT / "tts/irodori"), str(ROOT / "tts/stream")]
import bridge

SLOW_MODEL = "slow/first"
FAST_MODEL = "group/ds"


class _Handler(socketserver.StreamRequestHandler):
    def handle(self):
        length = 0
        while True:
            line = self.rfile.readline()
            if line in (b"\r\n", b""):
                break
            if line.lower().startswith(b"content-length:"):
                length = int(line.split(b":")[1])
        model = json.loads(self.rfile.read(length)).get("model")
        self.server.seen.append(model)
        try:
            if model == FAST_MODEL:
                body = json.dumps({"choices": [{"message": {"content": "おはよう。"}}]}).encode()
                self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                                 b"Content-Length: %d\r\nConnection: close\r\n\r\n" % len(body) + body)
                return
            self.wfile.write(b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                             b"Content-Length: 100000\r\nConnection: close\r\n\r\n")
            self.wfile.flush()
            deadline = time.monotonic() + 15          # 兜底：测试结束后别永远挂着
            while time.monotonic() < deadline and not self.server.stop.is_set():
                if self.server.mode == "trickle":
                    self.wfile.write(b" ")
                    self.wfile.flush()
                time.sleep(1)
        except OSError:
            pass


class _Server(socketserver.ThreadingTCPServer):
    allow_reuse_address = True
    daemon_threads = True


class MagpieWallClock(unittest.TestCase):
    def setUp(self):
        bridge._magpie_down_until = 0.0
        bridge._magpie_compress_down_until = 0.0
        bridge._magpie_fb_down_until = 0.0
        self.srv = _Server(("127.0.0.1", 0), _Handler)
        self.srv.seen, self.srv.stop, self.srv.mode = [], threading.Event(), "trickle"
        threading.Thread(target=self.srv.serve_forever, daemon=True).start()
        self.addCleanup(self._close)
        base = "http://127.0.0.1:%d/v1" % self.srv.server_address[1]
        p = patch.object(bridge, "MAGPIE_BASE", base)
        p.start()
        self.addCleanup(p.stop)

    def _close(self):
        self.srv.stop.set()
        self.srv.shutdown()
        self.srv.server_close()

    def _once(self, mode, model=SLOW_MODEL, timeout=2.0):
        self.srv.mode = mode
        t0 = time.monotonic()
        res = bridge._magpie_once({"model": model, "messages": [{"role": "user", "content": "x"}]},
                                  timeout=timeout)
        return res, time.monotonic() - t0

    def test_涓流响应头后每秒一字节_腿超时内放弃(self):
        res, took = self._once("trickle")
        self.assertEqual(res, ("", "TimeoutError"))
        self.assertLess(took, 3.0, "涓流不许拖过腿超时 + 1s：%.2fs" % took)

    def test_响应头后挂住不发_腿超时内放弃(self):
        res, took = self._once("hang")
        self.assertEqual(res, ("", "TimeoutError"))
        self.assertLess(took, 3.0, "挂住不许拖过腿超时 + 1s：%.2fs" % took)

    def test_正常响应不受影响(self):
        res, took = self._once("hang", model=FAST_MODEL)
        self.assertEqual(res, ("おはよう。", ""))
        self.assertLess(took, 1.5)

    def _alternate(self, mode):
        self.srv.mode = mode
        with patch.object(bridge, "MAGPIE_FALLBACK_MODEL", FAST_MODEL), \
                patch.object(bridge, "MAGPIE_TIMEOUT", 2.0), \
                patch.object(bridge, "MAGPIE_FALLBACK_TIMEOUT", 2.0), \
                patch.object(bridge, "MAGPIE_EFFORT", ""), \
                patch.object(bridge, "_has_other_translate_leg", return_value=False):
            t0 = time.monotonic()
            got = bridge._ask_magpie("早啊。", SLOW_MODEL)
            return got, time.monotonic() - t0

    def test_首腿涓流后交替逻辑接着打退路(self):
        got, took = self._alternate("trickle")
        self.assertEqual(got, "おはよう。")
        self.assertEqual(self.srv.seen, [SLOW_MODEL, FAST_MODEL])
        self.assertLess(took, 3.5)

    def test_首腿挂住后交替逻辑接着打退路(self):
        got, took = self._alternate("hang")
        self.assertEqual(got, "おはよう。")
        self.assertEqual(self.srv.seen, [SLOW_MODEL, FAST_MODEL])
        self.assertLess(took, 3.5)


if __name__ == "__main__":
    unittest.main()
