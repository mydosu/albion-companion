# -*- coding: utf-8 -*-
"""67 调参脚本 `tests/tts/eval/v5_tune.py` 的不占显卡自检（2026-12-17）。

锁三件事：组合清单与任务书一致（12 个、每个只比 B0 改一处、样本 456 条）；判定规则各至少
一条能抓住错的用例（平手取离 B0 最近的、过关率低的排除、全局参数害别的组、转换组筛坏、
复核方向反过来回到 B0）；脚本自带的 `--selftest` 全过。
"""
import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[2]
EVAL = ROOT / "tests" / "tts" / "eval"
sys.path.insert(0, str(EVAL))

import v5_tune as VT  # noqa: E402


class ComboListTest(unittest.TestCase):
    def test_combos_match_book(self):
        self.assertEqual(VT.check_combos(), [])
        self.assertEqual(VT.check_plan(), [])
        ids = [c["id"] for c in VT.COMBOS]
        for cid in ("B0", "text4", "text5", "tag3", "tag7", "style3", "lora300",
                    "nolora", "dur11", "style_ja", "S_simple", "T_graded"):
            self.assertIn(cid, ids)
        self.assertEqual(VT.COMBO_BY_ID["B0"]["env"], {})
        self.assertEqual(VT.COMBO_BY_ID["S_simple"]["lines"], "S")
        self.assertEqual(VT.COMBO_BY_ID["T_graded"]["lines"], "T")

    def test_two_changes_is_caught(self):
        bad = [VT.combo("bad", {"ALBION_V5_CFG_TEXT": "4", "ALBION_V5_CFG_TAG": "3"})]
        self.assertTrue(any("改了 2 处" in p for p in VT.check_combos(bad)))

    def test_group_labels_map_to_data(self):
        lines, _ = VT.load_lines()
        self.assertEqual({l["group"] for l in lines}, {"transition", "soft", "calm"})
        self.assertEqual(VT.GROUP_OF, {"T": "transition", "S": "soft", "C": "calm"})


class RuleTest(unittest.TestCase):
    def test_pick_whisper_min_and_tie(self):
        st = {"B0": {"mean_error": 2.0, "pass_rate": 0.9},
              "style_ja": {"mean_error": 1.9, "pass_rate": 0.9},
              "text4": {"mean_error": 1.95, "pass_rate": 0.9},
              "text5": {"mean_error": 1.0, "pass_rate": 0.9},
              "nolora": {"mean_error": 1.5, "pass_rate": 0.5}}
        got = VT.pick_whisper(["B0", "style_ja", "text4", "text5", "nolora"], st, st["B0"])
        self.assertEqual(got["chosen"], "text5", "错字最少且过关率不低")
        self.assertIn("nolora", got["rejected"])
        st2 = dict(st, text5=dict(st["text5"], mean_error=1.85))
        got2 = VT.pick_whisper(["B0", "style_ja", "text4", "text5"], st2, st2["B0"])
        self.assertEqual(got2["chosen"], "style_ja", "平手（<0.3）取 style_ja")

    def test_harm_and_conversion_and_review(self):
        stats = {("B0", "C"): {"mean_error": 1.0}, ("B0", "T"): {"mean_error": 2.0},
                 ("text5", "C"): {"mean_error": 1.4}, ("text5", "T"): {"mean_error": 2.0},
                 ("style_ja", "C"): {"mean_error": 1.0}, ("style_ja", "T"): {"mean_error": 2.0}}
        self.assertTrue(VT.harms_others("text5", stats), "平静句多 0.4 字要否掉")
        self.assertFalse(VT.harms_others("style_ja", stats))
        tstats = {("B0", "T"): {"mean_error": 2.0, "pass_rate": 0.9, "max_sil": 0.5},
                  ("tag3", "T"): {"mean_error": 2.1, "pass_rate": 0.9, "max_sil": 0.5},
                  ("tag7", "T"): {"mean_error": 2.0, "pass_rate": 0.9, "max_sil": 1.3},
                  ("text5", "T"): {"mean_error": 2.0, "pass_rate": 0.8, "max_sil": 0.5}}
        self.assertFalse(VT.conversion_bad("tag3", tstats), "多 0.1 字不算坏")
        self.assertTrue(VT.conversion_bad("tag7", tstats), "句内静音 1.3s 要记坏")
        self.assertTrue(VT.conversion_bad("text5", tstats), "过关率变差要记坏")
        self.assertFalse(VT.review_decision(2.0, 1.5)["keep"], "复核变差要回到 B0")
        self.assertTrue(VT.review_decision(1.4, 1.5)["keep"])


class SelftestTest(unittest.TestCase):
    def test_script_selftest_passes(self):
        self.assertEqual(VT.run_selftest(SimpleNamespace()), 0)


if __name__ == "__main__":
    unittest.main()
