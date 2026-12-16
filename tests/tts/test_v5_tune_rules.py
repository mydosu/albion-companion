# -*- coding: utf-8 -*-
"""67 调参脚本 `tests/tts/eval/v5_tune.py` 的不占显卡自检（2026-12-17，收尾改正后）。

锁四件事：
1. 组合清单与任务书一致（14 个 = 12 个原组合 + 2 个复核用叠加组合；每个只比 B0 改一处，
   叠加组合正好改两处且单独放行；样本 492 条）；
2. **音素编辑距离**（67 收尾改正）：写法差异（ほんとう/本当、体じゅう/体中…）转音素后距离是 0，
   真念错 > 0；有真实测量数据时，S 组每个组合的每句音素错要和主脑复核的数逐一对上；
3. **静音按条数比 B0**（67 收尾改正）：旧的「18 条里最长那条 > 1.2s 就淘汰整个组合」不许复活
   —— B0 自己 max_sil=1.28 也不该被筛；B0 1/18 时 3/18 不筛、4/18 才筛；
4. 其余选法不变（过关率不低于 B0、0.3 内平手、TIE_ORDER、全局害别的组、复核方向反过来回 B0），
   盲听页脚本 `v5_tune_page.py` 的自检也过。
"""
import json
import pathlib
import sys
import unittest
from types import SimpleNamespace

ROOT = pathlib.Path(__file__).resolve().parents[2]
EVAL = ROOT / "tests" / "tts" / "eval"
OUT = pathlib.Path(r"D:\AI\Wife\tests\output\tts-v5-tune-20261217")
sys.path.insert(0, str(EVAL))

import v5_tune as VT  # noqa: E402


def _phoneme_means():
    """现有主种子（44/45/46）数据里每个 (组合, 组) 的每句音素错；没数据返回 None。"""
    rj = OUT / "render.jsonl"
    if not rj.is_file():
        return None
    rows = [json.loads(x) for x in rj.read_text(encoding="utf-8").splitlines() if x.strip()]
    meas = {}
    for p in sorted(OUT.glob("measured*.json")):
        meas.update(json.loads(p.read_text(encoding="utf-8")))
    lines = {l["id"]: l for l in json.loads(
        (ROOT / "tests" / "tts" / "data" / "v5_tune_lines.json").read_text(encoding="utf-8"))}
    pairs, keys = [], []
    for r in rows:
        if r["seed"] >= 47:
            continue
        asr = ((meas.get(r["wav"]) or {}).get("asr") or {}).get("asr")
        if not asr:
            continue
        pairs.append((lines[r["id"]]["ja_plain"], asr))
        keys.append((r["combo"], VT.GROUP_SHORT.get(lines[r["id"]]["group"],
                                                     lines[r["id"]]["group"])))
    if not pairs:
        return None
    dist = VT.phoneme_distances(pairs)
    by = {}
    for k, d in zip(keys, dist):
        by.setdefault(k, []).append(d)
    return {k: round(sum(v) / len(v), 2) for k, v in by.items()}


class ComboListTest(unittest.TestCase):
    def test_combos_match_book(self):
        self.assertEqual(VT.check_combos(), [])
        self.assertEqual(VT.check_plan(), [])
        ids = [c["id"] for c in VT.COMBOS]
        for cid in ("B0", "text4", "text5", "tag3", "tag7", "style3", "lora300",
                    "nolora", "dur11", "style_ja", "S_simple", "T_graded",
                    "text5_graded", "text5_simple"):
            self.assertIn(cid, ids)
        self.assertEqual(len(ids), 14)
        self.assertEqual(VT.COMBO_BY_ID["B0"]["env"], {})
        self.assertEqual(VT.COMBO_BY_ID["S_simple"]["lines"], "S")
        self.assertEqual(VT.COMBO_BY_ID["T_graded"]["lines"], "T")
        self.assertEqual(VT.COMBO_BY_ID["text5_simple"]["text"], "ja_tagged_simple")
        self.assertEqual(VT.COMBO_BY_ID["text5_graded"]["text"], "ja_tagged_graded")

    def test_two_changes_is_caught(self):
        bad = [VT.combo("bad", {"ALBION_V5_CFG_TEXT": "4", "ALBION_V5_CFG_TAG": "3"})]
        self.assertTrue(any("改了 2 处" in p for p in VT.check_combos(bad)))

    def test_stacked_combos_are_whitelisted_not_exempt(self):
        ok = [VT.combo("text5_simple", {"ALBION_V5_CFG_TEXT": "5"},
                       text="ja_tagged_simple", lines="S")]
        problems = [p for p in VT.check_combos(ok) if "组合数" not in p]
        self.assertEqual(problems, [], "叠加组合正好两处（cfg_text + 文本字段），不该被判两处")
        wrong = [VT.combo("text5_simple", {"ALBION_V5_CFG_TAG": "5"},
                          text="ja_tagged_simple", lines="S")]
        self.assertTrue(any("只许改" in p for p in VT.check_combos(wrong)),
                        "叠加组合改错的那一处要抓住")
        only_text = [VT.combo("text5_simple", {}, text="ja_tagged_simple", lines="S")]
        self.assertTrue(any("只许改" in p for p in VT.check_combos(only_text)),
                        "少改一处（缺 cfg_text 5）也要抓住")

    def test_group_labels_map_to_data(self):
        lines, _ = VT.load_lines()
        self.assertEqual({l["group"] for l in lines}, {"transition", "soft", "calm"})
        self.assertEqual(VT.GROUP_OF, {"T": "transition", "S": "soft", "C": "calm"})


class PhonemeTest(unittest.TestCase):
    def test_kana_text_and_edit_distance(self):
        self.assertEqual(VT.kana_text("本当に、美味しい！"), "本当に、美味しい、")
        self.assertEqual(VT.edit_distance([], []), 0)
        self.assertEqual(VT.edit_distance(["a", "b", "c"], ["a", "c"]), 1)
        self.assertEqual(VT.edit_distance(["a", "b"], ["a", "c"]), 1)
        stub = {"本当に、美味しい、": ["h", "o"], "ほんとうに、おいしい": ["h", "o"]}
        self.assertEqual(VT.phoneme_distances([("本当に、美味しい！", "ほんとうに、おいしい")],
                                              stub), [0])
        self.assertIsNone(VT.sentence_error({"asr": {"asr": ""}}, stub, "本当に、美味しい！"))

    def test_real_g2p_ignores_orthography_and_catches_misreads(self):
        if not VT.G2P_PY.is_file():
            self.skipTest("没有 pyopenjtalk 的解释器：%s" % VT.G2P_PY)
        same, wrong = VT.phoneme_distances([("本当においしい", "ほんとうにおいしい"),
                                            ("泣かないって", "仲のいって")])
        self.assertEqual(same, 0, "同音写法（本当/ほんとう）不该算错字")
        self.assertGreaterEqual(wrong, 1, "真念错（泣かないって/仲のいって）要算错字")

    def test_phoneme_means_match_boss_recheck(self):
        """主脑复算的数：轻声组 B0 2.00、dur11 1.22、text5 1.28、lora300 1.17、S_simple 1.17、
        style_ja 1.61、text4 1.67、nolora 1.72；平静组全 0。旧口径下 B0 是 2.50（写法差异）。"""
        if not VT.G2P_PY.is_file():
            self.skipTest("没有 pyopenjtalk 的解释器")
        means = _phoneme_means()
        if means is None:
            self.skipTest("没有 %s 的测量数据" % OUT)
        want = {("B0", "S"): 2.00, ("dur11", "S"): 1.22, ("text5", "S"): 1.28,
                ("lora300", "S"): 1.17, ("S_simple", "S"): 1.17, ("style_ja", "S"): 1.61,
                ("text4", "S"): 1.67, ("nolora", "S"): 1.72}
        got = {k: means.get(k) for k in want}
        self.assertEqual(got, want)
        for cid in ("B0", "text4", "text5", "tag3", "tag7", "style3", "lora300", "nolora",
                    "dur11", "style_ja"):
            self.assertEqual(means.get((cid, "C")), 0.0, "%s 平静组应为 0 音素错" % cid)


class RuleTest(unittest.TestCase):
    def test_pick_whisper_min_and_tie(self):
        st = {"B0": {"mean_error": 2.0, "pass_rate": 0.9},
              "style_ja": {"mean_error": 1.9, "pass_rate": 0.9},
              "text4": {"mean_error": 1.95, "pass_rate": 0.9},
              "text5": {"mean_error": 1.0, "pass_rate": 0.9},
              "nolora": {"mean_error": 1.5, "pass_rate": 0.5}}
        got = VT.pick_whisper(["B0", "style_ja", "text4", "text5", "nolora"], st, st["B0"])
        self.assertEqual(got["chosen"], "text5", "音素错最少且过关率不低")
        self.assertIn("nolora", got["rejected"])
        st2 = dict(st, text5=dict(st["text5"], mean_error=1.85))
        got2 = VT.pick_whisper(["B0", "style_ja", "text4", "text5"], st2, st2["B0"])
        self.assertEqual(got2["chosen"], "style_ja", "平手（<0.3）取 style_ja")

    def test_harm_and_review(self):
        stats = {("B0", "C"): {"mean_error": 1.0}, ("B0", "T"): {"mean_error": 2.0},
                 ("text5", "C"): {"mean_error": 1.4}, ("text5", "T"): {"mean_error": 2.0},
                 ("style_ja", "C"): {"mean_error": 1.0}, ("style_ja", "T"): {"mean_error": 2.0}}
        self.assertTrue(VT.harms_others("text5", stats), "平静句多 0.4 字要否掉")
        self.assertFalse(VT.harms_others("style_ja", stats))
        self.assertFalse(VT.review_decision(2.0, 1.5)["keep"], "复核变差要回到 B0")
        self.assertTrue(VT.review_decision(1.4, 1.5)["keep"])

    def test_conversion_silence_counts_against_b0(self):
        """静音改成按条数和 B0 比：B0 1/18 时 3/18 不筛、4/18 才筛；max_sil 单独一条超线不算坏。"""
        tstats = {("B0", "T"): {"mean_error": 2.0, "pass_rate": 0.9, "sil_over": 1,
                                "sil_n": 18, "max_sil": 1.28},
                  ("tag3", "T"): {"mean_error": 2.1, "pass_rate": 0.9, "sil_over": 3,
                                  "sil_n": 18, "max_sil": 1.42},
                  ("tag7", "T"): {"mean_error": 2.0, "pass_rate": 0.9, "sil_over": 4,
                                  "sil_n": 18, "max_sil": 1.38},
                  ("text5", "T"): {"mean_error": 2.0, "pass_rate": 0.8, "sil_over": 2,
                                   "sil_n": 18, "max_sil": 1.38}}
        self.assertFalse(VT.conversion_bad("tag3", tstats),
                         "多 0.1 字、超线 3/18 对 B0 1/18（多 2 条）都不该算坏")
        self.assertTrue(VT.conversion_bad("tag7", tstats), "超线 4/18 对 B0 1/18 要多 3 条")
        self.assertTrue(VT.conversion_bad("text5", tstats), "过关率变差仍要记坏")
        self.assertFalse(VT.conversion_bad("B0", tstats),
                         "旧的绝对静音线不许复活：B0 自己 max_sil=1.28 不该被筛")
        self.assertFalse(VT.conversion_bad("text5_graded", tstats),
                         "只跑复核种子、还没主种子数据的叠加组合不算坏")


class SelftestTest(unittest.TestCase):
    def test_script_selftest_passes(self):
        self.assertEqual(VT.run_selftest(SimpleNamespace()), 0)

    def test_page_selftest_passes(self):
        import v5_tune_page as VP
        self.assertEqual(VP.run_selftest(SimpleNamespace()), 0)


if __name__ == "__main__":
    unittest.main()
