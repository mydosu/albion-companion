# -*- coding: utf-8 -*-
"""Irodori v5 句内语音标签测试（全离线，不联网）。"""
import contextlib
import io
import os
import pathlib
import sys
import unittest
from unittest.mock import patch

ROOT = pathlib.Path(__file__).resolve().parents[2]
sys.path.insert(0, str(ROOT / "tts" / "irodori"))

import bridge  # noqa: E402
import bridge_v2 as B  # noqa: E402
import voice_tags as VT  # noqa: E402


class SplitAndWhitelistTest(unittest.TestCase):
    def test_split_extracts_whitelist_tags_and_spoken_positions(self):
        ja = "[calm, composed]大丈夫です。[tearful, trembling]本当は、寂しかったです。"
        plain, tags = VT.split(ja)
        self.assertEqual(plain, "大丈夫です。本当は、寂しかったです。")
        self.assertEqual(
            tags,
            [
                {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
                {"tag": "[tearful, trembling]", "pos": 5, "kind": "tone"},
            ],
        )

    def test_spoken_pos_ignores_punctuation_spaces_and_emoji(self):
        ja = "……😊 あっ！ [soft sigh]本当ですか？"
        plain, tags = VT.split(ja)
        self.assertEqual(plain, "……😊 あっ！ 本当ですか？")
        # 「あっ」= 2 个念得出的字；…… 😊 空格 ！ 都不计入 pos
        self.assertEqual(tags, [{"tag": "[soft sigh]", "pos": 2, "kind": "sound"}])

    def test_drops_non_whitelist_tags_completely(self):
        ja = (
            "[angry, irritated]もう！[Calm, composed]大丈夫です。"
            "<emphasis>本当に</emphasis><forceful>ゆっくり</forceful>[soft breathy giggle]ふふっ。"
        )
        plain, tags = VT.split(ja)
        self.assertEqual(plain, "もう！大丈夫です。本当にゆっくりふふっ。")
        self.assertNotIn("[", plain)
        self.assertNotIn("<", plain)
        self.assertEqual(tags, [{"tag": "[soft breathy giggle]", "pos": 14, "kind": "sound"}])

    def test_tone_whitelist_size_and_range_tags(self):
        self.assertGreaterEqual(len(VT.TONE_TAGS), 8)
        self.assertLessEqual(len(VT.TONE_TAGS), 20)
        self.assertIn(("<whisper>", "</whisper>"), VT.RANGE_TAGS)
        self.assertIn(("<soft>", "</soft>"), VT.RANGE_TAGS)
        self.assertIn(("<slow>", "</slow>"), VT.RANGE_TAGS)

    def test_preserves_fullwidth_and_paren_asides(self):
        ja = "（小声）[calm, composed]内緒ですよ。【旁白】(note)はい。"
        plain, tags = VT.split(ja)
        self.assertEqual(plain, "（小声）内緒ですよ。【旁白】(note)はい。")
        # 「小」「声」也是念得出的字（pos=2）
        self.assertEqual(tags, [{"tag": "[calm, composed]", "pos": 2, "kind": "tone"}])

    def test_unpaired_and_empty_whisper_dropped(self):
        # 只有开标签
        p1, t1 = VT.split("あの、<whisper>内緒ですよ。")
        self.assertEqual(p1, "あの、内緒ですよ。")
        self.assertEqual(t1, [])
        # 只有闭标签
        p2, t2 = VT.split("あの、内緒ですよ。</whisper>")
        self.assertEqual(p2, "あの、内緒ですよ。")
        self.assertEqual(t2, [])
        # 多余闭标签 / 多余开标签
        p3, t3 = VT.split("<whisper>内緒</whisper></whisper>")
        self.assertEqual(p3, "内緒")
        self.assertEqual(t3, [{"tag": "<whisper>", "pos": 0, "end": 2, "kind": "range"}])
        p4, t4 = VT.split("<whisper>あ<whisper>い</whisper>")
        self.assertEqual(p4, "あい")
        self.assertEqual(t4, [{"tag": "<whisper>", "pos": 1, "end": 2, "kind": "range"}])
        # 空跨度 <whisper>。</whisper>
        p5, t5 = VT.split("<whisper>。</whisper>はい")
        self.assertEqual(p5, "。はい")
        self.assertEqual(t5, [])


class JoinAndCapTest(unittest.TestCase):
    def test_join_places_tag_after_previous_period_not_before(self):
        ja = "[calm, composed]大丈夫です。[tearful, trembling]本当は、寂しかったです。"
        plain, tags = VT.split(ja)
        rejoined = VT.join(plain, tags)
        self.assertEqual(rejoined, ja)
        self.assertNotIn("[tearful, trembling]。", rejoined)

    def test_join_handles_ellipsis_and_quote_after_period(self):
        plain = "大丈夫です。……本当は、寂しかったです。"
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "[tearful, trembling]", "pos": 5, "kind": "tone"},
        ]
        rejoined = VT.join(plain, tags)
        self.assertEqual(
            rejoined,
            "[calm, composed]大丈夫です。[tearful, trembling]……本当は、寂しかったです。",
        )
        self.assertEqual(VT.strip_tags(rejoined), plain)

        plain_q = "彼は言った。「大丈夫」"
        tags_q = [{"tag": "[cheerful, excited]", "pos": 5, "kind": "tone"}]
        self.assertEqual(VT.join(plain_q, tags_q), "彼は言った。[cheerful, excited]「大丈夫」")

    def test_join_survives_continue_tail_and_trailing_emoji(self):
        ja = "<whisper>内緒ですよ。</whisper>"
        plain, tags = VT.split(ja)
        # 模拟 continue_tail 改标点 + voice_emoji 在末尾追加 emoji
        modified = "内緒ですよ、😊"
        joined = VT.join(modified, tags)
        self.assertEqual(joined, "<whisper>内緒ですよ、</whisper>😊")
        self.assertEqual(VT.strip_tags(joined), modified)

    def test_cap_tags_max_three_tone_priority_then_earlier(self):
        tags = [
            {"tag": "[soft inhalation]", "pos": 0, "kind": "sound"},
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "<whisper>", "pos": 2, "end": 5, "kind": "range"},
            {"tag": "[tearful, trembling]", "pos": 5, "kind": "tone"},
            {"tag": "[soft sigh]", "pos": 8, "kind": "sound"},
        ]
        capped = VT.cap_tags(tags)
        self.assertEqual(len(capped), 3)
        # 两个 tone 必保；剩余 1 个名额给最靠前的 [soft inhalation]
        self.assertEqual(
            [t["tag"] for t in capped],
            ["[soft inhalation]", "[calm, composed]", "[tearful, trembling]"],
        )

    def test_cap_tags_whisper_pair_counts_as_one(self):
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "<whisper>", "pos": 1, "end": 4, "kind": "range"},
            {"tag": "[cheerful, excited]", "pos": 5, "kind": "tone"},
            {"tag": "[soft sigh]", "pos": 8, "kind": "sound"},
        ]
        capped = VT.cap_tags(tags)
        self.assertEqual(len(capped), 3)
        self.assertEqual([t["tag"] for t in capped], ["[calm, composed]", "<whisper>", "[cheerful, excited]"])
        # 20 字 ≈ 5.58s（5-10s 档，上限 3），确保 <whisper> 对不会被裁掉
        text_20 = "あいうえおかきくけこさしすせそたちつてと"
        joined = VT.join(text_20, capped)
        self.assertIn("<whisper>", joined)
        self.assertIn("</whisper>", joined)
        self.assertEqual(VT.strip_tags(joined), text_20)

    def test_duration_cap_tiers_and_boundaries(self):
        # 实测语速 3.585 字/秒：
        # <5s: <=17 字 → 2；5-10s: 18..35 字 → 3；10-15s: 36..53 字 → 4；>15s: >=54 字 → 5
        self.assertEqual(VT.tag_limit_for_text("あ" * 17), 2)
        self.assertEqual(VT.tag_limit_for_text("あ" * 18), 3)
        self.assertEqual(VT.tag_limit_for_text("あ" * 35), 3)
        self.assertEqual(VT.tag_limit_for_text("あ" * 36), 4)
        self.assertEqual(VT.tag_limit_for_text("あ" * 53), 4)
        self.assertEqual(VT.tag_limit_for_text("あ" * 54), 5)

        five_tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "[shaky inhale]", "pos": 4, "kind": "sound"},
            {"tag": "[strained, hesitant]", "pos": 4, "kind": "tone"},
            {"tag": "[sniffle]", "pos": 10, "kind": "sound"},
            {"tag": "[tearful, trembling]", "pos": 10, "kind": "tone"},
            {"tag": "[soft sigh]", "pos": 15, "kind": "sound"},
        ]
        for n_chars, expected_cap in ((17, 2), (18, 3), (35, 3), (36, 4), (53, 4), (54, 5)):
            text = "あ" * n_chars + "……！？"  # 标点不计入朗读字数
            self.assertEqual(len(VT.cap_tags(five_tags, text=text)), expected_cap)
            joined = VT.join(text, five_tags)
            plain, split_back = VT.split(joined)
            self.assertEqual(plain, text)
            self.assertEqual(len(split_back), expected_cap)
            with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
                out = B._split_ja_segments([{"sub_index": 0, "text": text, "emotion": {"voice_tags": five_tags}}])
            self.assertEqual(len(out), 1)
            _, seg_tags = VT.split(out[0]["text_tagged"])
            self.assertEqual(len(seg_tags), expected_cap)

    def test_graded_transition_split_rejoin_and_strip_equals_plain(self):
        samples = [
            # >15s（61 字）：3 步语气 + 2 处转折声音 = 5 个标签全保留
            (
                "[calm, composed]指揮官、出張の着替えと手帳は鞄に入れました。"
                "[shaky inhale][strained, hesitant]数日だけですし、私ひとりでも平気です……"
                "[sniffle][tearful, trembling]すみません、明日会えないと思ったら、涙が止まらなくて……。"
            ),
            # >15s（57 字）：非哭腔 3 步渐变 + 2 处转折声音 = 5 个标签全保留
            (
                "[cheerful, excited]今日の焼き菓子、本当に自信作なんですよ！早く食べてくださいね。"
                "[quick gasp][flustered, hesitant]えっ、そんなにじっと見られたら……"
                "[soft breathy exhale][shy, hesitant]なんだか、急に恥ずかしくなってきました。"
            ),
            # 10-15s（40 字）：<soft> + tone + sound + <slow> = 4 个标签全保留且嵌套闭合正确
            (
                "<soft>[sleepy, breathy]もうこんなに遅い時間ですね、指揮官……"
                "[soft inhalation]<slow>無理をなさらず、そろそろ目を閉じましょうか。</slow></soft>"
            ),
        ]
        for ja in samples:
            plain, tags = VT.split(ja)
            rejoined = VT.join(plain, tags)
            self.assertEqual(rejoined, ja)
            self.assertEqual(VT.strip_tags(rejoined), plain)
            with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
                out = B._split_ja_segments(
                    [{"sub_index": 0, "text": plain, "emotion": {"voice_tags": tags}}],
                    limit=B.JA_SEG_MAX_V5,
                )
            self.assertEqual(len(out), 1)
            self.assertEqual(out[0]["text_tagged"], ja)
            self.assertEqual(VT.strip_tags(out[0]["text_tagged"]), out[0]["text"])

    def test_graded_transition_carries_latest_tone_across_long_split(self):
        p1 = "あ" * 35 + "。"
        p2 = "い" * 35 + "。"
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "[shaky inhale]", "pos": 15, "kind": "sound"},
            {"tag": "[strained, hesitant]", "pos": 15, "kind": "tone"},
            {"tag": "[sniffle]", "pos": 50, "kind": "sound"},
            {"tag": "[tearful, trembling]", "pos": 50, "kind": "tone"},
        ]
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            out = B._split_ja_segments([{"sub_index": 0, "text": p1 + p2, "emotion": {"voice_tags": tags}}], limit=40)
        self.assertEqual(len(out), 2)
        self.assertEqual(
            out[0]["text_tagged"],
            "[calm, composed]" + "あ" * 15 + "[shaky inhale][strained, hesitant]" + "あ" * 20 + "。",
        )
        self.assertEqual(
            out[1]["text_tagged"],
            "[strained, hesitant]" + "い" * 15 + "[sniffle][tearful, trembling]" + "い" * 20 + "。",
        )
        for seg in out:
            self.assertEqual(VT.strip_tags(seg["text_tagged"]), seg["text"])


class SegmentSplitTagsTest(unittest.TestCase):
    def test_split_ja_segments_carries_tone_and_splits_whisper(self):
        p1 = "あ" * 35 + "。"
        p2 = "い" * 35 + "。"
        full = p1 + p2
        # tone 在 0；whisper 从 30 跨到 45（跨过 35 的切点）
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "<whisper>", "pos": 30, "end": 45, "kind": "range"},
        ]
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            out = B._split_ja_segments([{"sub_index": 0, "text": full, "emotion": {"voice_tags": tags}}], limit=60)
        self.assertEqual(len(out), 2)
        self.assertEqual(out[0]["text"], p1)
        self.assertEqual(out[1]["text"], p2)
        self.assertEqual(out[0]["text_tagged"], "[calm, composed]" + "あ" * 30 + "<whisper>" + "あ" * 5 + "。</whisper>")
        self.assertEqual(out[1]["text_tagged"], "[calm, composed]<whisper>" + "い" * 10 + "</whisper>" + "い" * 25 + "。")
        for seg in out:
            self.assertEqual(VT.strip_tags(seg["text_tagged"]), seg["text"])

    def test_split_ja_segments_does_not_prepend_old_tone_when_piece_starts_with_new_tone(self):
        p1 = "あ" * 35 + "。"
        p2 = "い" * 35 + "。"
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "[cheerful, excited]", "pos": 35, "kind": "tone"},
        ]
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            out = B._split_ja_segments([{"sub_index": 0, "text": p1 + p2, "emotion": {"voice_tags": tags}}], limit=60)
        self.assertEqual(out[0]["text_tagged"], "[calm, composed]" + p1)
        self.assertEqual(out[1]["text_tagged"], "[cheerful, excited]" + p2)

    def test_split_ja_segments_sound_tag_does_not_carry_over(self):
        p1 = "あ" * 35 + "。"
        p2 = "い" * 35 + "。"
        tags = [{"tag": "[soft sigh]", "pos": 5, "kind": "sound"}]
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            out = B._split_ja_segments([{"sub_index": 0, "text": p1 + p2, "emotion": {"voice_tags": tags}}], limit=60)
        self.assertIn("text_tagged", out[0])
        self.assertNotIn("text_tagged", out[1])

    def test_split_ja_segments_caps_each_subsegment_to_three(self):
        p1 = "あ" * 35 + "。"
        p2 = "い" * 35 + "。"
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "[soft inhalation]", "pos": 36, "kind": "sound"},
            {"tag": "<whisper>", "pos": 40, "end": 50, "kind": "range"},
            {"tag": "[tearful, trembling]", "pos": 55, "kind": "tone"},
        ]
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            out = B._split_ja_segments([{"sub_index": 0, "text": p1 + p2, "emotion": {"voice_tags": tags}}], limit=60)
        # p2 原本有 carried [calm, composed] + [soft inhalation] + <whisper> + [tearful, trembling] = 4 个
        # 上限 3：两个 tone 优先保留，剩下 1 个给更靠前的 [soft inhalation]
        _, p2_tags = VT.split(out[1]["text_tagged"])
        self.assertEqual(len(p2_tags), 3)
        self.assertEqual([t["tag"] for t in p2_tags], ["[calm, composed]", "[soft inhalation]", "[tearful, trembling]"])


class PromptAndSwitchOffTest(unittest.TestCase):
    def test_prompt_addon_contains_all_whitelist_tags(self):
        self.assertIn("[choked sob]", VT.SOUND_TAGS)
        addon = VT.prompt_addon()
        for t in VT.TONE_TAGS + VT.SOUND_TAGS:
            self.assertIn(t, addon)
        for op, cl in VT.RANGE_TAGS:
            self.assertIn(op, addon)
            self.assertIn(cl, addon)
        self.assertIn("强忍眼泪", addon)
        self.assertIn("不必等嚎哭", addon)

    def test_prompt_addon_all_tags_in_whitelist_even_when_any_tone_removed(self):
        import re

        def check_subset(tones):
            allowed = set(tones) | set(VT.SOUND_TAGS)
            for op, cl in VT.RANGE_TAGS:
                allowed.add(op)
                allowed.add(cl)
            addon = VT.prompt_addon()
            found = re.findall(r"\[[^\[\]\n]+\]|<[^<>\n]+>", addon)
            self.assertTrue(found)
            for tok in found:
                self.assertIn(tok, allowed)
            return addon

        check_subset(VT.TONE_TAGS)
        for removed in VT.TONE_TAGS:
            reduced = tuple(t for t in VT.TONE_TAGS if t != removed)
            with patch.object(VT, "TONE_TAGS", reduced):
                addon = check_subset(reduced)
                self.assertNotIn(removed, addon)

    def test_default_switch_off_is_byte_identical(self):
        seen_prompts = []

        def fake_ask(key, text, model, endpoint=None, prompt=None):
            seen_prompts.append(prompt)
            return '{"ja":"[calm, composed]はい、指揮官。","arousal":0.3}'

        env_off = {"TTS_BRAIN_ROUTE": "0", "ALBION_VOICE_TAGS": "0"}
        with patch.dict(os.environ, env_off):
            bridge.reset_brain_route()
            with patch.object(bridge, "TRANSLATE_BACKEND", "codex"), \
                    patch.object(bridge, "EMOTION_HINT", True), \
                    patch.object(bridge, "_cc_keys", return_value=["k"]), \
                    patch.object(bridge, "ask_brain", return_value=""), \
                    patch.object(bridge, "_ask", side_effect=fake_ask):
                ja, emo = bridge.to_japanese_ex("好的，指挥官。")

        self.assertEqual(seen_prompts[0], bridge.TRANSLATE_PROMPT + bridge.EMOTION_PROMPT)
        # 关着时原样不动，不拆也不改
        self.assertEqual(ja, "[calm, composed]はい、指揮官。")
        self.assertEqual(emo, {"arousal": 0.3})

        # prepare 输出逐字段不变（无 text_tagged）
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "0", "ALBION_VOICE_CAPTION": "0", "ALBION_VOICE_EMOJI": "0"}):
            svc = B.PrepareService(None, translate_ex=lambda s: ("はい、指揮官。", {"arousal": 0.3}))
            req = B.PrepareRequest("s1", 1, "u1", "albion", (0, 6), "好的，指挥官。")
            import asyncio
            res = asyncio.run(svc.prepare(req)).as_dict()
        self.assertEqual(res["ja_segments"], [{"sub_index": 0, "text": "はい、指揮官。", "emotion": {"arousal": 0.3}}])


class BridgeEndToEndAndExclusionsTest(unittest.TestCase):
    def test_to_japanese_ex_splits_before_complete_and_carries_tags(self):
        # 译文只包含标签和短句：_complete 和日志拿到的是 plain，不包含标签
        def fake_ask(key, text, model, endpoint=None, prompt=None):
            self.assertIn("[calm, composed]", prompt)
            return '{"ja":"[calm, composed]はい、指揮官。","arousal":0.3,"phonation":"voiced"}'

        with patch.dict(os.environ, {"TTS_BRAIN_ROUTE": "0", "ALBION_VOICE_TAGS": "1"}):
            bridge.reset_brain_route()
            with patch.object(bridge, "TRANSLATE_BACKEND", "codex"), \
                    patch.object(bridge, "EMOTION_HINT", True), \
                    patch.object(bridge, "_cc_keys", return_value=["k"]), \
                    patch.object(bridge, "ask_brain", return_value=""), \
                    patch.object(bridge, "_ask", side_effect=fake_ask):
                ja, emo = bridge.to_japanese_ex("好的，指挥官。")
        self.assertEqual(ja, "はい、指揮官。")
        self.assertEqual(emo["voice_tags"], [{"tag": "[calm, composed]", "pos": 0, "kind": "tone"}])

        import asyncio
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "0", "ALBION_VOICE_EMOJI": "0"}):
            svc = B.PrepareService(None, translate_ex=lambda s: (ja, dict(emo)))
            req = B.PrepareRequest("s1", 1, "u1", "albion", (0, 6), "好的，指挥官。")
            res = asyncio.run(svc.prepare(req)).as_dict()
        seg = res["ja_segments"][0]
        self.assertEqual(seg["text"], "はい、指揮官。")
        self.assertEqual(seg["text_tagged"], "[calm, composed]はい、指揮官。")
        self.assertEqual(VT.strip_tags(seg["text_tagged"]), seg["text"])
        self.assertNotIn("voice_tags", seg.get("emotion") or {})

    def test_split_ja_segments_strips_voice_tags_from_emotion_and_drops_empty_emotion(self):
        # 共享引用：不能原地改坏源 dict 或兄弟子段
        shared_emo = {"voice_tags": [{"tag": "[calm, composed]", "pos": 0, "kind": "tone"}]}
        p1 = "あ" * 35 + "。"
        p2 = "い" * 35 + "。"
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            out = B._split_ja_segments([{"sub_index": 0, "text": p1 + p2, "emotion": shared_emo}])
        self.assertIn("voice_tags", shared_emo)  # 原 dict 未被原地修改
        for seg in out:
            self.assertIn("text_tagged", seg)
            self.assertNotIn("emotion", seg)     # 去掉 voice_tags 后为空 dict ⇒ 不挂 emotion

    def test_to_japanese_ex_applies_sound_fallback(self):
        def fake_ask(key, text, model, endpoint=None, prompt=None):
            return '{"ja":"ふふ、そうですね、指揮官。","arousal":0.3,"phonation":"voiced"}'

        with patch.dict(os.environ, {"TTS_BRAIN_ROUTE": "0", "ALBION_VOICE_TAGS": "1"}):
            bridge.reset_brain_route()
            with patch.object(bridge, "TRANSLATE_BACKEND", "codex"), \
                    patch.object(bridge, "EMOTION_HINT", True), \
                    patch.object(bridge, "_cc_keys", return_value=["k"]), \
                    patch.object(bridge, "ask_brain", return_value=""), \
                    patch.object(bridge, "_ask", side_effect=fake_ask):
                ja, emo = bridge.to_japanese_ex("呵呵，是呢，指挥官。")
        self.assertEqual(ja, "ふふ、そうですね、指揮官。")
        self.assertEqual(emo["voice_tags"], [{"tag": "[soft breathy giggle]", "pos": 0, "kind": "sound"}])

    def test_strip_mismatch_drops_text_tagged_and_logs(self):
        buf = io.StringIO()
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            with patch.object(VT, "join", return_value="[calm, composed]改写过的文本。"):
                with contextlib.redirect_stdout(buf):
                    out = B._split_ja_segments([{
                        "sub_index": 0,
                        "text": "元のテキスト。",
                        "emotion": {"voice_tags": [{"tag": "[calm, composed]", "pos": 0, "kind": "tone"}]},
                    }])
        self.assertNotIn("text_tagged", out[0])
        self.assertIn("[voice-tags]", buf.getvalue())

    def test_japanese_passthrough_has_no_tags(self):
        import asyncio
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "0", "ALBION_VOICE_EMOJI": "0"}):
            svc = B.PrepareService(None, translate_ex=lambda s: ("should not run", {"voice_tags": []}))
            req = B.PrepareRequest("s1", 1, "u1", "albion", (0, 10), "今日はいい天気ですね。")
            res = asyncio.run(svc.prepare(req)).as_dict()
        self.assertFalse(res["translated"])
        self.assertNotIn("text_tagged", res["ja_segments"][0])

    def test_intimate_anchor_segment_uses_intimate_tags_over_translator_tags(self):
        import asyncio
        emo = {"arousal": 0.7, "intensity": 0.7, "phonation": "breathy",
               "voice_tags": [{"tag": "[soft sigh]", "pos": 0, "kind": "sound"}]}
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "0"}):
            svc = B.PrepareService(None, translate_ex=lambda s: ("はぁ……っ！", dict(emo)))
            req = B.PrepareRequest("s1", 1, "u1", "albion", (0, 5), "哈啊……！")
            res = asyncio.run(svc.prepare(req)).as_dict()
        seg = res["ja_segments"][0]
        self.assertTrue(seg.get("intimate"))
        self.assertIn("text_tagged", seg)
        # 覆盖翻译腿的普通标签，改走 intimate_tags 规则且剥标签后逐字等于 text
        self.assertNotIn("[soft sigh]", seg["text_tagged"])
        self.assertIn("[soft breathy exhalation]", seg["text_tagged"])
        self.assertIn("[breathy, trembling]", seg["text_tagged"])
        self.assertEqual(VT.strip_tags(seg["text_tagged"]), seg["text"])
        self.assertNotIn("voice_tags", seg.get("emotion") or {})

    def test_same_text_passthrough_has_no_tags(self):
        import asyncio
        emo = {"arousal": 0.4, "voice_tags": [{"tag": "[calm, composed]", "pos": 0, "kind": "tone"}]}
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "0", "ALBION_VOICE_EMOJI": "0"}):
            svc = B.PrepareService(None, translate_ex=lambda s: ("指揮官？", dict(emo)))
            req = B.PrepareRequest("s1", 1, "u1", "albion", (0, 4), "指揮官？")
            res = asyncio.run(svc.prepare(req)).as_dict()
        seg = res["ja_segments"][0]
        self.assertNotIn("text_tagged", seg)
        self.assertNotIn("emotion", seg)

    def test_fallback_to_old_to_japanese_has_no_tags(self):
        # JSON 解析失败退回 to_japanese 老路径：不带标签、emo 为 None
        def fake_ask(key, text, model, endpoint=None, prompt=None):
            if prompt and "JSON" in prompt:
                return "not-json"
            return "はい、指揮官。"

        with patch.dict(os.environ, {"TTS_BRAIN_ROUTE": "0", "ALBION_VOICE_TAGS": "1"}):
            bridge.reset_brain_route()
            with patch.object(bridge, "TRANSLATE_BACKEND", "codex"), \
                    patch.object(bridge, "EMOTION_HINT", True), \
                    patch.object(bridge, "_cc_keys", return_value=["k"]), \
                    patch.object(bridge, "ask_brain", return_value=""), \
                    patch.object(bridge, "_ask", side_effect=fake_ask):
                ja, emo = bridge.to_japanese_ex("好的，指挥官。")
        self.assertEqual(ja, "はい、指揮官。")
        self.assertIsNone(emo)

    def test_to_japanese_ex_voice_tags_param_skips_prompt_and_keeps_default(self):
        seen_prompts = []

        def fake_ask(key, text, model, endpoint=None, prompt=None):
            seen_prompts.append(prompt)
            return '{"ja":"はい、指揮官。","arousal":0.3,"phonation":"voiced"}'

        with patch.dict(os.environ, {"TTS_BRAIN_ROUTE": "0", "ALBION_VOICE_TAGS": "1"}):
            bridge.reset_brain_route()
            with patch.object(bridge, "TRANSLATE_BACKEND", "codex"), \
                    patch.object(bridge, "EMOTION_HINT", True), \
                    patch.object(bridge, "_cc_keys", return_value=["k"]), \
                    patch.object(bridge, "ask_brain", return_value=""), \
                    patch.object(bridge, "_ask", side_effect=fake_ask):
                ja_skip, emo_skip = bridge.to_japanese_ex("好的，指挥官。", voice_tags=False)
                ja_def, _ = bridge.to_japanese_ex("好的，指挥官。")

        self.assertEqual(ja_skip, "はい、指揮官。")
        self.assertEqual(ja_def, "はい、指揮官。")
        self.assertNotIn("voice_tags", emo_skip)
        self.assertNotIn("[calm, composed]", seen_prompts[0])
        self.assertIn("[calm, composed]", seen_prompts[1])

    def test_translate_call_timing_log_fields_without_raw_text(self):
        import json as _json

        zh = "测试秘密源文绝对不能落盘。"
        ja_raw = '{"ja":"これはテストの秘密訳文です。","arousal":0.3,"phonation":"voiced"}'
        calls = [("", "TimeoutError"), (ja_raw, "")]

        buf = io.StringIO()
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}), \
                patch.object(bridge, "TRANSLATE_BACKEND", "api"), \
                patch.object(bridge, "EMOTION_HINT", True), \
                patch.object(bridge, "_translate_key", return_value=""), \
                patch.object(bridge, "MAGPIE_FALLBACK_MODEL", "group/ds-fb"), \
                patch.object(bridge, "_magpie_down_until", 0.0), \
                patch.object(bridge, "_magpie_fb_down_until", 0.0), \
                patch.object(bridge, "brain_route", return_value={"provider": "magpie", "model": "test/pri"}), \
                patch.object(bridge, "_magpie_once", side_effect=calls):
            with contextlib.redirect_stdout(buf):
                ja, _ = bridge.to_japanese_ex(zh, unit_id="u42")
        self.assertEqual(ja, "これはテストの秘密訳文です。")

        log_lines = [l for l in buf.getvalue().splitlines() if "[translate-call]" in l]
        self.assertEqual(len(log_lines), 2)
        for line in log_lines:
            self.assertIn("unit=u42", line)
            self.assertIn("voice_tags=1", line)
            self.assertIn("ms=", line)
            self.assertIn("out_chars=", line)
            self.assertNotIn("秘密源文", line)
            self.assertNotIn("秘密訳文", line)
        self.assertIn("leg=magpie_primary", log_lines[0])
        self.assertIn("model=test/pri", log_lines[0])
        self.assertIn("out_chars=0", log_lines[0])
        self.assertIn("leg=magpie_fallback", log_lines[1])
        self.assertIn("model=group/ds-fb", log_lines[1])
        self.assertIn(f"out_chars={len(ja_raw)}", log_lines[1])

        # 再测 voice_tags=False 走 _ask_chat 时日志记 voice_tags=0
        chat_body = _json.dumps({"choices": [{"message": {"content": ja_raw}}]}).encode("utf-8")

        class _FakeResp:
            def __enter__(self):
                return self

            def __exit__(self, *a):
                return False

            def read(self):
                return chat_body

        buf2 = io.StringIO()
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}), \
                patch.object(bridge, "TRANSLATE_BACKEND", "api"), \
                patch.object(bridge, "TRANSLATE_API_STYLE", "chat"), \
                patch.object(bridge, "EMOTION_HINT", True), \
                patch.object(bridge, "_translate_key", return_value="k"), \
                patch.object(bridge, "ask_brain", return_value=""), \
                patch.object(bridge.urllib.request, "urlopen", return_value=_FakeResp()):
            with contextlib.redirect_stdout(buf2):
                bridge.to_japanese_ex(zh, voice_tags=False, unit_id="u99")
        chat_lines = [l for l in buf2.getvalue().splitlines() if "[translate-call]" in l]
        self.assertEqual(len(chat_lines), 1)
        self.assertIn("unit=u99", chat_lines[0])
        self.assertIn("leg=chat", chat_lines[0])
        self.assertIn("voice_tags=0", chat_lines[0])
        self.assertIn(f"out_chars={len(ja_raw)}", chat_lines[0])
        self.assertNotIn("秘密源文", chat_lines[0])
        self.assertNotIn("秘密訳文", chat_lines[0])


class SoundFallbackTest(unittest.TestCase):
    def test_adds_giggle_and_sigh_at_start_or_after_punct(self):
        self.assertEqual(
            VT.apply_sound_fallback("ふふ、そうですね。", []),
            [{"tag": "[soft breathy giggle]", "pos": 0, "kind": "sound"}],
        )
        self.assertEqual(
            VT.apply_sound_fallback("はい、うふふ、素敵です。", []),
            [{"tag": "[soft breathy giggle]", "pos": 2, "kind": "sound"}],
        )
        self.assertEqual(
            VT.apply_sound_fallback("……くすっ、可愛いですね。", []),
            [{"tag": "[soft breathy giggle]", "pos": 0, "kind": "sound"}],
        )
        self.assertEqual(
            VT.apply_sound_fallback("はぁ……疲れました。", []),
            [{"tag": "[soft sigh]", "pos": 0, "kind": "sound"}],
        )
        self.assertEqual(
            VT.apply_sound_fallback("ふぅ、やっと終わりました。", []),
            [{"tag": "[soft sigh]", "pos": 0, "kind": "sound"}],
        )
        self.assertEqual(
            VT.apply_sound_fallback("そうですか。ふう、少し休みましょう。", []),
            [{"tag": "[soft sigh]", "pos": 5, "kind": "sound"}],
        )

    def test_skips_when_already_has_sound_or_rhetorical_or_panting_or_midword(self):
        existing = [{"tag": "[soft breathy giggle]", "pos": 0, "kind": "sound"}]
        self.assertEqual(VT.apply_sound_fallback("ふふ、そうですね。", existing), existing)
        # 反问はあ？不补
        self.assertEqual(VT.apply_sound_fallback("はあ？何言ってるんですか。", []), [])
        # 连喘はぁ、はぁ不补
        self.assertEqual(VT.apply_sound_fallback("はぁ、はぁ……大丈夫です。", []), [])
        self.assertEqual(VT.apply_sound_fallback("はあ、はあ、苦しい。", []), [])
        # 词中不补
        self.assertEqual(VT.apply_sound_fallback("ふうせんが飛んでいます。", []), [])
        # 耳语不做兜底
        self.assertEqual(VT.apply_sound_fallback("こっそり話しましょう。", []), [])

    def test_respects_duration_cap_with_tone_priority(self):
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "[wistful, breathy]", "pos": 2, "kind": "tone"},
            {"tag": "[cheerful, excited]", "pos": 4, "kind": "tone"},
        ]
        # 18 字 ≈ 5.02s（5-10s 档，上限 3）：3 个 tone 保留，兜底的 sound 被裁掉
        text_18 = "はぁ、今日は本当に大変なお仕事でしたね。"
        fallback_tags = VT.apply_sound_fallback(text_18, tags)
        self.assertEqual(len(fallback_tags), 4)
        joined = VT.join(text_18, fallback_tags)
        _, final_tags = VT.split(joined)
        self.assertEqual(len(final_tags), 3)
        self.assertTrue(all(t["kind"] == "tone" for t in final_tags))

    def test_long_sentence_fallback_survives_before_split_and_caps_per_segment(self):
        p1 = "あ" * 35 + "。"
        p2 = "ふふ、" + "い" * 35 + "。"
        full = p1 + p2
        tags = [
            {"tag": "[calm, composed]", "pos": 0, "kind": "tone"},
            {"tag": "[soft inhalation]", "pos": 10, "kind": "sound"},
            {"tag": "<whisper>", "pos": 20, "end": 30, "kind": "range"},
        ]
        all_tags = VT.apply_sound_fallback(full, tags)
        with patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            out = B._split_ja_segments([{"sub_index": 0, "text": full, "emotion": {"voice_tags": all_tags}}], limit=60)
        self.assertEqual(len(out), 2)
        self.assertIn("[soft breathy giggle]", out[1]["text_tagged"])
        for seg in out:
            _, seg_tags = VT.split(seg["text_tagged"])
            self.assertLessEqual(len(seg_tags), 3)


if __name__ == "__main__":
    unittest.main(verbosity=2)
