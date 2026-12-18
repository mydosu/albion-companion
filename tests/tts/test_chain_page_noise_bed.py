# -*- coding: utf-8 -*-
"""盲听页生成器的句尾噪声底（2026-12-17，12-17 D07 误报「截尾」）。

主力机扬声器 APO 遇到数字全零会砍掉末 ~60 ms，盲听页裸 `<audio>`  playback 原来没有生产壳
`streaming-playback.ts` 的 -84 dBFS 噪声底；生成器 `tests/tts/eval/chain_page.py` 现在把同口径
（1s 均匀噪声循环、播放时起、停播/结束后 0.25s 停）的 Web Audio 脚本拼进页面。
这里只锁脚本内容，不写页面、不碰音频。
"""
import pathlib
import sys
import tempfile
import unittest

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tests" / "tts" / "eval"))

import chain_page as CP  # noqa: E402


class NoiseBedScriptTest(unittest.TestCase):
    def test_page_js_carries_noise_bed(self):
        js = CP.page_js([{"q": 1, "id": "D01"}, {"q": 18, "id": "I06"}])
        self.assertIn("-84", js, "电平口径必须写死 -84 dBFS")
        self.assertIn("Math.pow(10, -84 / 20) * Math.sqrt(3)", js, "均匀噪声：RMS = peak/√3")
        self.assertIn("createBuffer(1, ctx.sampleRate, ctx.sampleRate)", js, "1s 循环缓冲")
        self.assertIn("bed.loop = true", js)
        self.assertIn("bed.connect(ctx.destination)", js)
        self.assertIn("250", js, "停播/结束后 0.25s 停")
        for ev in ("'play'", "'pause'", "'ended'", "'error'"):
            self.assertIn("addEventListener(%s" % ev, js, ev)
        # 题目输出逻辑仍在（Q S 注入 + 复制行）
        self.assertIn('"id": "D01"', js)
        self.assertIn("refresh();", js)
        self.assertIn("navigator.clipboard", js)

    def test_noise_bed_is_last_and_does_not_break_page_js_format(self):
        """`PAGE_JS % json` 只吃一个占位符：噪声底必须拼在后面，不能被 % 格式化吃掉。"""
        js = CP.page_js([{"q": 1, "id": "D01"}])
        self.assertEqual(js.count("const QS = "), 1)
        self.assertTrue(js.rstrip().endswith("addEventListener('error', stopNoiseBed, true);"))
        self.assertNotIn("%s", js)
        self.assertNotIn("%d", js)

    def test_generator_does_not_run_on_import(self):
        """导入生成器只拿脚本，不许读写 tests/output 或重生成旧页面。"""
        self.assertTrue(callable(CP.main))
        self.assertIn("listen-chain-20261217", str(CP.PAGE))


class LeakCheckTest(unittest.TestCase):
    """泄露检查只扫用户看得见的文字 + 文件名（#77）：自带 NOISE_BED_JS 的 `new AC()` 不许误报。"""

    def _page(self, body="<p>题目</p>"):
        js = CP.page_js([{"q": 1, "id": "D01"}])
        return ("<!DOCTYPE html><html><head><style>%s</style></head><body>%s"
                "<script>%s</script></body></html>" % (CP.CSS, body, js))

    def test_noise_bed_page_does_not_flag_js_new(self):
        page = self._page()
        self.assertIn("new AC()", page, "噪声底脚本里确实有 JS 关键字 new")
        self.assertEqual(CP.leak_check(page), [], "整页源码里有 new 但可见文字没有：不报")

    def test_visible_version_words_still_reported(self):
        """可见文字里写 v5 / v4 / irodori 仍然要报（别把检查放太松）。"""
        for word in ("v5", "v4", "v41", "irodori"):
            hits = CP.leak_check(self._page("<p>这是 %s 的音频</p>" % word))
            self.assertTrue(any(word in h for h in hits), (word, hits))
        # 标签属性/可见文本之外（如 <title>）也算用户看得见的文字
        hits = CP.leak_check(self._page("<p>ok</p>").replace("<html>", "<html><title>v5 盲听</title>"))
        self.assertTrue(any("v5" in h for h in hits), hits)
        # 仅出现在脚本里的普通文本不算（脚本源码不扫）
        self.assertEqual(CP.leak_check(self._page(
            '<p>正常页</p><script>const note = "v5 is hidden in source";</script>')), [])

    def test_filename_version_words_still_reported(self):
        with tempfile.TemporaryDirectory(prefix="leak77_") as d:
            (pathlib.Path(d) / "q01_v5.wav").write_bytes(b"")
            (pathlib.Path(d) / "q02_A.wav").write_bytes(b"")
            self.assertEqual(CP.leak_check(self._page(), page_dir=d),
                             ["filename word v5: q01_v5.wav"])


if __name__ == "__main__":
    unittest.main()
