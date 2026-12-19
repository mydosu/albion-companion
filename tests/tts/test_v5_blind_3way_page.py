# -*- coding: utf-8 -*-
"""三选一盲听页的 TOK（2026-12-19，用户选 C 时结果行成了 `3=undefined`）。

`tests/tts/eval/v5_blind_3way.py` 复用了二选一页（`chain_page.py`）的脚本，里面
`const TOK = {A:"A", B:"B", X:"听不出差别"};` 没有 C，页面的单选值却有 A/B/C/X。
这里锁住两件事：三选一页的 TOK 覆盖页面里每个 radio value；二选一页的 TOK 仍是 A/B/X。
不写页面、不碰音频。
"""
import pathlib
import re
import sys
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "tts" / "eval"))

import chain_page as CP  # noqa: E402
import v5_blind_3way as B3  # noqa: E402

RADIO_RE = re.compile(r'<input type="radio" name="q\d+" value="([^"]+)">')
TOK_RE = re.compile(r"const TOK = (\{[^}]*\});")


def _html():
    items = [{"q": 1, "id": 101, "scene": "打招呼", "ja": "おはよう", "zh": "早上好",
              "files": {"A": "q01_A.wav", "B": "q01_B.wav", "C": "q01_C.wav"}}]
    return B3.page_html(items, "测试角色")


class ThreeWayTokensTest(unittest.TestCase):
    def test_tok_covers_every_radio_value(self):
        html = _html()
        values = set(RADIO_RE.findall(html))
        self.assertEqual(values, {"A", "B", "C", "X"})
        tok = TOK_RE.search(html).group(1)
        self.assertEqual(tok, '{A:"A", B:"B", C:"C", X:"听不出差别"}', tok)
        for v in values:
            self.assertIn('%s:"' % v, tok, (v, tok))

    def test_check_radio_tokens_rejects_value_without_display(self):
        B3.check_radio_tokens(_html())  # 正常页面不报
        with self.assertRaises(SystemExit):
            B3.check_radio_tokens('<input type="radio" name="q01" value="D">')

    def test_tokens_follow_page_positions(self):
        self.assertEqual(list(B3.TOKENS), ["A", "B", "C", "X"])
        self.assertEqual(B3.TOKENS[B3.NO_DIFF], "听不出差别")


class TwoWayPageUnchangedTest(unittest.TestCase):
    def test_default_tok_still_has_no_c(self):
        js = CP.page_js([{"q": 1, "id": "D01"}])
        self.assertIn('const TOK = {A:"A", B:"B", X:"听不出差别"};', js)
        self.assertNotIn('C:"C"', js)


if __name__ == "__main__":
    unittest.main()
