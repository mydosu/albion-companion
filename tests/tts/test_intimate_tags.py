# -*- coding: utf-8 -*-
"""亲密段日语直通标签规则测试（全离线，不联网、不调模型、不用 GPU）。

锁定：
  * 五个阶段各自的句首映射（slow 额外压整句耳语音域）；
  * 句中拟声词 → 声音标签，且不误判普通词（はっきり / ふふん / ふうせん / あっという間 等）；
  * 标签插回后剥掉逐字等于原文（经 `_attach_text_tagged` 同一条校验）；
  * 开关关时直通句没有 `text_tagged`；
  * 非亲密直通句只有声音兜底标签、没有语气标签；亲密句按阶段规则出标签。
"""
import os
import pathlib
import sys
import unittest
from unittest import mock

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tts" / "irodori"))

import bridge_v2 as B  # noqa: E402
import intimate_tags as IT  # noqa: E402
import voice_tags as VT  # noqa: E402

STAGES = ("slow", "steady", "fast", "peak", "after")


class StageMappingTest(unittest.TestCase):
    def test_each_stage_has_its_onset_tone_tag(self):
        expected = {
            "slow": "[hushed, breathy]",
            "steady": "[gentle, breathy]",
            "fast": "[breathless, breathy]",
            "peak": "[panting, breathy]",
            "after": "[relaxed, breathy]",
        }
        self.assertEqual(set(IT.STAGE_TONE_TAGS), set(STAGES))
        for stage in STAGES:
            with self.subTest(stage=stage):
                tags = IT.tags_for("静かな声で、そう言いました。", stage)
                self.assertEqual(tags[0], {"tag": expected[stage], "pos": 0, "kind": "tone"})

    def test_only_slow_stage_adds_whole_sentence_whisper_range(self):
        for stage in STAGES:
            with self.subTest(stage=stage):
                tags = IT.tags_for("静かな声で、そう言いました。", stage)
                ranges = [t for t in tags if t["kind"] == "range"]
                if stage == "slow":
                    self.assertEqual(len(ranges), 1)
                    self.assertEqual(ranges[0]["tag"], "<whisper>")
                    self.assertEqual(ranges[0]["pos"], 0)
                    self.assertEqual(ranges[0]["end"], VT.spoken_len("静かな声で、そう言いました。"))
                else:
                    self.assertEqual(ranges, [])

    def test_unknown_or_missing_stage_falls_back_to_steady(self):
        self.assertEqual(IT.normalize_stage("peak"), "peak")
        self.assertEqual(IT.normalize_stage(" PEAK "), "peak")
        for bad in (None, "", "before", "whatever"):
            self.assertEqual(IT.normalize_stage(bad), IT.DEFAULT_STAGE, repr(bad))
            tags = IT.tags_for("静かな声で、そう言いました。", bad)
            self.assertEqual(tags[0]["tag"], IT.STAGE_TONE_TAGS[IT.DEFAULT_STAGE])

    def test_punctuation_only_text_gets_no_tags(self):
        self.assertEqual(IT.tags_for("……", "peak"), [])
        self.assertEqual(IT.tags_for("", "peak"), [])


class MoanRecognitionTest(unittest.TestCase):
    def test_recognizes_moans_with_spoken_positions_and_tags(self):
        plain = "はぁ……はっ、んっ、ふぅ。"
        tags = IT.moan_tags(plain)
        self.assertEqual(
            [(t["tag"], t["pos"]) for t in tags],
            [
                ("[soft breathy exhalation]", 0),
                ("[quick breathy gasp]", 2),
                ("[soft nasal moan]", 4),
                ("[soft breathy sigh]", 6),
            ],
        )
        self.assertTrue(all(t["kind"] == "sound" for t in tags))

    def test_recognizes_other_moan_shapes(self):
        cases = {
            "あっ！": "[soft gasp]",
            "あぁ……": "[soft gasp]",
            "んんんっ……": "[soft nasal moan]",
            "はぁぁっ、もう大丈夫です。": "[soft breathy exhalation]",
            "うふふ、そうですね。": "[soft breathy giggle]",
            "くすっ。": "[soft breathy giggle]",
        }
        for plain, want in cases.items():
            with self.subTest(plain=plain):
                tags = IT.moan_tags(plain)
                self.assertEqual(tags[0]["tag"] if tags else None, want)
                self.assertEqual(tags[0]["pos"] if tags else None, 0)

    def test_does_not_misjudge_ordinary_words(self):
        false_positives = (
            "はっきり言います。",
            "ふふん、どうですか。",
            "ふうせんが飛んできました。",
            "あっという間でした。",
            "ああ、そうですね。",
            "あっさりしています。",
            "はあ？どういうことですか。",
            "ふんっ、と鼻を鳴らしました。",
            "くすっと笑いました。",
        )
        for plain in false_positives:
            with self.subTest(plain=plain):
                self.assertEqual(IT.moan_tags(plain), [])

    def test_question_mark_after_moan_is_not_tagged(self):
        self.assertEqual(IT.moan_tags("はぁ？"), [])
        self.assertEqual(IT.moan_tags("はっ？"), [])


class JoinAndStripTest(unittest.TestCase):
    def test_strip_tags_equals_original_for_every_stage(self):
        for stage in STAGES:
            with self.subTest(stage=stage):
                plain = "はぁ……んっ、静かにしていますね。"
                tags = IT.tags_for(plain, stage)
                joined = VT.join(plain, tags)
                self.assertEqual(VT.strip_tags(joined), plain)
                self.assertIn(IT.STAGE_TONE_TAGS[stage], joined)

    def test_attach_text_tagged_validates_and_keeps_plain_text(self):
        for stage in STAGES:
            plain = "はぁ……、そうですか。"
            seg = {"sub_index": 0, "text": plain}
            B._attach_text_tagged(seg, plain, IT.tags_for(plain, stage))
            self.assertIn("text_tagged", seg)
            self.assertEqual(seg["text"], plain)
            self.assertEqual(VT.strip_tags(seg["text_tagged"]), plain)

    def test_cap_comes_from_voice_tags_not_a_hardcoded_limit(self):
        # 不写死上限：生成的标签交给 voice_tags.cap_tags 裁，裁多少由那边定
        plain = "はぁ、はっ、んっ、ふぅ、あっ。"
        tags = IT.tags_for(plain, "peak")
        self.assertGreaterEqual(len(tags), 3)
        capped = VT.cap_tags(tags)
        self.assertLessEqual(len(capped), len(tags))
        joined = VT.join(plain, tags)
        self.assertEqual(VT.strip_tags(joined), plain)
        # 语气标签优先保留（cap_tags 的既有口径）
        if capped:
            self.assertIn("tone", {t["kind"] for t in capped})


class BridgePassthroughHookTest(unittest.TestCase):
    def setUp(self):
        B._last_intimate_at = None

    def tearDown(self):
        B._last_intimate_at = None

    def _ready(self, lines, raw_text, speech_text, translated=False, env=None,
               context_before="", source_prefix=""):
        base = {"ALBION_VOICE_CAPTION": "0", "ALBION_VOICE_EMOJI": "0"}
        base.update(env or {})
        with mock.patch.dict(os.environ, base):
            svc = B.PrepareService(None)
            req = B.PrepareRequest("s", 1, "u1", "albion", (0, len(speech_text)),
                                   speech_text, context_before=context_before,
                                   raw_text=raw_text, source_prefix=source_prefix)
            return [dict(s) for s in svc._ready(req, lines, 0.0, translated, None).ja_segments]

    def test_switch_off_passthrough_has_no_text_tagged(self):
        raw = '<|ACT:{"emotion":"happy","intimate":"peak"}|>はぁ、はっ。'
        for translated in (False, True):
            with self.subTest(translated=translated):
                segs = self._ready(["はぁ、はっ。"], raw, "はぁ、はっ。",
                                   translated=translated, env={"ALBION_VOICE_TAGS": "0"})
                for seg in segs:
                    self.assertNotIn("text_tagged", seg)

    def test_non_intimate_passthrough_only_gets_sound_fallback(self):
        plain = "ふふ、そうですね。"
        segs = self._ready([plain], plain, plain,
                           translated=False, env={"ALBION_VOICE_TAGS": "1"})
        seg = segs[0]
        self.assertEqual(seg["text"], plain)
        self.assertIn("text_tagged", seg)
        self.assertEqual(VT.strip_tags(seg["text_tagged"]), plain)
        expected = VT.join(plain, VT.apply_sound_fallback(plain, []))
        self.assertEqual(seg["text_tagged"], expected)
        _, tags = VT.split(seg["text_tagged"])
        self.assertTrue(tags)
        self.assertTrue(all(t["kind"] == "sound" for t in tags),
                        "非亲密直通句不加语气标签")

    def test_non_intimate_passthrough_without_moans_has_no_tags(self):
        plain = "今日はいい天気ですね。"
        segs = self._ready([plain], plain, plain,
                           translated=False, env={"ALBION_VOICE_TAGS": "1"})
        self.assertNotIn("text_tagged", segs[0])

    def test_intimate_passthrough_via_act_stage_gets_stage_tag(self):
        plain = "そう、なの。"
        raw = '<|ACT:{"emotion":"happy","intimate":"peak"}|>' + plain
        for translated in (False, True):   # True 时 same_text 仍判直通
            with self.subTest(translated=translated):
                seg = self._ready([plain], raw, plain, translated=translated,
                                  env={"ALBION_VOICE_TAGS": "1"})[0]
                self.assertIn("text_tagged", seg)
                self.assertTrue(seg["text_tagged"].startswith(IT.STAGE_TONE_TAGS["peak"]))
                self.assertEqual(VT.strip_tags(seg["text_tagged"]), plain)

    def test_intimate_passthrough_slow_stage_gets_slow_tone(self):
        plain = "静かに、そう言いました。"
        raw = '<|ACT:{"intimate":"slow"}|>' + plain
        seg = self._ready([plain], raw, plain, translated=False,
                          env={"ALBION_VOICE_TAGS": "1"})[0]
        self.assertTrue(seg["text_tagged"].startswith(IT.STAGE_TONE_TAGS["slow"]))
        self.assertEqual(VT.strip_tags(seg["text_tagged"]), plain)

    def test_intimate_passthrough_via_anchor_only_uses_default_stage(self):
        plain = "はぁ……。"
        seg = self._ready([plain], "哈啊……。", "哈啊……。", translated=False,
                          context_before="恥ずかしいです……",
                          env={"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "1"})[0]
        self.assertTrue(seg.get("intimate"), "本句应走亲密锚")
        self.assertIn("text_tagged", seg)
        self.assertTrue(seg["text_tagged"].startswith(
            IT.STAGE_TONE_TAGS[IT.DEFAULT_STAGE]))
        self.assertIn("[soft breathy exhalation]", seg["text_tagged"])
        self.assertEqual(VT.strip_tags(seg["text_tagged"]), plain)


if __name__ == "__main__":
    unittest.main(verbosity=2)
