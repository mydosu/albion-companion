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

    def test_short_interjection_and_strong_anchor_use_breathier_tags(self):
        # 纯短拟声无阶段：前置声音标签 + [breathy, trembling]，不用偏柔的 [gentle, breathy]
        for plain, want_sound in (("はぁ……", "[soft breathy exhalation]"),
                                  ("あっ……", "[soft gasp]")):
            with self.subTest(plain=plain):
                tags = IT.tags_for(plain, None, anchor_tier="strong")
                self.assertEqual(tags[0]["kind"], "sound")
                self.assertEqual(tags[0]["tag"], want_sound)
                self.assertEqual(tags[1]["kind"], "tone")
                self.assertEqual(tags[1]["tag"], IT.INTERJECTION_TONE_TAG)
                joined = VT.join(plain, tags)
                self.assertTrue(joined.startswith(want_sound + IT.INTERJECTION_TONE_TAG), joined)
                self.assertEqual(VT.strip_tags(joined), plain)

        # 带正文但无 ACT 阶段、走强亲密锚：用 [breathless, breathy] 而非 steady [gentle, breathy]
        line = "んっ……そんなに見つめられたら、困ります……"
        strong_tags = IT.tags_for(line, None, anchor_tier="strong")
        self.assertEqual(strong_tags[0], {"tag": IT.STRONG_ANCHOR_TONE_TAG, "pos": 0, "kind": "tone"})
        self.assertEqual(VT.strip_tags(VT.join(line, strong_tags)), line)

        # 弱锚无阶段仍保持 steady [gentle, breathy]
        weak_tags = IT.tags_for("静かな声で、そう言いました。", None, anchor_tier="weak")
        self.assertEqual(weak_tags[0]["tag"], IT.STAGE_TONE_TAGS[IT.DEFAULT_STAGE])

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

    def test_intimate_passthrough_via_anchor_only_uses_breathier_interjection_tags(self):
        plain = "はぁ……。"
        seg = self._ready([plain], "哈啊……。", "哈啊……。", translated=False,
                          context_before="恥ずかしいです……",
                          env={"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "1"})[0]
        self.assertTrue(seg.get("intimate"), "本句应走亲密锚")
        self.assertIn("text_tagged", seg)
        self.assertTrue(seg["text_tagged"].startswith(
            "[soft breathy exhalation]" + IT.INTERJECTION_TONE_TAG), seg["text_tagged"])
        self.assertEqual(VT.strip_tags(seg["text_tagged"]), plain)

    def test_translated_intimate_segment_gets_intimate_tags_overriding_ordinary_tone(self):
        plain = "んっ……だめです、そんなに近くに来られたら……"
        emo = {"arousal": 0.7, "intensity": 0.7, "phonation": "soft",
               "voice_tags": [{"tag": "[shy, hesitant]", "pos": 0, "kind": "tone"}]}
        with mock.patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "1",
                                          "ALBION_VOICE_EMOJI": "0"}):
            svc = B.PrepareService(None)
            req = B.PrepareRequest("s_tr", 1, "u1", "albion", (0, 14), "嗯……不行，靠得这么近……",
                                   raw_text="嗯……不行，靠得这么近……")
            seg = dict(svc._ready(req, [plain], 0.0, True, [emo]).ja_segments[0])
        self.assertTrue(seg.get("intimate"))
        self.assertIn("text_tagged", seg)
        self.assertNotIn("[shy, hesitant]", seg["text_tagged"])
        self.assertIn(IT.STRONG_ANCHOR_TONE_TAG, seg["text_tagged"])
        self.assertIn("[soft nasal moan]", seg["text_tagged"])
        self.assertEqual(VT.strip_tags(seg["text_tagged"]), plain)


class SameTurnIntimateContinuationTest(unittest.TestCase):
    """同一条回复内的亲密续判 + 中文前文识别 + 日常回复隔离。"""

    def setUp(self):
        B._last_intimate_at = None

    def tearDown(self):
        B._last_intimate_at = None

    def test_ctx_family_recognizes_chinese_intimate_moans_only(self):
        self.assertEqual(B._ctx_family("哈啊……！"), B.INTIMATE_FAMILY)
        self.assertEqual(B._ctx_family("啊嗯……轻一点……"), B.INTIMATE_FAMILY)
        self.assertEqual(B._ctx_family("嗯啊……"), B.INTIMATE_FAMILY)
        # 日常中文前文（含普通「嗯，」「嗯嗯」「啊啊」「——唔」「哈哈」「呜……哭戏」「犯困哈啊」）绝不判成亲密
        for daily_ctx in (
            "嗯，我明白了。",
            "嗯嗯，指挥官说得对……",
            "啊，那太好了！",
            "啊啊，糟了！",
            "——唔，我想想。",
            "哈哈，真有意思。",
            "呜……对不起，茶杯摔碎了……",
            "已经很晚了……哈啊……对不起，突然好困……",
            "指挥官，头靠在胳膊上了呢。",
        ):
            with self.subTest(daily_ctx=daily_ctx):
                self.assertNotEqual(B._ctx_family(daily_ctx), B.INTIMATE_FAMILY)

    def test_daily_reply_starting_with_enen_does_not_enter_intimate(self):
        env = {"ALBION_TTS_ENGINE": "v5", "ALBION_VOICE_TAGS": "1",
               "ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "0"}
        with mock.patch.dict(os.environ, env):
            svc = B.PrepareService(None)
            u0_zh = "嗯嗯，指挥官说得对……"
            r0 = B.PrepareRequest("s_enen", 1, "u0", "albion", (0, len(u0_zh)), u0_zh, raw_text=u0_zh)
            seg0 = dict(svc._ready(r0, ["はい、指揮官のおっしゃる通りです……"], 0.0, True,
                                   [{"arousal": 0.3, "intensity": 0.35, "valence": 0.2,
                                     "phonation": "soft"}]).ja_segments[0])
            self.assertFalse(seg0.get("intimate"))

            u1_zh = "那我们按这个计划继续吧。"
            r1 = B.PrepareRequest("s_enen", 1, "u1", "albion", (len(u0_zh), len(u0_zh) + len(u1_zh)),
                                  u1_zh, context_before=u0_zh, raw_text=u1_zh, source_prefix=u0_zh)
            seg1 = dict(svc._ready(r1, ["では、その予定で進めましょう。"], 0.0, True,
                                   [{"arousal": 0.3, "intensity": 0.35, "valence": 0.1,
                                     "phonation": "soft"}]).ja_segments[0])
            self.assertFalse(seg1.get("intimate"), "日常「嗯嗯，指挥官说得对……」后续子段不得进亲密")
            self.assertIn("voice_caption", seg1)

    def test_four_segment_intimate_reply_stays_intimate_and_tagged_throughout(self):
        # 抽象改写的四段亲密回复（类似 I06 结构：首段短喘 + 两段无拟声台词 + 末段拟声）
        units = [
            ("哈啊……！", "はぁ……！",
             {"arousal": 0.7, "intensity": 0.7, "valence": 0.1, "phonation": "breathy",
              "voice_tags": [{"tag": "[surprised, breathy]", "pos": 0, "kind": "tone"}]}),
            ("指、指挥官……怎么又……", "し、指揮官……どうしてまた……",
             {"arousal": 0.4, "intensity": 0.4, "valence": -0.25, "phonation": "soft",
              "voice_tags": [{"tag": "[shy, hesitant]", "pos": 0, "kind": "tone"}]}),
            ("身上……一下子又热起来了……", "体の中……急にまた熱くなって……",
             {"arousal": 0.65, "intensity": 0.65, "valence": 0.1, "phonation": "soft",
              "voice_tags": [{"tag": "[flustered, hesitant]", "pos": 0, "kind": "tone"}]}),
            ("嗯……您也太折腾人了吧……", "ん……指揮官、もう加減してくださいよ……",
             {"arousal": 0.7, "intensity": 0.7, "valence": 0.1, "phonation": "breathy"}),
        ]
        env = {"ALBION_TTS_ENGINE": "v5", "ALBION_VOICE_TAGS": "1",
               "ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "1"}
        with mock.patch.dict(os.environ, env):
            svc = B.PrepareService(None)
            prefix = ""
            segs = []
            for idx, (zh, ja, emo) in enumerate(units):
                req = B.PrepareRequest("s_int", 1, f"u{idx}", "albion", (0, len(zh)), zh,
                                       context_before=prefix, raw_text=zh, source_prefix=prefix)
                seg = dict(svc._ready(req, [ja], 0.0, True, [dict(emo)]).ja_segments[0])
                segs.append(seg)
                prefix += zh + "\n"

        for idx, seg in enumerate(segs):
            with self.subTest(idx=idx):
                self.assertTrue(seg.get("intimate"), f"第 {idx} 段掉出了亲密态: {seg}")
                self.assertNotIn("voice_caption", seg, "亲密段不得被日常 voice_caption 覆盖")
                self.assertIn("text_tagged", seg, "v5 中译日亲密段必须产出 text_tagged")
                self.assertEqual(VT.strip_tags(seg["text_tagged"]), seg["text"])
                self.assertEqual((seg.get("emotion") or {}).get("phonation"), "breathy")
        # 首段纯短拟声走前置声音 + [breathy, trembling]
        self.assertTrue(segs[0]["text_tagged"].startswith(
            "[soft breathy exhalation]" + IT.INTERJECTION_TONE_TAG), segs[0]["text_tagged"])

    def test_daily_reply_after_intimate_is_not_pulled_into_intimate(self):
        env = {"ALBION_TTS_ENGINE": "v5", "ALBION_VOICE_TAGS": "1",
               "ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "0"}
        with mock.patch.dict(os.environ, env):
            svc = B.PrepareService(None)
            # 先跑一条亲密回复（同会话 gen=1，同时刷新 _last_intimate_at 跨轮窗口）
            req_i = B.PrepareRequest("s_mix", 1, "i0", "albion", (0, 5), "哈啊……！", raw_text="哈啊……！")
            seg_i = dict(svc._ready(req_i, ["はぁ……！"], 0.0, True,
                                    [{"arousal": 0.7, "intensity": 0.7, "phonation": "breathy"}]).ja_segments[0])
            self.assertTrue(seg_i.get("intimate"))

            # 紧接着新一条日常回复（gen=2，无亲密前文）：soft / sad / neutral 都不得被拉进亲密
            daily_units = [
                ("指挥官，头靠在胳膊上了呢。", "指揮官、頭を腕にのせていますね。",
                 {"arousal": 0.25, "intensity": 0.3, "valence": 0.1, "phonation": "soft"}),
                ("别趴在桌上睡，肩上要着凉的。", "机に突っ伏して寝ないでくださいね、肩が冷えますよ。",
                 {"arousal": 0.3, "intensity": 0.35, "valence": 0.2, "phonation": "voiced"}),
            ]
            prefix = ""
            for idx, (zh, ja, emo) in enumerate(daily_units):
                req_d = B.PrepareRequest("s_mix", 2, f"d{idx}", "albion", (0, len(zh)), zh,
                                         context_before=prefix, raw_text=zh, source_prefix=prefix)
                seg_d = dict(svc._ready(req_d, [ja], 0.0, True, [dict(emo)]).ja_segments[0])
                self.assertFalse(seg_d.get("intimate"), f"日常回复第 {idx} 段被误拉进亲密: {seg_d}")
                self.assertIn("voice_caption", seg_d)
                prefix += zh + "\n"

    def test_same_turn_scene_switch_breaks_intimate_continuation(self):
        env = {"ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "0"}
        with mock.patch.dict(os.environ, env):
            svc = B.PrepareService(None)
            r0 = B.PrepareRequest("s_sw", 1, "u0", "albion", (0, 5), "哈啊……！", raw_text="哈啊……！")
            svc._ready(r0, ["はぁ……！"], 0.0, True,
                       [{"arousal": 0.7, "intensity": 0.7, "phonation": "breathy"}])
            # 切到明确生气（高唤醒负效价）→ 不继承亲密
            r1 = B.PrepareRequest("s_sw", 1, "u1", "albion", (0, 8), "别闹了，认真一点。",
                                  raw_text="别闹了，认真一点。", source_prefix="哈啊……！\n")
            seg1 = dict(svc._ready(r1, ["もう、真面目にしてください。"], 0.0, True,
                                   [{"arousal": 0.8, "intensity": 0.8, "valence": -0.6,
                                     "phonation": "voiced"}]).ja_segments[0])
            self.assertFalse(seg1.get("intimate"))
            self.assertIn("voice_caption", seg1)


class PreTranslateIntimateSkipTagsTest(unittest.TestCase):
    """翻译前即判出亲密单元并跳过标签提示；日常单元与换戏句保持原状。"""

    def setUp(self):
        B._last_intimate_at = None

    def tearDown(self):
        B._last_intimate_at = None

    def test_pre_translate_intimate_skips_voice_tags_while_daily_keeps(self):
        import asyncio
        seen = []

        def fake_ex(seg, context="", voice_tags=None, unit_id=""):
            seen.append({"seg": seg, "voice_tags": voice_tags, "unit_id": unit_id})
            if "哈啊" in seg or "啊嗯" in seg:
                return "はぁ……！", {"arousal": 0.7, "intensity": 0.7, "phonation": "breathy"}
            return "はい、指揮官。", {"arousal": 0.3, "intensity": 0.3, "phonation": "soft"}

        env = {"ALBION_TTS_ENGINE": "v5", "ALBION_VOICE_TAGS": "1",
               "ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "0"}
        with mock.patch.dict(os.environ, env):
            svc = B.PrepareService(None, translate_ex=fake_ex)

            # 1) ACT intimate 阶段 → 跳过标签提示
            r_act = B.PrepareRequest(
                "s1", 1, "u_act", "albion", (0, 12), "指挥官，过来点。",
                raw_text='<|ACT:{"intimate":"steady"}|>指挥官，过来点。')
            asyncio.run(svc.prepare(r_act))
            self.assertIs(seen[-1]["voice_tags"], False)
            self.assertEqual(seen[-1]["unit_id"], "u_act")

            # 2) 中文亲密拟声 + 同轮后续段（无拟声无 ACT）→ 均跳过标签提示
            r_moan = B.PrepareRequest("s2", 1, "u_moan", "albion", (0, 5), "哈啊……！", raw_text="哈啊……！")
            asyncio.run(svc.prepare(r_moan))
            self.assertIs(seen[-1]["voice_tags"], False)

            r_cont = B.PrepareRequest(
                "s2", 1, "u_cont", "albion", (5, 16), "怎么突然这样看着我……",
                context_before="哈啊……！", raw_text="怎么突然这样看着我……", source_prefix="哈啊……！")
            asyncio.run(svc.prepare(r_cont))
            self.assertIs(seen[-1]["voice_tags"], False)

            # 3) 亲密轮里显式哭戏换戏信号 → 仍保留标签提示以产出哭腔标签
            r_cry = B.PrepareRequest(
                "s2", 1, "u_cry", "albion", (16, 30), "呜……对不起……",
                context_before="怎么突然这样看着我……", raw_text="（哇地哭了出来）呜……对不起……",
                source_prefix="哈啊……！\n怎么突然这样看着我……")
            asyncio.run(svc.prepare(r_cry))
            self.assertIsNone(seen[-1]["voice_tags"])

            # 4) 日常单元（含普通嗯嗯/哼/犯困哈啊，以及紧接在亲密后的新 gen=2）→ 均不传 voice_tags=False
            daily_cases = [
                ("sd0", 1, "d0", "今天的文件已经整理好了。", "今天的文件已经整理好了。"),
                ("sd1", 1, "d1", "嗯嗯，指挥官说得对……", "嗯嗯，指挥官说得对……"),
                ("sd2", 1, "d2", "哼，明明约好一起散步的！", "哼，明明约好一起散步的！"),
                ("sd3", 1, "d3", "已经很晚了……哈啊……好困……", "已经很晚了……哈啊……好困……"),
                ("s2", 2, "d4", "早安，指挥官。", "早安，指挥官。"),
            ]
            for sid, gen, uid, sp_txt, raw_txt in daily_cases:
                with self.subTest(uid=uid):
                    req = B.PrepareRequest(sid, gen, uid, "albion", (0, len(sp_txt)), sp_txt, raw_text=raw_txt)
                    asyncio.run(svc.prepare(req))
                    self.assertIsNone(seen[-1]["voice_tags"], f"日常单元 {uid} 不得被跳过标签提示")


if __name__ == "__main__":
    unittest.main(verbosity=2)
