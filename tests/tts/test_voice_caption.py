# -*- coding: utf-8 -*-
"""受控声音描述 + 句末非语言 emoji（阶段 3d，2026-10-26）。

锁四件事（对应任务 A/B/C）：
  * **词表校验**：只有「声音动作词 + 少し/とても + 句末动词」拼出来的 10–40 字描述能用；
    抽象情绪词、超长、空、结构不对一律判废（`voice_caption.validate_caption`）；
  * **回退路径**：描述判废时桥不产字段、规划器不认字段 —— 这句仍走原来的码本锚；
  * **开关关闭时输出不变**：`ALBION_VOICE_CAPTION` / `ALBION_VOICE_EMOJI` 都没开时，
    桥的准备结果逐字段与以前相同（含模型自己写的 emoji 原样保留）；
  * **emoji 限额与剥离**：每条回复最多 1 个、白名单外的全剥掉、句末才加。

另加两条接线检查：规划器把描述当 `caption_mode="free"` 发出去后，渲染队列的白名单校验
认得它（`render_queue._check_unit` 返回 None）；网关 `/v2/plan` 请求体只在 v3 且桥真的写了
描述时才带 `voice_caption` 字段。

快哭 / 真哭（2026-10-26 用户口径）：`cry` 是快哭/委屈（描述不变，中文 委屈/想哭/快哭/哽咽/
眼眶红 也算）；`sob` 只认明示线索（中文括号动作、拟声 呜哇/哇——、日语 しくしく/うわーん/
えーん/泣きじゃくり/嗚咽），否定排除，标量永不产出 sob；😭 只跟真哭走。两者都优先于
`phonation`（生产实测「呜呜…要哭了」被标 breathy 时曾拿到 coq 描述）。

不联网、不用 GPU：翻译腿是替身，`/v2/plan` 用 httpx.MockTransport。
"""
import asyncio
import contextlib
import io
import json
import os
import sys
import time
import types
import unittest
from unittest import mock

HERE = os.path.dirname(os.path.abspath(__file__))
ROOT = os.path.abspath(os.path.join(HERE, "..", ".."))
sys.path.insert(0, os.path.join(ROOT, "tts", "irodori"))
sys.path.insert(0, os.path.join(ROOT, "tts", "stream"))

import bridge_v2 as B2        # noqa: E402
import cue_scope as CS       # noqa: E402
import emotion_codebook as CB  # noqa: E402
import render_queue as RQ     # noqa: E402
import scene_plan as SP       # noqa: E402
import session_text as ST     # noqa: E402
import stream_server as SS    # noqa: E402
import voice_caption as VC   # noqa: E402

ON = {"ALBION_TTS_ENGINE": "v4", VC.VOICE_CAPTION_ENV: "1", VC.VOICE_EMOJI_ENV: "1"}
OFF = {"ALBION_TTS_ENGINE": "v4", VC.VOICE_CAPTION_ENV: "0", VC.VOICE_EMOJI_ENV: "0"}


def req(unit_id="u0", speech="今天有点累了", raw=None, session="s1", gen=1, prefix=""):
    body = {
        "session_id": session, "generation": gen, "unit_id": unit_id,
        "voice": "albion", "source_range": [0, len(speech)],
        "speech_text": speech, "raw_text": raw if raw is not None else speech,
    }
    if prefix:
        body["source_prefix"] = prefix
    return B2.parse_request(body)


def svc(ja="少しだけ、休ませてください。", emo=None, cues=None):
    calls = []

    def translate_ex(text):
        calls.append(text)
        return ja, (emo if emo is not None else {"arousal": 0.45, "intensity": 0.4,
                                                 "valence": -0.4, "phonation": "voiced"})

    return B2.PrepareService(translate=translate_ex, translate_ex=translate_ex, cues=cues), calls


def prepare(service, request):
    return asyncio.run(service.prepare(request))


class TestVocab(unittest.TestCase):
    def test_every_scene_level_is_valid_and_bounded(self):
        n = 0
        for scene in VC.SCENES:
            for level in VC.LEVELS:
                cap = VC.compose_caption(scene, level)
                self.assertIsNone(VC.validate_caption(cap), cap)
                self.assertGreaterEqual(len(cap), VC.CAPTION_MIN, cap)
                self.assertLessEqual(len(cap), VC.CAPTION_MAX, cap)
                # 后端自由描述那道闸也要过（≤120 字、无控制字符）
                self.assertIsNone(RQ.free_caption_error(cap), cap)
                n += 1
        self.assertEqual(n, 30)              # 10 场景（含真哭 sob）× 3 档

    def test_no_abstract_emotion_words(self):
        """描述里不许出现抽象情绪词（评测台结论：那些模型没反应）。"""
        banned = ("恥ずかし", "甘えた", "得意げ", "悲し", "嬉し", "怒り", "不安")
        for scene in VC.SCENES:
            cap = VC.compose_caption(scene, "normal")
            for word in banned:
                self.assertNotIn(word, cap)

    def test_same_scene_same_level_is_stable(self):
        """相邻句同场景同强度 → 同一个描述（不跳）；族/强度真变了才换。"""
        self.assertEqual(VC.compose_caption("sad", "normal"), VC.compose_caption("sad", "normal"))
        self.assertNotEqual(VC.compose_caption("sad", "weak"),
                            VC.compose_caption("sad", "strong"))
        self.assertNotEqual(VC.compose_caption("sad", "normal"),
                            VC.compose_caption("exc", "normal"))

    def test_rejects_out_of_vocab(self):
        bad = [
            ("恥ずかしそうに、声を潜めて、話す。", "词表外实词"),      # 抽象情绪词
            ("落ち着いた声で、鼻歌まじりで、話す。", "词表外实词"),          # 词表外动作
            ("落ち着いた声で、語尾を下げて。", "结构不对"),                  # 只有两段
            ("落ち着いた声で、語尾を下げて、呟く。", None),                  # 正确样例（对照）
        ]
        for text, why in bad:
            err = VC.validate_caption(text)
            if why is None:
                self.assertIsNone(err, text)
            else:
                self.assertIn(why, err or "", text)

    def test_rejects_empty_long_and_control(self):
        self.assertEqual(VC.validate_caption(""), "空描述")
        self.assertEqual(VC.validate_caption("   "), "空描述")
        self.assertEqual(VC.validate_caption(None), "不是字符串")
        self.assertIn("过长", VC.validate_caption("落ち着いた声で、語尾を下げて、" + "呟く" * 20))
        self.assertIn("过短", VC.validate_caption("落ち着いた声で、"))
        self.assertIn("控制字符", VC.validate_caption("落ち着いた声で、\u200b語尾を下げて、呟く。"))


class TestSceneOf(unittest.TestCase):
    def test_cues_beat_scalars(self):
        cues = {"arousal": 0.1, "valence": 0.9, "src": [{"kind": "whisper"}]}
        self.assertEqual(VC.scene_of(cues), "whi")

    def test_negated_cue_is_ignored(self):
        cues = {"arousal": 0.5, "valence": 0.0, "src": [{"kind": "whisper", "negated": True}]}
        self.assertEqual(VC.scene_of(cues), "neutral")

    def test_phonation_then_scalars(self):
        self.assertEqual(VC.scene_of({"phonation": "breathy", "valence": 0.0}), "coq")
        self.assertEqual(VC.scene_of({"valence": -0.7, "arousal": 0.3}), "cry")
        self.assertEqual(VC.scene_of({"valence": -0.5, "arousal": 0.8}), "ang")
        self.assertEqual(VC.scene_of({"valence": 0.6, "arousal": 0.8}), "exc")
        self.assertEqual(VC.scene_of({}), "neutral")

    def test_negative_scalars_beat_weak_phonation(self):
        """12-17 D11：强负向标量压过 breathy/soft（撒娇/害羞），whispered 仍在最前。"""
        self.assertEqual(VC.scene_of({"phonation": "breathy", "valence": -0.65,
                                      "arousal": 0.4}), "cry")
        self.assertEqual(VC.scene_of({"phonation": "soft", "valence": -0.65,
                                      "arousal": 0.4}), "cry")
        self.assertEqual(VC.scene_of({"phonation": "breathy", "valence": -0.5,
                                      "arousal": 0.8}), "ang")
        self.assertEqual(VC.scene_of({"phonation": "soft", "valence": -0.4,
                                      "arousal": 0.3}), "sad")
        # 浅负向（不触发 sad）仍让 breathy/soft 落在弱发声方式上
        self.assertEqual(VC.scene_of({"phonation": "breathy", "valence": -0.2}), "coq")
        self.assertEqual(VC.scene_of({"phonation": "soft", "valence": -0.2}), "shy")
        # whispered 在负向标量之前
        self.assertEqual(VC.scene_of({"phonation": "whispered", "valence": -0.8,
                                      "arousal": 0.2}), "whi")

    def test_level_buckets(self):
        self.assertEqual(VC.level_of({"intensity": 0.1}), "weak")
        self.assertEqual(VC.level_of({"intensity": 0.5}), "normal")
        self.assertEqual(VC.level_of({"intensity": 0.9}), "strong")
        self.assertEqual(VC.level_of({}), "normal")

    def test_breath_cue_prefers_codebook(self):
        """明示「喘」线索交给码本喘息锚；hint 自述/耳语不受影响，真哭优先。"""
        self.assertTrue(VC.breath_cue_prefers_codebook({"src": [{"kind": "breath"}]}))
        self.assertFalse(VC.breath_cue_prefers_codebook({"src": [{"kind": "whisper"}]}))
        self.assertFalse(VC.breath_cue_prefers_codebook({"phonation": "breathy"}))
        self.assertFalse(VC.breath_cue_prefers_codebook(
            {"src": [{"kind": "breath"}]}, zh_text="（大哭）不要走"))
        self.assertFalse(VC.breath_cue_prefers_codebook(
            {"src": [{"kind": "breath", "negated": True}]}))


class TestSobIsRealCry(unittest.TestCase):
    """真哭（sob）只认明示线索；快哭/委屈仍走 cry（2026-10-26 用户口径）。"""

    def test_explicit_sob_cues(self):
        zh_cases = ["（哭）对不起……", "（大哭）不要走", "（哭出声）我忍不住了",
                    "（抽泣）……嗯。", "（啜泣着）没事的", "（哭着说）别丢下我",
                    "呜哇——", "呜呜哇，好难过", "哇哇大哭，停不下来"]
        for zh in zh_cases:
            self.assertTrue(VC.sob_of(zh, ""), zh)
            self.assertEqual(VC.scene_of({}, "", zh), "sob", zh)
        ja_cases = ["しくしく、ごめんなさい。", "うわーん、もう嫌。", "えーん、ひどいよ。",
                    "泣きじゃくって、息ができない。", "嗚咽が止まらない。"]
        for ja in ja_cases:
            self.assertTrue(VC.sob_of("", ja), ja)
            self.assertEqual(VC.scene_of({}, ja), "sob", ja)

    def test_negation_is_not_sob(self):
        """否定一律不算真哭（「我才没哭」「泣いてなんか、いません」最多算 cry）。"""
        self.assertFalse(VC.sob_of("我才没哭呢", ""))
        self.assertFalse(VC.sob_of("（别哭）我没事", ""))
        self.assertFalse(VC.sob_of("", "泣いてなんか、いません。"))
        self.assertFalse(VC.sob_of("", "しくしくしてないよ。"))
        self.assertNotEqual(VC.scene_of({}, "", "我才没哭呢"), "sob")
        self.assertNotEqual(VC.scene_of({}, "泣いてなんか、いません。"), "sob")

    def test_wuwu_and_about_to_cry_are_only_cry(self):
        """「呜呜」单独出现、「要哭了/快哭/想哭」→ cry，不是 sob（用户补充口径）。"""
        zh_cases = ["呜呜……", "呜呜……我、我好像要哭了。对不起，指挥官……",
                    "我快哭了", "想哭", "好委屈……", "眼眶红了"]
        for zh in zh_cases:
            self.assertFalse(VC.sob_of(zh, ""), zh)
            self.assertTrue(VC.cry_cue(zh), zh)
            self.assertEqual(VC.scene_of({}, "", zh), "cry", zh)

    def test_cry_beats_phonation(self):
        """生产实测：breathy + 强负向 valence 的那句必须落 cry，不许落 coq（12-17 D11 同）。"""
        zh = "呜呜……我、我好像要哭了。对不起，指挥官……"
        ja = "ごめんなさい……っ、わたし、もう……"
        cues = {"phonation": "breathy", "arousal": 0.3, "valence": -0.6, "intensity": 0.5}
        self.assertEqual(VC.scene_of(cues, ja, zh), "cry")
        self.assertEqual(VC.caption_for(cues, ja, zh), VC.compose_caption("cry", "normal"))
        # 真哭同样压过 breathy
        self.assertEqual(VC.scene_of(cues, "うわーん、もう。", "（大哭）"), "sob")
        # 没哭的字面 + 中性标量：breathy 依然落 coq
        neutral = {"phonation": "breathy", "arousal": 0.3, "valence": 0.0, "intensity": 0.5}
        self.assertEqual(VC.scene_of(neutral, "そうなんだ。", "这样啊。"), "coq")

    def test_scalars_never_produce_sob(self):
        for cues in ({"valence": -0.9, "arousal": 0.1}, {"valence": -0.5, "arousal": 0.9},
                     {"valence": -0.8, "arousal": 0.0, "intensity": 0.9}):
            self.assertNotEqual(VC.scene_of(cues), "sob", cues)

    def test_sob_caption_is_in_vocab_and_distinct(self):
        cap = VC.compose_caption("sob", "normal")
        self.assertIsNone(VC.validate_caption(cap))
        self.assertNotEqual(cap, VC.compose_caption("cry", "normal"))
        self.assertIn("sob", VC.SCENES)
        self.assertEqual(VC.SCENE_FAMILY["sob"], "sad")
        # 真哭措辞定死一条（实测只有这条三句 f0_std 都高过基线）：不分强度
        self.assertEqual(cap, VC.compose_caption("sob", "weak"))
        self.assertEqual(cap, VC.compose_caption("sob", "strong"))
        self.assertEqual(cap, "とても声を震わせて、しゃくり上げて、言う。")
        self.assertIn("しゃくり上げて", cap)

    def test_caption_for_takes_chinese_text(self):
        """caption_for 的新参数（中文原文）决定真哭/快哭。"""
        cues = {"phonation": "breathy", "valence": 0.0}
        self.assertEqual(VC.caption_for(cues, "そうなんだ。", "（大哭）"),
                         VC.compose_caption("sob", "normal"))
        self.assertEqual(VC.caption_for(cues, "そうなんだ。", "呜呜……"),
                         VC.compose_caption("cry", "normal"))
        self.assertEqual(VC.caption_for(cues, "そうなんだ。", ""),
                         VC.compose_caption("coq", "normal"))
        # 位置参数顺序：cues, ja_text, zh_text
        self.assertEqual(VC.caption_for(cues, "うわーん", ""),
                         VC.compose_caption("sob", "normal"))

    def test_sob_emoji_only_for_real_cry(self):
        self.assertEqual(VC.pick_emoji("（大哭）不要走", "", "ごめんなさい"), "😭")
        self.assertEqual(VC.pick_emoji("", "", "うわーん、もう嫌。"), "😭")
        self.assertEqual(VC.pick_emoji("呜呜……我好像要哭了", "", "泣きそう"), "")   # 快哭不加
        self.assertEqual(VC.pick_emoji("好委屈……", "", "つらい"), "")
        self.assertEqual(VC.pick_emoji("我才没哭", "", "泣いてない"), "")
        # 显式 sob 参数（桥里和 caption 共用同一个判定）
        self.assertEqual(VC.pick_emoji("はい。", "", "はい。", sob=True), "😭")
        self.assertEqual(VC.pick_emoji("ふふ、そうなんだ", "", "ふふ", sob=False), "🤭")
        self.assertEqual(VC.pick_emoji("ふふ", "", "ふふ", sob=True), "😭")       # 真哭压过笑
        self.assertIn("😭", VC.EMOJI_WHITELIST)


class TestCryWording(unittest.TestCase):
    """快哭 normal/strong 用旧措辞（#20 用户盲听），weak 保留现措辞。"""

    LEGACY = "今にも泣き出しそうに、声を震わせて話す。"

    def test_normal_and_strong_use_legacy(self):
        for level in ("normal", "strong"):
            cap = VC.compose_caption("cry", level)
            self.assertEqual(cap, self.LEGACY, level)
            self.assertIsNone(VC.validate_caption(cap), level)
            self.assertIsNone(RQ.free_caption_error(cap), level)   # 后端 free 模式那道闸
        self.assertEqual(VC.FIXED_CAPTIONS[("cry", "normal")], self.LEGACY)
        self.assertEqual(VC.FIXED_CAPTIONS[("cry", "strong")], self.LEGACY)

    def test_weak_unchanged(self):
        self.assertEqual(VC.compose_caption("cry", "weak"),
                         "少し声を震わせて、途切れがちに、言う。")
        self.assertIsNone(VC.validate_caption(VC.compose_caption("cry", "weak")))

    def test_other_two_part_caption_still_rejected(self):
        """只有表里那条原句被放行；随手拼的两段描述仍判废。"""
        bad = "今にも泣き出しそうに、声を潜めて話す。"
        self.assertIsNotNone(VC.validate_caption(bad))
        self.assertIn("结构不对", VC.validate_caption(bad))
        self.assertIsNotNone(VC.validate_caption(self.LEGACY + "。"))
        self.assertIsNotNone(VC.validate_caption("とても" + self.LEGACY))

    def test_caption_for_returns_legacy_for_cry_cue(self):
        cues = {"phonation": "breathy", "valence": -0.6, "arousal": 0.3, "intensity": 0.5}
        self.assertEqual(VC.caption_for(cues, "ごめんなさい。", "呜呜……"), self.LEGACY)


class TestCueBoundaries(unittest.TestCase):
    """2026-10-26 审出来的三处误判：惊叹「哇——」、括号里的「快哭」修饰、单独的「哭/眼泪/眼眶」。"""

    def test_wow_is_not_crying(self):
        """「哇——好漂亮」这类惊叹不是哭（原来只看「哇——」会判真哭、句末加 😭）。"""
        for zh in ["哇——好漂亮！", "哇~~~太棒了", "哇——！", "哇，你看那个"]:
            self.assertFalse(VC.sob_of(zh, ""), zh)
            self.assertNotEqual(VC.scene_of({}, "", zh), "sob", zh)
            self.assertEqual(VC.pick_emoji(zh, ""), "", zh)
        # 明确的哭声仍然是真哭、仍然带 😭
        for zh in ["呜哇——", "呜呜哇", "哇哇大哭，停不下来"]:
            self.assertTrue(VC.sob_of(zh, ""), zh)
            self.assertEqual(VC.scene_of({}, "", zh), "sob", zh)
            self.assertEqual(VC.pick_emoji(zh, ""), "😭", zh)

    def test_paren_soft_cry_is_cry_not_sob(self):
        """括号里带「快/要/想/差点」「强忍/忍着/忍住」→ 快哭（cry），不是真哭。"""
        soft = ["（快哭了）", "（要哭了）", "（想哭）", "（差点哭出来）",
                "（眼眶红红的，快要哭出来）", "（强忍着不哭）", "（忍着眼泪）"]
        for zh in soft:
            self.assertFalse(VC.sob_of(zh, ""), zh)
            self.assertEqual(VC.paren_cry(zh), "cry", zh)
            self.assertEqual(VC.scene_of({}, "", zh), "cry", zh)
            self.assertNotEqual(VC.pick_emoji(zh, ""), "😭", zh)
        # 无修饰的括号动作仍是真哭、也仍然带 😭（「要」离哭泣词远时不算修饰）
        hard = ["（哭）", "（大哭）", "（哭出声）", "（抽泣）", "（啜泣）", "（哭着说）",
                "（哭着说要抱抱）"]
        for zh in hard:
            self.assertTrue(VC.sob_of(zh, ""), zh)
            self.assertEqual(VC.paren_cry(zh), "sob", zh)
            self.assertEqual(VC.scene_of({}, "", zh), "sob", zh)
            self.assertEqual(VC.pick_emoji(zh, ""), "😭", zh)
        # 否定还是「没在哭」，成语也不算
        for zh in ["（别哭）我没事", "（不要哭）", "（哭笑不得）"]:
            self.assertIsNone(VC.paren_cry(zh), zh)
            self.assertFalse(VC.sob_of(zh, ""), zh)
            self.assertNotEqual(VC.scene_of({}, "", zh), "cry", zh)
            self.assertNotEqual(VC.scene_of({}, "", zh), "sob", zh)

    def test_standalone_cry_words_do_not_grab_cry(self):
        """单独的「哭 / 眼泪 / 眼眶」不再是 cry 判据（笑、看电影之类不抢 cry）。"""
        for zh in ["笑出眼泪", "哭笑不得", "你哭什么呀，笑一个", "看电影哭了", "眼眶有点干"]:
            self.assertFalse(VC.cry_cue(zh), zh)
            self.assertNotEqual(VC.scene_of({}, "", zh), "cry", zh)
            self.assertNotEqual(VC.scene_of({}, "", zh), "sob", zh)
        # 「快要哭」的说法照旧
        for zh in ["委屈", "想哭", "快哭", "要哭", "哽咽", "哭腔", "眼眶红", "眼圈红",
                   "含泪", "呜呜", "泪汪汪"]:
            self.assertTrue(VC.cry_cue(zh), zh)
            self.assertEqual(VC.scene_of({}, "", zh), "cry", zh)
        # 成语被剥掉后，句子里真的委屈仍然算 cry
        self.assertTrue(VC.cry_cue("哭笑不得，但好委屈"))

    def test_hold_back_tears_wording_is_cry_cue(self):
        """12-17 D11/D12：说好不哭 / 忍住不哭 / 不会…哭 / 单字「呜……」/ 不甘心+哭 都是快哭。"""
        for zh in ["明明说好了不哭的……对不起……", "说好不哭的", "忍住不哭",
                   "我不会因为这点小事就哭的……", "呜……对不起，指挥官……",
                   "呜……", "果然还是好不甘心……眼泪都出来了",
                   "强忍着眼泪说没事"]:
            self.assertTrue(VC.cry_cue(zh), zh)
            self.assertEqual(VC.scene_of({}, "", zh), "cry", zh)
            self.assertFalse(VC.sob_of(zh, ""), zh)          # 忍泪是快哭，不是真哭
        # 否定/成语/没有哭的不算
        for zh in ["我才没哭", "别哭", "哭笑不得", "好不甘心啊", "笑出眼泪"]:
            self.assertFalse(VC.cry_cue(zh), zh)

    def test_cry_wording_for_breathy_hold_back_tears(self):
        """12-17 D11 验收：breathy + va=-0.65 + 忍泪原文 → cry 那条描述，不是撒娇（coq）。"""
        cues = {"phonation": "breathy", "valence": -0.65, "arousal": 0.4, "intensity": 0.7}
        zh = "明明说好了不哭的……对不起……果然还是觉得好不甘心……"
        ja = "泣かないって約束したのに……ごめんなさい……やっぱりすごく悔しい……"
        cap = VC.caption_for(cues, ja, zh)
        self.assertEqual(cap, "今にも泣き出しそうに、声を震わせて話す。")
        self.assertEqual(cap, VC.compose_caption("cry", "normal"))
        self.assertNotEqual(cap, VC.compose_caption("coq", "normal"))

    def test_angry_cry_is_cry_not_sob(self):
        """「气哭」一类（气哭 / 气得想哭 / 被气哭 / 要被你气哭了）是快哭，不是真哭。"""
        for zh in ["（要被你气哭了）", "（气哭了）", "（气哭）", "（被你气哭了）",
                   "（气得想哭）", "（气到哭）"]:
            self.assertEqual(VC.paren_cry(zh), "cry", zh)
            self.assertFalse(VC.sob_of(zh, ""), zh)
            self.assertEqual(VC.scene_of({}, "", zh), "cry", zh)
            self.assertNotEqual(VC.pick_emoji(zh, ""), "😭", zh)
        # 括号外的「气哭了」也走快哭（不是 sob）
        self.assertTrue(VC.cry_cue("我气哭了"))
        self.assertEqual(VC.scene_of({}, "", "我气哭了"), "cry")
        self.assertNotEqual(VC.scene_of({}, "", "我气哭了"), "sob")
        # 否定还是不算
        for zh in ["（我才没气哭）", "（没气哭）"]:
            self.assertIsNone(VC.paren_cry(zh), zh)
        # 别的真哭判据没被放宽
        self.assertEqual(VC.paren_cry("（大哭）"), "sob")
        self.assertIsNone(VC.paren_cry("（哭笑不得）"))


def _env_without(*names):
    """复制当前环境、去掉指定变量（用来断言「默认开」）。"""
    env = dict(os.environ)
    for name in names:
        env.pop(name, None)
    return mock.patch.dict(os.environ, env, clear=True)


class TestCryCarry(unittest.TestCase):
    """任务 #18：哭腔延续到下一句（`ALBION_VOICE_CARRY`，默认开，`=0` 关）。"""

    def cap(self, prefix="", cues=None, zh="我先走了。", ja="ごめんなさい。"):
        return VC.caption_for(cues if cues is not None else {}, ja, zh, prefix=prefix)

    def test_mild_cry_carries_weak(self):
        """前一句是快哭/委屈 → 本句 cry/weak（不再突然变回 neutral）。"""
        with _env_without(VC.VOICE_CARRY_ENV):          # 默认开
            for p in ("（快哭了）我真的有点难受。", "有点委屈……", "呜呜……我好像要哭了。"):
                self.assertEqual(self.cap(prefix=p), VC.compose_caption("cry", "weak"), p)

    def test_real_cry_carries_normal_but_never_sob(self):
        """前一句是真哭 → 本句 cry/normal；延续永远不产出 sob（😭 只看本句）。"""
        with _env_without(VC.VOICE_CARRY_ENV):
            for p in ("（大哭）对不起……", "（哭）对不起。", "呜哇——好难过。"):
                cap = self.cap(prefix=p)
                self.assertEqual(cap, VC.compose_caption("cry", "normal"), p)
                self.assertNotEqual(cap, VC.compose_caption("sob", "normal"), p)
                self.assertEqual(VC.pick_emoji("我先走了。", "", "ごめんなさい。"), "", p)

    def test_blank_line_and_three_sentences_back_break(self):
        with _env_without(VC.VOICE_CARRY_ENV):
            self.assertEqual(self.cap(prefix="（大哭）对不起……\n\n换个话题。"),
                             VC.compose_caption("neutral"))
            self.assertEqual(
                self.cap(prefix="（大哭）对不起……我还好。你先坐。现在说吧。"),
                VC.compose_caption("neutral"))

    def test_changed_tone_in_next_sentence_breaks(self):
        """离当前句最近的那句（笑）/哈哈/小声/生气 → 她换语气了，不延续。"""
        with _env_without(VC.VOICE_CARRY_ENV):
            for p in ("（大哭）对不起……（笑）好啦好啦。",
                      "（大哭）对不起……哈哈，逗你的。",
                      "（大哭）对不起……你小声一点。",
                      "（大哭）对不起……我生气了。"):
                self.assertEqual(self.cap(prefix=p), VC.compose_caption("neutral"), p)
            # 否定（我没生气）和「笑不出来」不算换语气，哭腔继续
            for p in ("（大哭）对不起……我没生气。",
                      "（大哭）对不起……我笑不出来。"):
                self.assertEqual(self.cap(prefix=p), VC.compose_caption("cry", "normal"), p)

    def test_closer_sentence_decides_strength(self):
        with _env_without(VC.VOICE_CARRY_ENV):
            # 近的那句是快哭 → weak（不被更早的真哭抬成 normal）
            self.assertEqual(self.cap(prefix="（大哭）对不起……（快哭了）嗯。"),
                             VC.compose_caption("cry", "weak"))
            # 近的那句没线索，回看第二句
            self.assertEqual(self.cap(prefix="（大哭）对不起……我先走了。"),
                             VC.compose_caption("cry", "normal"))
            # 「……」也是句界，最后两句正好落在证据上
            self.assertEqual(self.cap(prefix="今天好累……（大哭）对不起……"),
                             VC.compose_caption("cry", "normal"))

    def test_current_sentence_keeps_own_cry(self):
        with _env_without(VC.VOICE_CARRY_ENV):
            # 本句自己有快哭：用自己的强度（不被前一句的真哭抬成 normal）
            self.assertEqual(self.cap(prefix="（大哭）对不起……", zh="（快哭了）我没事。",
                                      cues={"intensity": 0.1}),
                             VC.compose_caption("cry", "weak"))
            # 本句自己有真哭线索：仍是 sob
            self.assertEqual(self.cap(prefix="（快哭了）别走……", zh="（大哭）不要走。"),
                             VC.compose_caption("sob", "normal"))

    def test_current_non_cry_explicit_cue_blocks_carry(self):
        p = "（大哭）对不起……"
        self.assertIsNone(VC.carry_cry("exc", {}, p))
        self.assertIsNone(VC.carry_cry("whi", {}, p))
        self.assertIsNone(VC.carry_cry("ang", {}, p))
        for kind in ("whisper", "excite", "shy"):
            self.assertIsNone(VC.carry_cry("neutral", {"src": [{"kind": kind}]}, p), kind)
        # 否定的 shy 不算「换语气」
        self.assertEqual(VC.carry_cry("neutral", {"src": [{"kind": "shy", "negated": True}]}, p),
                         ("cry", "normal"))
        # 来自 soft / phonation / 标量的 shy、coq、sad、gen 都能被延续覆盖
        for scene, cues in (("shy", {"src": [{"kind": "soft"}]}),
                            ("coq", {"phonation": "breathy"}),
                            ("sad", {"valence": -0.3}),
                            ("gen", {"valence": 0.25})):
            self.assertEqual(VC.carry_cry(scene, cues, p), ("cry", "normal"), scene)
        # 本句自己判出 cry/sob 就不用延续
        self.assertIsNone(VC.carry_cry("cry", {}, p))
        self.assertIsNone(VC.carry_cry("sob", {}, p))
        # 没有前文 / 前文没哭 → None
        self.assertIsNone(VC.carry_cry("neutral", {}, ""))
        self.assertIsNone(VC.carry_cry("neutral", {}, "今天天气不错。"))

    def test_switch_off_is_old_behavior(self):
        """`ALBION_VOICE_CARRY=0`：与不带 prefix 时逐字节一致。"""
        p = "（大哭）对不起……"
        with mock.patch.dict(os.environ, {VC.VOICE_CARRY_ENV: "0"}, clear=False):
            self.assertEqual(self.cap(prefix=p), VC.compose_caption("neutral"))
            self.assertEqual(self.cap(prefix=p), self.cap(prefix=""))


class TestBridgeCarry(unittest.TestCase):
    def test_source_prefix_carries_cry_without_sob_emoji(self):
        env = dict(ON, **{VC.VOICE_CARRY_ENV: "1"})
        with mock.patch.dict(os.environ, env, clear=False):
            service, _ = svc(ja="ごめんなさい……",
                             emo={"arousal": 0.2, "intensity": 0.3, "valence": 0.0})
            res = prepare(service, req(speech="我先走了。", raw="我先走了。",
                                       prefix="（大哭）对不起……"))
        seg = res.ja_segments[0]
        self.assertEqual(seg["voice_caption"], VC.compose_caption("cry", "normal"))
        self.assertNotIn("😭", seg["text"])          # 延续不加 😭（本句自己没有真哭线索）

    def test_carry_off_in_bridge(self):
        env = dict(ON, **{VC.VOICE_CARRY_ENV: "0"})
        with mock.patch.dict(os.environ, env, clear=False):
            service, _ = svc(ja="ごめんなさい……",
                             emo={"arousal": 0.2, "intensity": 0.3, "valence": 0.0})
            res = prepare(service, req(speech="我先走了。", raw="我先走了。",
                                       prefix="（大哭）对不起……"))
        self.assertEqual(res.ja_segments[0]["voice_caption"],
                         VC.compose_caption("neutral", "weak"))


class TestBridgeOutput(unittest.TestCase):
    def test_switch_off_is_byte_identical(self):
        """开关关着：没有 voice_caption，emoji 原样保留（逐字符等于以前）。"""
        with mock.patch.dict(os.environ, OFF, clear=False):
            service, _ = svc(ja="ふふ、そうなんだ😊")
            res = prepare(service, req())
        seg = res.ja_segments[0]
        self.assertEqual(seg["text"], "ふふ、そうなんだ😊")     # 模型自己写的 emoji 不动
        self.assertNotIn("voice_caption", seg)

    def test_switch_on_adds_valid_caption(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(emo={"arousal": 0.2, "intensity": 0.3, "valence": -0.5})
            res = prepare(service, req())
        seg = res.ja_segments[0]
        self.assertIn("voice_caption", seg)
        self.assertIsNone(VC.validate_caption(seg["voice_caption"]))
        self.assertEqual(seg["voice_caption"], VC.caption_for(
            {"arousal": 0.2, "intensity": 0.3, "valence": -0.5}))

    def test_breath_cue_leaves_caption_to_codebook(self):
        """（喘着气）不写自由描述，规划器才有机会用训练过的喘息锚（cfg 4.5）。"""
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(emo={"phonation": "breathy", "src": [{"kind": "breath"}]})
            res = prepare(service, req(raw="（喘着气）不要了……"))
        self.assertNotIn("voice_caption", res.ja_segments[0])

    def test_whisper_cue_still_gets_caption(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(emo={"phonation": "whispered", "src": [{"kind": "whisper"}]})
            res = prepare(service, req(raw="（耳语）别出声"))
        self.assertIn("voice_caption", res.ja_segments[0])

    def test_japanese_direct_gets_no_caption(self):
        """日语直通（没走翻译腿）：不写描述、不带翻译情绪（2026-10-28 问题 1）。

        日语输入没有翻译腿的情绪标量，`caption_for` 几乎只会落到 neutral 描述 —— 写出来就是
        把规划器按日语表面线索定的族/档（码本锚 + cfg 4.0/4.5）整片盖掉。改成不写，
        规划器自然回锚路径；cue 与 emoji 不受影响。
        """
        with mock.patch.dict(os.environ, ON, clear=False):
            service, calls = svc(emo={"phonation": "soft", "arousal": 0.2})
            res = prepare(service, req(speech="今日は、少し疲れました。"))
        seg = res.ja_segments[0]
        self.assertFalse(res.translated)
        self.assertEqual(calls, [])                 # 日语根本没送翻译腿
        self.assertNotIn("voice_caption", seg)
        self.assertNotIn("emotion", seg)

    def test_same_translation_drops_caption_and_emotion(self):
        """译文 == 原文（纯汉字句被 `is_japanese` 判成中文）：按日语直通处理（2026-10-28 问题 7）。

        生产实测 `指揮官？` 连发 3 次会拿回 3 种情绪提示 → 3 种描述；这种"翻译"没有依据，
        不该进规划器。`translated` 字段仍如实报 True（翻译腿确实跑过），只挡它的产物。
        """
        with mock.patch.dict(os.environ, ON, clear=False):
            service, calls = svc(ja="指揮官？", emo={"phonation": "soft", "arousal": 0.2,
                                                     "intensity": 0.3, "valence": 0.1})
            res = prepare(service, req(speech="指揮官？"))
        seg = res.ja_segments[0]
        self.assertTrue(res.translated)
        self.assertEqual(calls, ["指揮官？"])         # 确实走过翻译腿（现状如此）
        self.assertEqual(seg["text"], "指揮官？")
        self.assertNotIn("voice_caption", seg)
        self.assertNotIn("emotion", seg)

    def test_whitespace_only_difference_still_counts_as_same(self):
        """只差空白也算"译回原样"：比较前两边都去掉所有空白（含全角空格）。"""
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(ja="指揮官 ？", emo={"phonation": "soft"})
            res = prepare(service, req(speech="指揮官？"))
        seg = res.ja_segments[0]
        self.assertNotIn("voice_caption", seg)
        self.assertNotIn("emotion", seg)

    def test_same_translation_keeps_source_cues(self):
        """只丢翻译腿的产物：原文里看得见的线索（括号指令）照旧留给规划器，与日语直通一致。"""
        cue = lambda t: ([{"kind": "soft", "negated": False}] if "小声" in t else None)  # noqa: E731
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(ja="指揮官？", emo={"phonation": "soft"}, cues=cue)
            res = prepare(service, req(speech="指揮官？", raw="（小声）指揮官？"))
        seg = res.ja_segments[0]
        self.assertNotIn("voice_caption", seg)
        self.assertEqual([c["kind"] for c in seg["emotion"]["src"]], ["soft"])
        self.assertNotIn("phonation", seg["emotion"])

    def test_real_translation_keeps_caption_and_emotion(self):
        """中文聊天（真翻译）：描述与情绪提示照旧，字段集合与加这次改动之前一致。"""
        emo = {"arousal": 0.45, "intensity": 0.4, "valence": -0.4}
        with mock.patch.dict(os.environ, ON, clear=False):
            service, calls = svc(ja="少しだけ、休ませてください。", emo=emo)
            res = prepare(service, req(speech="今天有点累了"))
        seg = res.ja_segments[0]
        self.assertTrue(res.translated)
        self.assertEqual(calls, ["今天有点累了"])
        self.assertEqual(set(seg), {"sub_index", "text", "voice_caption", "emotion"})
        self.assertEqual(seg["emotion"], emo)
        self.assertEqual(seg["voice_caption"], VC.caption_for(emo))

    def test_emoji_still_added_on_japanese_direct(self):
        """emoji 行为不变：日语直通照旧按台词加（这次只挡描述与情绪提示）。"""
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc()
            res = prepare(service, req(speech="ふふ、そうなんだ。"))
        seg = res.ja_segments[0]
        self.assertTrue(seg["text"].endswith("🤭"), seg["text"])
        self.assertNotIn("voice_caption", seg)

    def test_caption_confirmed_invalid_is_dropped(self):
        """回退路径：描述判废（这里让生成端返回空）→ 桥不加字段，规划器走锚。"""
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc()
            with mock.patch.object(VC, "caption_for", return_value=""):
                res = prepare(service, req())
        self.assertNotIn("voice_caption", res.ja_segments[0])

    def test_emoji_strip_and_single_quota(self):
        """白名单外的剥掉；同一回复只加 1 个（第二句不再加）。"""
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(ja="ふふ、そうなんだ😊", emo={"valence": 0.6, "arousal": 0.5})
            first = prepare(service, req("u0", speech="哈哈，真的吗", raw="哈哈，真的吗"))
            second = prepare(service, req("u1", speech="哈哈，又来了", raw="哈哈，又来了"))
        t0 = first.ja_segments[0]["text"]
        t1 = second.ja_segments[0]["text"]
        self.assertNotIn("😊", t0)                  # 非法/不受控的 emoji 剥掉了
        self.assertTrue(t0.endswith("🤭"), t0)      # 只在句末加一个
        self.assertEqual(t0.count("🤭"), 1)
        self.assertFalse(t1.endswith("🤭"), t1)     # 同一回复第二个单元不再加
        self.assertNotIn("😊", t1)

    def test_new_generation_resets_quota(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(ja="ふふ、そうなんだ", emo={"valence": 0.6, "arousal": 0.5})
            prepare(service, req("u0", session="s1", gen=1))
            nxt = prepare(service, req("u0", session="s1", gen=2))
        self.assertTrue(nxt.ja_segments[0]["text"].endswith("🤭"))

    def test_emoji_only_when_line_actually_laughs(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(ja="はい、わかりました。", emo={"valence": 0.0, "arousal": 0.3})
            res = prepare(service, req(speech="好的，我知道了。", raw="好的，我知道了。"))
        self.assertFalse(res.ja_segments[0]["text"].endswith(("🤭", "😮‍💨", "🥱", "😭")))  # 😭 也不在句末

    def test_real_cry_gets_sob_caption_and_emoji(self):
        """（大哭）→ 真哭：sob 描述 + 句末 😭（真哭是唯一会带 😭 的路径）。"""
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(ja="ごめんなさい……っ、わたし、もう……",
                             emo={"phonation": "breathy", "arousal": 0.3,
                                  "valence": -0.6, "intensity": 0.5})
            res = prepare(service, req(speech="（大哭）对不起，我、我已经……",
                                       raw="（大哭）对不起，我、我已经……"))
        seg = res.ja_segments[0]
        self.assertEqual(seg["voice_caption"], VC.compose_caption("sob", "normal"))
        self.assertTrue(seg["text"].endswith("😭"), seg["text"])

    def test_about_to_cry_is_cry_and_has_no_emoji(self):
        """生产实测那句：breathy + 呜呜 + 要哭 → cry 描述（不是 coq），且不加 😭。"""
        zh = "呜呜……我、我好像要哭了。对不起，指挥官……"
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc(ja="ごめんなさい……っ、わたし、もう……",
                             emo={"phonation": "breathy", "arousal": 0.3,
                                  "valence": -0.6, "intensity": 0.5})
            res = prepare(service, req(speech=zh, raw=zh))
        seg = res.ja_segments[0]
        self.assertEqual(seg["voice_caption"], VC.compose_caption("cry", "normal"))
        self.assertNotEqual(seg["voice_caption"], VC.compose_caption("coq", "normal"))
        self.assertFalse(seg["text"].endswith("😭"), seg["text"])

    def test_pick_emoji_table(self):
        self.assertEqual(VC.pick_emoji("ふふ、そうなんだ"), "🤭")
        self.assertEqual(VC.pick_emoji("はあ、疲れた"), "😮‍💨")
        self.assertEqual(VC.pick_emoji("眠い……"), "🥱")
        self.assertEqual(VC.pick_emoji("うう、泣きそう"), "")     # 😭 下线：只要快哭，不要句末抽泣
        self.assertEqual(VC.pick_emoji("はい、わかりました。"), "")

    def test_yawn_emoji_only_for_own_sleepiness(self):
        """12-17 D09 收窄：🥱 只配说话人**自己**犯困/打哈欠，劝对方别睡 / 指向对方的累不配。"""
        quiet = [
            ("别趴在桌上睡，肩上要着凉的。", "机に突っ伏して寝ないでください、肩が冷えちゃいますよ。"),
            ("您要是看累了，就歇一歇。", "見疲れたら、少し休んでください。"),
            ("是困，还是在想事？……", "眠いんですか、それとも何か考え事を？……"),
            ("别睡呀。", "寝ないでください。"),
        ]
        for zh, ja in quiet:
            self.assertEqual(VC.pick_emoji(zh, ja), "", "%s / %s" % (zh, ja))
        yawn = [("好困啊……", ""), ("哈欠……", ""), ("", "眠い……"),
                ("", "あくびが出る。"), ("", "眠くてたまらない。"), ("", "ふわぁ……")]
        for zh, ja in yawn:
            self.assertEqual(VC.pick_emoji(zh, ja), "🥱", "%s / %s" % (zh, ja))


class TestPlannerAdoption(unittest.TestCase):
    CAP = VC.compose_caption("cry", "strong")

    def unit(self, **extra):
        u = {"unit_id": "u0", "text": "泣いてなんか、いません。", "emotion": {}, **extra}
        return [u]

    def test_off_is_anchor_path(self):
        with mock.patch.dict(os.environ, OFF, clear=False):
            recs, _ = SP.plan_units_v3(self.unit(voice_caption=self.CAP), voice_caption=False)
        self.assertIn(recs[0]["caption"], (CB.A_NEUTRAL, CB.A_QUIET, CB.A_LOW, CB.A_BRIGHT,
                                           CB.A_STRONG, CB.A_BREATHY, CB.A_WHISPER))
        self.assertNotIn("caption_mode", recs[0])
        self.assertGreater(recs[0]["cfg"], 0)          # 锚路径的 cfg 是族值（sad=3.5），不动它

    def test_on_uses_free_caption_and_render_accepts_it(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            recs, _ = SP.plan_units_v3(self.unit(voice_caption=self.CAP), voice_caption=True)
        rec = recs[0]
        self.assertEqual(rec["caption"], self.CAP)
        self.assertEqual(rec["cfg"], VC.FREE_CFG)
        self.assertEqual(rec["caption_mode"], "free")
        self.assertIn("caption=voice", rec["reason"])
        # render_queue 的自由描述分支必须收得下这条计划单元（网关按 u_body 形状补 text/版本）
        body = dict(rec, text="泣いてなんか、いません。",
                    codebook_version=CB.CODEBOOK_VERSION_V2)
        self.assertIsNone(RQ._check_unit(body, 0, plan_version=4), body)

    def test_on_without_caption_still_anchor(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            recs, _ = SP.plan_units_v3(self.unit(), voice_caption=True)
        self.assertNotIn("caption_mode", recs[0])

    def test_invalid_caption_is_ignored(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            recs, _ = SP.plan_units_v3(self.unit(voice_caption="恥ずかしそうに、話す。"),
                                       voice_caption=True)
        self.assertNotIn("caption_mode", recs[0])
        self.assertNotEqual(recs[0]["caption"], "恥ずかしそうに、話す。")

    def test_fusion_path_too(self):
        with mock.patch.dict(os.environ, ON, clear=False):
            recs, _ = SP.plan_units_fusion(self.unit(voice_caption=self.CAP), voice_caption=True)
        self.assertEqual(recs[0]["caption"], self.CAP)
        self.assertEqual(recs[0]["caption_mode"], "free")


class TestGatewayForwarding(unittest.TestCase):
    """网关只做搬运：v3 且桥给了描述时，`/v2/plan` 请求体里才有 `voice_caption`。"""

    def plan_body(self, voice_caption, emotion_mode="v3"):
        seen = {}

        def handler(request):
            seen.update(json.loads(request.content.decode("utf-8")))
            return httpx.Response(200, json={"plan_version": 4, "units": [{
                "unit_id": "u0", "family": "neutral", "caption": CB.A_QUIET, "cfg": 3.0}],
                "state": {}})

        coord = SS.Coordinator(flux=None) if False else SS.Coordinator(
            cfg=SS.Config(emotion_mode=emotion_mode, plan_version=4),
            transport=httpx.MockTransport(handler))
        asyncio.run(coord.plan("はい。", "u0", voice_caption=voice_caption))
        return seen

    def test_v3_forwards_caption(self):
        body = self.plan_body(VC.compose_caption("sad", "normal"))
        self.assertEqual(body["units"][0]["voice_caption"], VC.compose_caption("sad", "normal"))

    def test_none_and_legacy_do_not_forward(self):
        self.assertNotIn("voice_caption", self.plan_body(None)["units"][0])
        self.assertNotIn("voice_caption",
                         self.plan_body(VC.compose_caption("sad"), "legacy")["units"][0])


ACT_SAD = '<|ACT:{"emotion":"sad"}|>'
ACT_HAPPY = '<|ACT:{"emotion":"happy","intensity":0.3}|>'
ACT_HAPPY_STRONG = '<|ACT:{"emotion":{"name":"happy","intensity":0.9}}|>'
ACT_ANGRY = '<|ACT:{"emotion":"angry"}|>'
ACT_BROKEN = '<|ACT:{"emotion":}|>'


class TestActPrior(unittest.TestCase):
    """任务 #23：ACT 情绪先验进 TTS（`ALBION_VOICE_ACT`，默认开，`=0` 关）。

    口径：本句自己判出的场景 > 哭腔延续 > ACT 先验 > neutral。ACT 只补位，不抢戏：
    不产出 sob/cry、不加 emoji，强度仍由 `level_of(cues)` 决定。
    """

    def cap(self, prefix="", zh="我先走了。", ja="ごめんなさい。", cues=None):
        return VC.caption_for(cues if cues is not None else {}, ja, zh, prefix=prefix)

    def test_mapping_table(self):
        """happy→gen（强→exc）、surprised→exc、sad→sad、angry→ang、awkward/shy→shy。"""
        cases = {
            ACT_SAD: "sad",
            ACT_HAPPY: "gen",
            ACT_HAPPY_STRONG: "exc",
            '<|ACT:{"emotion":"happy"}|>': "gen",              # 没给强度：gen
            '<|ACT:{"emotion":"surprised"}|>': "exc",
            ACT_ANGRY: "ang",
            '<|ACT:{"emotion":"awkward"}|>': "shy",
            '<|ACT:{"emotion":"shy"}|>': "shy",
            '<|ACT:{"emotion":"SHY"}|>': "shy",                # 大小写都认
            '<|ACT {"emotion":"sad"}|>': "sad",                # 冒号可省（与壳 ALBION_ACT_RE 同形）
        }
        for text, scene in cases.items():
            self.assertEqual(VC.act_scene_of(text), scene, text)
        # neutral 族 / 没见过的名字：不给先验（宁可不加戏）
        for name in ("neutral", "think", "question", "curious", "smug", "love"):
            self.assertIsNone(VC.act_scene_of('<|ACT:{"emotion":"%s"}|>' % name), name)
        for text in ("", "没有标记的句子。", ACT_BROKEN,
                     '<|ACT:{"emotion":"sad"',                 # 没闭合：整条不吃
                     '<|ACT:{"emotion":123}|>'):
            self.assertIsNone(VC.act_scene_of(text), text)

    def test_act_only_fills_what_the_sentence_cannot_judge(self):
        with _env_without(VC.VOICE_ACT_ENV):                   # 默认开
            # 本句中性、没有线索 → 用 ACT
            self.assertEqual(self.cap(prefix=ACT_SAD), VC.compose_caption("sad"))
            # 第一个单元没有 prefix：ACT 落在中文原文里（raw_text 从 0 开始）
            self.assertEqual(self.cap(zh=ACT_SAD + "嗯。"), VC.compose_caption("sad"))
            # 本句自己判出 exc（标量）→ 用自己的，不被 ACT sad 覆盖
            self.assertEqual(self.cap(prefix=ACT_SAD,
                                      cues={"valence": 0.6, "arousal": 0.8, "intensity": 0.5}),
                             VC.compose_caption("exc"))
            # 本句有明示线索（兴奋）→ 自己的
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"src": [{"kind": "excite"}]}),
                             VC.compose_caption("exc"))
            # 本句自己在哭 → sob，ACT 改不了
            self.assertEqual(self.cap(prefix=ACT_SAD, zh="（大哭）不要走。"),
                             VC.compose_caption("sob"))

    def test_level_still_comes_from_cues(self):
        """强度仍走 `level_of(cues)`（arousal 不会自己判出场景，正好单独验档位）。"""
        with _env_without(VC.VOICE_ACT_ENV):
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"arousal": 0.9}),
                             VC.compose_caption("sad", "strong"))
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"arousal": 0.1}),
                             VC.compose_caption("sad", "weak"))

    def test_carry_beats_act(self):
        """前一句在哭，这条 ACT 说 happy → 仍延续哭腔（哭腔延续 > ACT 先验）。"""
        with _env_without(VC.VOICE_ACT_ENV):
            self.assertEqual(self.cap(prefix="（快哭了）我真的有点难受。" + ACT_HAPPY),
                             VC.compose_caption("cry", "weak"))
            self.assertEqual(self.cap(prefix="（大哭）对不起……" + ACT_HAPPY_STRONG),
                             VC.compose_caption("cry", "normal"))
            # 她换了语气（笑）→ 不延续；此时才轮到 ACT（sad），不是哭
            self.assertEqual(self.cap(prefix="（大哭）对不起……哈哈，逗你的。" + ACT_SAD),
                             VC.compose_caption("sad"))
            # ACT 挂在最后也不会把「换语气」那句挡住（回看前先把 ACT 剥掉）
            self.assertEqual(self.cap(prefix="（大哭）对不起……你小声一点。" + ACT_SAD),
                             VC.compose_caption("sad"))

    def test_last_act_wins(self):
        with _env_without(VC.VOICE_ACT_ENV):
            self.assertEqual(self.cap(prefix=ACT_ANGRY + ACT_SAD), VC.compose_caption("sad"))
            self.assertEqual(self.cap(prefix=ACT_SAD + ACT_ANGRY), VC.compose_caption("ang"))
            # prefix 里的是旧 ACT，中文原文里的是这条新的 → 新的算数
            self.assertEqual(self.cap(prefix=ACT_SAD, zh=ACT_HAPPY + "嗯。"),
                             VC.compose_caption("gen"))

    def test_broken_json_is_no_prior(self):
        with _env_without(VC.VOICE_ACT_ENV):
            self.assertEqual(self.cap(prefix=ACT_BROKEN), VC.compose_caption("neutral"))
            # 最后一条坏了 → 当没有（不退回更早那条）
            self.assertEqual(self.cap(prefix=ACT_SAD + ACT_BROKEN), VC.compose_caption("neutral"))

    def test_switch_off_is_old_behavior(self):
        with mock.patch.dict(os.environ, {VC.VOICE_ACT_ENV: "0"}, clear=False):
            self.assertEqual(self.cap(prefix=ACT_SAD), VC.compose_caption("neutral"))
            self.assertEqual(self.cap(prefix=ACT_SAD, zh=ACT_SAD + "嗯。"),
                             VC.compose_caption("neutral"))
            self.assertEqual(self.cap(prefix=ACT_SAD + ACT_ANGRY), VC.compose_caption("neutral"))

    def test_act_never_produces_sob_or_cry_and_no_emoji(self):
        for name in ("happy", "surprised", "sad", "angry", "awkward", "shy"):
            scene = VC.act_scene_of('<|ACT:{"emotion":"%s"}|>' % name)
            self.assertNotIn(scene, (None, "sob", "cry"), name)
        self.assertEqual(VC.pick_emoji(ACT_SAD + "我先走了。", "", "ごめんなさい。"), "")


class TestActOverridesWeak(unittest.TestCase):
    """任务 #24：ACT 可以顶掉本句的「弱判断」（phonation/标量 给的 gen·shy·coq）。

    依据口径：只有 `phonation`（soft→shy、breathy→coq）和标量（va≥0.2→gen）算弱；
    src 明示线索与日语表面线索不算弱；whispered→whi、exc/ang/sad/cry/sob 也不算弱。
    哭腔延续仍用本句自己的判断来判，所以延续 > ACT 不变；level 仍看 cues。
    """

    def cap(self, prefix="", zh="我先走了。", ja="ごめんなさい。", cues=None):
        return VC.caption_for(cues if cues is not None else {}, ja, zh, prefix=prefix)

    def test_weak_basis_table(self):
        self.assertTrue(VC.is_weak_scene("gen", "scalar"))
        self.assertTrue(VC.is_weak_scene("shy", "phonation"))
        self.assertTrue(VC.is_weak_scene("coq", "phonation"))
        for scene, basis in (("shy", "cue"), ("whi", "phonation"), ("exc", "scalar"),
                             ("sad", "scalar"), ("gen", "ja"), ("cry", "cry"),
                             ("sob", "cry"), (None, "fallback")):
            self.assertFalse(VC.is_weak_scene(scene, basis), (scene, basis))

    def test_weak_judgements_yield_to_act(self):
        with _env_without(VC.VOICE_ACT_ENV):                   # 默认开
            # phonation soft→shy / breathy→coq，标量 va0.25→gen：三种弱判断都让位
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"phonation": "soft"}),
                             VC.compose_caption("sad"))
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"phonation": "breathy"}),
                             VC.compose_caption("sad"))
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"valence": 0.25}),
                             VC.compose_caption("sad"))
            # ACT happy 顶掉时也照样生效（happy→gen）
            self.assertEqual(self.cap(prefix=ACT_HAPPY, cues={"phonation": "soft"}),
                             VC.compose_caption("gen"))
            self.assertEqual(self.cap(prefix=ACT_HAPPY, cues={"phonation": "breathy"}),
                             VC.compose_caption("gen"))

    def test_level_still_comes_from_cues(self):
        with _env_without(VC.VOICE_ACT_ENV):
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"phonation": "soft", "intensity": 0.1}),
                             VC.compose_caption("sad", "weak"))
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"phonation": "soft", "intensity": 0.9}),
                             VC.compose_caption("sad", "strong"))

    def test_explicit_cues_do_not_yield(self):
        with _env_without(VC.VOICE_ACT_ENV):
            # src 明示线索 → 本句说了算，ACT 不覆盖
            for kind, scene in (("shy", "shy"), ("whisper", "whi"), ("excite", "exc"),
                                ("sad", "sad"), ("breath", "coq"), ("soft", "shy")):
                self.assertEqual(self.cap(prefix=ACT_SAD, cues={"src": [{"kind": kind}]}),
                                 VC.compose_caption(scene), kind)
            # 否定的 shy 不算明示 → 本句判不出 → ACT 补位
            self.assertEqual(self.cap(prefix=ACT_SAD,
                                      cues={"src": [{"kind": "shy", "negated": True}]}),
                             VC.compose_caption("sad"))
            # whispered→whi 来自 phonation，但 whi 不在弱集
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"phonation": "whispered"}),
                             VC.compose_caption("whi"))

    def test_strong_judgements_do_not_yield(self):
        with _env_without(VC.VOICE_ACT_ENV):
            # 情绪本身很强：exc/sad 不让位（「太好了！」+ACT sad 仍是 exc）
            self.assertEqual(self.cap(prefix=ACT_SAD, zh="太好了！",
                                      cues={"valence": 0.6, "arousal": 0.8, "intensity": 0.5}),
                             VC.compose_caption("exc"))
            self.assertEqual(self.cap(prefix=ACT_HAPPY, cues={"valence": -0.4}),
                             VC.compose_caption("sad"))
            # 日语表面线索判出来的也不让位（「囁」→ whi，依据是 ja 不是 phonation）
            self.assertEqual(self.cap(prefix=ACT_SAD, ja="囁くように言う。"),
                             VC.compose_caption("whi"))

    def test_no_act_and_switch_off_are_old_behavior(self):
        # 没有 ACT：弱判断照旧
        self.assertEqual(self.cap(cues={"phonation": "soft"}), VC.compose_caption("shy"))
        self.assertEqual(self.cap(cues={"valence": 0.25}), VC.compose_caption("gen"))
        with mock.patch.dict(os.environ, {VC.VOICE_ACT_ENV: "0"}, clear=False):
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"phonation": "soft"}),
                             VC.compose_caption("shy"))
            self.assertEqual(self.cap(prefix=ACT_SAD, cues={"valence": 0.25}),
                             VC.compose_caption("gen"))
            self.assertEqual(self.cap(prefix=ACT_SAD), VC.compose_caption("neutral"))

    def test_carry_still_beats_act_over_weak(self):
        with _env_without(VC.VOICE_ACT_ENV):
            # 前句快哭 + ACT happy + 本句 soft → 仍延续 cry/weak
            self.assertEqual(self.cap(prefix="（快哭了）我真的有点难受。" + ACT_HAPPY,
                                      cues={"phonation": "soft"}),
                             VC.compose_caption("cry", "weak"))
            # 前句真哭 → cry/normal（不被 ACT happy 顶成 gen）
            self.assertEqual(self.cap(prefix="（大哭）对不起……" + ACT_HAPPY,
                                      cues={"phonation": "breathy"}),
                             VC.compose_caption("cry", "normal"))


class TestBridgeActPrior(unittest.TestCase):
    """桥接线：`source_prefix` / 中文原文里的 ACT 真的会变成 `voice_caption`。"""

    def prepare_with(self, raw, prefix, emo=None):
        env = dict(ON, **{VC.VOICE_ACT_ENV: "1"})
        with mock.patch.dict(os.environ, env, clear=False):
            service, _ = svc(ja="そう、ですか。",
                             emo=emo if emo is not None else {"arousal": 0.4, "intensity": 0.4,
                                                              "valence": 0.0})
            return prepare(service, req(speech=raw, raw=raw, prefix=prefix))

    def test_prefix_act_drives_caption(self):
        seg = self.prepare_with("嗯。", ACT_SAD).ja_segments[0]
        self.assertEqual(seg["voice_caption"], VC.compose_caption("sad"))
        self.assertNotIn("😭", seg["text"])          # ACT 先验不加 emoji

    def test_act_in_raw_text_drives_caption(self):
        """第一个单元：ACT 在 unit.start=0 的原文里，不在 prefix 里。"""
        seg = self.prepare_with(ACT_SAD + "嗯。", "").ja_segments[0]
        self.assertEqual(seg["voice_caption"], VC.compose_caption("sad"))

    def test_switch_off_in_bridge(self):
        env = dict(ON, **{VC.VOICE_ACT_ENV: "0"})
        with mock.patch.dict(os.environ, env, clear=False):
            service, _ = svc(ja="そう、ですか。",
                             emo={"arousal": 0.4, "intensity": 0.4, "valence": 0.0})
            res = prepare(service, req(speech="嗯。", raw="嗯。", prefix=ACT_SAD))
        self.assertEqual(res.ja_segments[0]["voice_caption"], VC.compose_caption("neutral"))


class TestActControlBlockInStream(unittest.TestCase):
    """9885：ACT 块进了会话原文，也不进 speech_text / 字幕，不改切句（任务 #23）。"""

    TEXTS = {
        "句首 ACT": (ACT_SAD + "指挥官，今天也辛苦了。要不要先休息一下？", "指挥官"),
        "句中 ACT": ("哎？" + ACT_HAPPY + "真的吗！太好了，我还以为你不会来了呢，所以一直一个人在这里发呆。",
                 "真的吗"),
        "嵌套 JSON": ("（小声）其实我一直在等你回来……" + ACT_HAPPY_STRONG + "那个，不要误会！", "不要误会"),
    }

    @staticmethod
    def feed(text):
        st = ST.SessionText("act")
        return st, st.feed(text, 0.0) + st.finish(1.0)

    def test_control_block_is_not_spoken(self):
        for name, (text, must) in self.TEXTS.items():
            st, units = self.feed(text)
            spoken = "".join(u.speech_text for u in units)
            self.assertNotIn("<|", spoken, name)
            self.assertNotIn("ACT", spoken, name)
            self.assertIn(must, spoken, name)
            self.assertEqual(units[-1].end, len(text), name)     # 原文覆盖到最后一个字
            self.assertFalse(st.unclosed_aside, name)

    def test_display_text_has_no_marker(self):
        """`display.span` / `sentence.start` 的文本 = 原文去掉 control 块（心声/标点一字不少）。"""
        for name, (text, _must) in self.TEXTS.items():
            st, units = self.feed(text)
            sess = types.SimpleNamespace(text=st)
            shown = "".join(SS.Coordinator.source_of(sess, u) for u in units)
            self.assertNotIn("<|", shown, name)
            self.assertEqual(shown, VC._strip_act(text), name)
            self.assertEqual(shown[-1], text[-1], name)          # 句末标点/感叹号原样留着

    def test_chunking_unchanged_by_marker(self):
        """把 ACT 块删掉：切出的可说单元序列（speech_text/kind/reason）必须逐项一样。"""
        for name, (text, _must) in self.TEXTS.items():
            _, with_act = self.feed(text)
            _, without = self.feed(VC._strip_act(text))
            self.assertEqual([(u.speech_text, u.kind, u.reason) for u in with_act],
                             [(u.speech_text, u.kind, u.reason) for u in without], name)


class TestActCuePrefix(unittest.TestCase):
    """ACT JSON 里的括号/引号/花括号不许带偏跨句指令的重放（`active_directive(source_prefix)`）。"""

    def test_directive_survives_act_json(self):
        self.assertEqual(CS.active_directive(ACT_SAD + "接下来都小声说。"), "soft")
        self.assertEqual(CS.active_directive("接下来都小声说。" + ACT_HAPPY_STRONG), "soft")
        self.assertEqual(CS.active_directive(ACT_HAPPY_STRONG + "接下来都耳语说。"), "whisper")
        self.assertIsNone(CS.active_directive("接下来都小声说。" + ACT_SAD + "可以正常说话了。"))
        self.assertIsNone(CS.active_directive(ACT_SAD + "今天好累。"))


class TestIntimateGoesToCodebook(unittest.TestCase):
    """亲密句不写自由描述，改走码本锚（2026-11-09 用户听感定档）。

    背景：自由描述把 `phonation=soft` 折成 shy「小さな声で、語尾を消え入るように」，
    句首那声「哈啊」听成高潮尾声。样张实听后只有**带喘息的强锚**合格，弱锚对带拟声的句子
    同样不合格。所以族=intimate 时桥不写 `voice_caption`，并把有拟声的句子的提示抬成
    breathy + 高强度，让规划器落到训练过的强锚（cfg 4.5）。
    """

    def setUp(self):
        # 跨轮兜底按进程记时间戳，用例之间必须清掉，否则互相串
        B2._last_intimate_at = None

    def test_japanese_direct_still_goes_to_intimate_anchor(self):
        """直出日语（2026-11-10）：日语直通单元**也要**走亲密码本锚。

        亲密段由脑直接写日语 ⇒ 单元走日语直通（`translated=False`），没有翻译腿的情绪。
        原来 `caption_on = translated and …` 把整块（含 `intimate_codebook_anchor`）关掉，
        直通的亲密句只能吃自由描述/规划器自己的判断。锚只看 ACT/句面证据，与情绪无关。
        """
        with mock.patch.dict(os.environ, ON, clear=False):
            service, calls = svc()           # 翻译腿是替身，日语根本不会走到它
            body = {"session_id": "s1", "generation": 1, "unit_id": "u9", "voice": "albion",
                    "source_range": [0, 7], "speech_text": "はぁ……んっ……",
                    "raw_text": "はぁ……んっ……",
                    "context_before": '<|ACT:{"emotion":"awkward","face":"bashful",'
                                      '"intimate":"steady"}|>'}
            res = prepare(service, B2.parse_request(body))
        seg = res.ja_segments[0]
        self.assertFalse(res.translated, "日语直通：没走翻译腿")
        self.assertEqual(calls, [])
        self.assertTrue(seg.get("intimate"), "段级 intimate 要带上（9885 用它选亲密气口）")
        self.assertEqual(seg["emotion"]["intimate_anchor"], "strong")   # 有拟声 ⇒ 强锚
        self.assertNotIn("voice_caption", seg, "直通没有情绪依据：仍然不许写自由描述")

    def test_japanese_direct_without_intimate_stage_keeps_no_emotion(self):
        """直通但 ACT 没标亲密 ⇒ 一个字都不许多：没有 emotion 字段、没有 intimate。"""
        with mock.patch.dict(os.environ, ON, clear=False):
            service, _ = svc()
            res = prepare(service, req(speech="今日は、少し疲れました。"))
        seg = res.ja_segments[0]
        self.assertFalse(res.translated)
        self.assertNotIn("emotion", seg)
        self.assertNotIn("intimate", seg)

    def test_intimate_with_moan_goes_to_strong_anchor(self):
        emo = {"arousal": 0.3, "intensity": 0.3, "valence": 0.0, "phonation": "soft"}
        a = B2.intimate_codebook_anchor(emo, "はぁ……！", "哈啊……！")
        self.assertIsNotNone(a)
        self.assertEqual(a["family"], "intimate")
        self.assertEqual(a["tier"], "strong")
        self.assertEqual(a["caption"], CB.A_BREATHY)
        self.assertAlmostEqual(a["cfg"], 4.5)
        # 抬提示：breathy 在 family_from_hint 里直接折成 intimate，强度够高才到强档
        self.assertEqual(a["hint"]["phonation"], "breathy")
        self.assertGreaterEqual(a["hint"]["intensity"], 0.9)

    def test_intimate_without_moan_weak_keeps_whisper(self):
        emo = {"arousal": 0.2, "intensity": 0.2, "valence": 0.0, "phonation": "voiced"}
        ja = "恥ずかしいです……"                 # 句面 shy ⇒ 族 intimate，但没有拟声
        a = B2.intimate_codebook_anchor(emo, ja, "好害羞……")
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["tier"]), ("intimate", "weak"))
        self.assertEqual(a["caption"], CB.A_WHISPER)
        self.assertAlmostEqual(a["cfg"], 4.5)
        self.assertIsNone(a["hint"])          # 没拟声就不动提示

    def test_intimate_without_moan_strong(self):
        emo = {"arousal": 0.8, "intensity": 0.8, "valence": 0.0, "phonation": "voiced"}
        a = B2.intimate_codebook_anchor(emo, "恥ずかしいです……", "好害羞……")
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))
        self.assertEqual(a["caption"], CB.A_BREATHY)

    def test_other_families_keep_free_caption(self):
        """bright / flirty / sad 一律照旧：还是写自由描述，码本锚决定为 None。"""
        for ja, want in (("はぁっ……！", "bright"),
                         ("あなたのものよ、ずっと。", "flirty"),
                         ("とても悲しいです……", "sad")):
            emo = {"arousal": 0.75, "intensity": 0.75, "valence": 0.0, "phonation": "soft"}
            self.assertIsNone(B2.intimate_codebook_anchor(emo, ja, ""), ja)
            self.assertEqual(B2.planned_family(emo, ja), want, ja)

    def test_pure_interjection_with_intimate_context(self):
        """局限性 1：「はぁっ……！」句面只能判出 bright，靠亲密前文认亲 → 强锚。"""
        emo = {"arousal": 0.75, "intensity": 0.75, "valence": 0.0, "phonation": "soft"}
        ctx = "はぁ……指揮官……ふぅ……そんな風に埋もれて、こんなに強く抱きしめられては……"
        self.assertEqual(B2.planned_family(emo, "はぁっ……！"), "bright")   # 句面确实读不出亲密
        a = B2.intimate_codebook_anchor(emo, "はぁっ……！", "哈啊……！", context_before=ctx)
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))
        self.assertEqual(a["caption"], CB.A_BREATHY)
        self.assertAlmostEqual(a["cfg"], 4.5)
        self.assertTrue(a["why"].startswith("ctx+moan:"), a["why"])

    def test_pure_interjection_with_daily_context_unchanged(self):
        """同样是纯拟声短句，前文在聊考试 ⇒ 不动（还是原来那条自由描述）。"""
        emo = {"arousal": 0.75, "intensity": 0.75, "valence": 0.0, "phonation": "soft"}
        ctx = "四大力学のこの体系はかなり広大ですから、もしお疲れになったら目を休めてくださいね。"
        self.assertIsNone(B2.intimate_codebook_anchor(emo, "はぁっ……！", "哈啊……！",
                                                      context_before=ctx))

    def test_bright_line_with_dialogue_and_intimate_context_now_anchors(self):
        """2026-11-09 第二次放宽：**前文亲密时**带台词的句子不再要求 `_is_interjection`。

        改动前这里返回 None（防误伤）；用户实听报 02/03 号两轮里「し、子宮口……」这类句子
        整句落 bright/strong cfg=3.0，所以改成：前文亲密 + 有拟声 ⇒ 直接锚。
        """
        emo = {"arousal": 0.75, "intensity": 0.75, "valence": 0.0, "phonation": "soft"}
        ctx = "はぁ……指揮官……ふぅ……そんな風に埋もれて、こんなに強く抱きしめられては……"
        ja = "はぁっ……！まだ、平気です。"
        self.assertFalse(SP._is_interjection(ja))
        a = B2.intimate_codebook_anchor(emo, ja, "哈啊……！我还撑得住。", context_before=ctx)
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))
        self.assertTrue(a["why"].startswith("ctx+moan:"), a["why"])

    def test_interjection_after_recent_intimate_goes_strong(self):
        """跨轮兜底：刚走过一句亲密锚，紧接着一个**没有前文**的纯「はぁっ……！」→ 强锚。"""
        emo = {"arousal": 0.75, "intensity": 0.75, "valence": 0.0, "phonation": "soft"}
        first = B2.intimate_codebook_anchor(
            emo, "はぁ……指揮官……ふぅ……そんな風に埋もれて、こんなに強く抱きしめられては……",
            "哈啊……指挥官……")
        self.assertIsNotNone(first)
        self.assertIsNotNone(B2._last_intimate_at)          # 句面亲密才刷新时间戳
        a = B2.intimate_codebook_anchor(emo, "はぁっ……！", "哈啊……！", context_before="")
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))
        self.assertEqual(a["caption"], CB.A_BREATHY)
        self.assertTrue(a["why"].startswith("recent+moan:"), a["why"])

    def test_interjection_after_window_expired_unchanged(self):
        """窗口过期（拨到窗口外 1 秒）：同样的纯拟声短句回到原样，不写锚。"""
        emo = {"arousal": 0.75, "intensity": 0.75, "valence": 0.0, "phonation": "soft"}
        B2.intimate_codebook_anchor(
            emo, "はぁ……指揮官……ふぅ……そんな風に埋もれて、こんなに強く抱きしめられては……",
            "哈啊……指挥官……")
        B2._last_intimate_at = time.monotonic() - (B2.INTIMATE_RECENT_S + 1)
        self.assertIsNone(B2.intimate_codebook_anchor(emo, "はぁっ……！", "哈啊……！",
                                                      context_before=""))

    # ---- 2026-11-09 第二次放宽：8 分钟后的那一轮整轮落 bright/strong cfg=3.0 -------------

    def test_window_is_thirty_minutes(self):
        """窗口 300s → 1800s：用户打字回一轮（实测隔 8 分钟）不会再掉出窗口。"""
        self.assertAlmostEqual(B2.INTIMATE_RECENT_S, 1800.0)
        emo = {"arousal": 0.8, "intensity": 0.8, "valence": 0.6, "phonation": "normal"}
        B2._last_intimate_at = time.monotonic() - 480            # 8 分钟前走过锚
        a = B2.intimate_codebook_anchor(emo, "はぁぁ……！", "哈啊啊……！")
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))
        self.assertTrue(a["why"].startswith("recent+moan:"), a["why"])

    def test_climax_mark_counts_as_moan_cue(self):
        """「——っ！」整句没有独立拟声词：`CLIMAX_MARKS` 自己算命中，写标记本身。"""
        self.assertEqual(B2.moan_cues("——っ！", "——唔！"), ["——っ"])
        self.assertIn("んんんっ", B2.moan_cues("んんんっ……！！", "嗯嗯嗯……！！"))
        # 高潮固定式的「！」是表演的一部分，不去掉；非高潮纯拟声照旧去
        self.assertEqual(B2.strip_nonclimax_bang("——っ！"), "——っ！")
        self.assertEqual(B2.strip_nonclimax_bang("はぁ……！"), "はぁ……")

    def test_climax_mark_in_recent_window_goes_strong(self):
        """用户报的第一句：窗口内「——っ！」要走强锚（改动前 why=None → bright/strong cfg=3.0）。"""
        emo = {"arousal": 0.8, "intensity": 0.8, "valence": 0.6, "phonation": "normal"}
        B2._last_intimate_at = time.monotonic() - 60
        a = B2.intimate_codebook_anchor(emo, "——っ！", "——唔！")
        self.assertIsNotNone(a)
        self.assertEqual(a["tier"], "strong")
        self.assertAlmostEqual(a["cfg"], 4.5)
        self.assertEqual(a["caption"], CB.A_BREATHY)
        self.assertEqual(a["why"], "recent+moan:——っ")

    def test_dialogue_line_without_cue_in_recent_window_goes_bright_anchor(self):
        """「し、子宮口……」：没拟声、句面读不出族、规划器会判 bright ⇒ 窗口内也走锚。"""
        emo = {"arousal": 0.8, "intensity": 0.8, "valence": 0.6, "phonation": "normal"}
        ja = "し、子宮口……"
        self.assertIsNone(SP._match(ja))
        self.assertEqual(B2.planned_family(emo, ja), "bright")
        B2._last_intimate_at = time.monotonic() - 60
        a = B2.intimate_codebook_anchor(emo, ja, "子、子宫口……")
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))   # 档位按 _hint_tier
        self.assertIsNone(a["hint"])                  # 没拟声就不动提示
        self.assertEqual(a["why"], "recent+bright")

    def test_readable_bright_line_in_recent_window_unchanged(self):
        """窗口内**句面读得出族**的明亮句（「嬉しいです！」）不动 —— style 不是 None 就不认亲。"""
        emo = {"arousal": 0.8, "intensity": 0.8, "valence": 0.8, "phonation": "normal"}
        self.assertEqual(SP._match("嬉しいです！"), "happy")
        B2._last_intimate_at = time.monotonic() - 60
        self.assertIsNone(B2.intimate_codebook_anchor(emo, "嬉しいです！", "好开心！"))

    def test_dialogue_line_outside_window_unchanged(self):
        """窗口外同一句回到原样（None）—— 放宽只发生在窗口内。"""
        emo = {"arousal": 0.8, "intensity": 0.8, "valence": 0.6, "phonation": "normal"}
        B2._last_intimate_at = time.monotonic() - (B2.INTIMATE_RECENT_S + 1)
        self.assertIsNone(B2.intimate_codebook_anchor(emo, "し、子宮口……", "子、子宫口……"))

    def test_ctx_branch_also_refreshes_timestamp(self):
        """只要走了锚就续期：ctx 分支（前文亲密）也要刷新，否则下一句立刻掉出窗口。"""
        emo = {"arousal": 0.3, "intensity": 0.3, "valence": 0.0, "phonation": "soft"}
        ctx = "はぁ……指揮官……ふぅ……そんな風に埋もれて、こんなに強く抱きしめられては……"
        self.assertIsNone(B2._last_intimate_at)
        a = B2.intimate_codebook_anchor(emo, "はぁっ……！", "哈啊……！", context_before=ctx)
        self.assertTrue(a["why"].startswith("ctx+moan:"), a["why"])
        self.assertIsNotNone(B2._last_intimate_at)
        # 紧接着、没有前文的一句：靠刚才刷新出来的时间戳认亲
        b = B2.intimate_codebook_anchor(emo, "はぁぁ……！", "哈啊啊……！")
        self.assertIsNotNone(b)
        self.assertTrue(b["why"].startswith("recent+moan:"), b["why"])

    def test_prepare_writes_no_voice_caption_for_intimate(self):
        """接线：亲密句的准备结果里**没有** voice_caption（规划器因此回码本锚）。"""
        emo = {"arousal": 0.3, "intensity": 0.3, "valence": 0.0, "phonation": "soft"}
        s, _ = svc(ja="はぁ……！", emo=emo)
        with mock.patch.dict(os.environ, ON):
            res = prepare(s, req(unit_id="hi", speech="哈啊……！"))
        seg = res.ja_segments[0]
        self.assertNotIn("voice_caption", seg)
        # 提示被抬成 breathy（规划器据此判 intimate + 强档）
        self.assertEqual(seg["emotion"]["phonation"], "breathy")
        self.assertGreaterEqual(seg["emotion"]["intensity"], 0.9)

    def test_prepare_keeps_voice_caption_for_bright(self):
        """对照：bright 那句照旧写自由描述（本例是 shy 档的「小さな声で…」，已知局限）。"""
        emo = {"arousal": 0.75, "intensity": 0.75, "valence": 0.0, "phonation": "soft"}
        s, _ = svc(ja="はぁっ……！", emo=emo)
        with mock.patch.dict(os.environ, ON):
            res = prepare(s, req(unit_id="bri", speech="哈啊……！"))
        seg = res.ja_segments[0]
        self.assertIn("voice_caption", seg)
        self.assertIsNone(VC.validate_caption(seg["voice_caption"]))


class TestCryBeatsIntimateAnchor(unittest.TestCase):
    """#77：哭戏里的抽泣（うっ/ん…）被 `SP._match` 判成亲密 style 时会走喘息锚，哭戏被念成喘。

    修法：只用句面关键词表判出亲密那一支（无 ACT 阶段、也不在同条回复/前文亲密里）——
    中文原文有哭的证据（`sob_of` / `cry_cue`）**且** `emo["valence"] <= -0.3` ⇒ 不走亲密锚，
    让 `voice_caption` 按哭描述。ACT 阶段支 / `turn_intimate` 支 / 跨轮窗口支都不动。
    """

    # 76 的 D12（公开 L02 哭戏句，不是真实聊天记录）+ 一条会命中亲密 style 的译文
    CRY_ZH = "呜……对不起，指挥官……您送我的重要茶杯，被我摔碎了……"
    CRY_JA = "うっ……ん……ごめんなさい、指揮官……"
    NEG_EMO = {"valence": -0.55, "arousal": 0.4, "intensity": 0.5, "phonation": "breathy"}

    def setUp(self):
        B2._last_intimate_at = None

    def test_cry_with_intimate_style_and_negative_valence_skips_anchor(self):
        self.assertEqual(SP.STYLE_FAMILY.get(SP._match(self.CRY_JA) or "calm"), "intimate",
                         "前提：译文句面被判成亲密 style（拟声命中）")
        self.assertIsNone(B2.intimate_codebook_anchor(self.NEG_EMO, self.CRY_JA, self.CRY_ZH))
        # 不走亲密锚后，后面的 voice_caption 按快哭描述（不是喘息锚/撒娇）
        cap = VC.caption_for(self.NEG_EMO, self.CRY_JA, self.CRY_ZH)
        self.assertEqual(cap, VC.compose_caption("cry", "normal"))
        self.assertEqual(cap, "今にも泣き出しそうに、声を震わせて話す。")
        self.assertNotEqual(cap, CB.A_BREATHY)

    def test_intimate_line_with_wu_opening_still_anchors(self):
        """亲密句：「呜……」开头 + valence ≥ 0（或缺省）+ 喘息拟声 → 仍走亲密锚。"""
        zh = "呜……好舒服……不要停……"
        ja = "はぁ……んっ……もっと、感じて……"
        self.assertTrue(VC.cry_cue(zh), "74b 的「呜……」开头规则在亲密句里也会命中")
        self.assertEqual(SP.STYLE_FAMILY.get(SP._match(ja) or "calm"), "intimate")
        for emo in ({"valence": 0.0, "arousal": 0.5}, {"valence": 0.3, "arousal": 0.5},
                    {"arousal": 0.5}):
            a = B2.intimate_codebook_anchor(emo, ja, zh)
            self.assertIsNotNone(a, emo)
            self.assertEqual(a["family"], "intimate", emo)

    def test_negative_valence_without_cry_evidence_still_anchors(self):
        """只有负 valence、中文没有哭的证据 ⇒ 不动（这句不是哭）。"""
        zh = "别趴在桌上睡，肩上要着凉的。"
        ja = "はぁ……んっ……もっと、感じて……"
        emo = {"valence": -0.6, "arousal": 0.3}
        self.assertFalse(VC.cry_cue(zh))
        self.assertIsNotNone(B2.intimate_codebook_anchor(emo, ja, zh))

    def test_act_intimate_stage_beats_cry_guard(self):
        """有 ACT intimate 阶段时，即使中文有哭证据 + 负 valence，仍走亲密（ACT 优先）。"""
        zh = '<|ACT:{"emotion":"awkward","intimate":"steady"}|>' + self.CRY_ZH
        a = B2.intimate_codebook_anchor(self.NEG_EMO, self.CRY_JA, zh)
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["why"]), ("intimate", "act:steady"))

    def test_same_turn_intimate_beats_cry_guard(self):
        """同条回复已在亲密（same_turn / 前文亲密）⇒ 仍走亲密锚。"""
        a = B2.intimate_codebook_anchor(self.NEG_EMO, self.CRY_JA, self.CRY_ZH,
                                        same_turn_intimate=True)
        self.assertIsNotNone(a)
        self.assertEqual(a["family"], "intimate")
        ctx = "はぁ……指揮官……んっ……"
        b = B2.intimate_codebook_anchor(self.NEG_EMO, self.CRY_JA, self.CRY_ZH, context_before=ctx)
        self.assertIsNotNone(b)
        self.assertEqual(b["family"], "intimate")

    def test_cry_guard_logs_reason_without_original_text(self):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            B2.intimate_codebook_anchor(self.NEG_EMO, self.CRY_JA, self.CRY_ZH, unit_id="u77")
        out = buf.getvalue()
        self.assertIn("[voice] unit=u77 哭戏优先，不走亲密锚", out)
        self.assertNotIn(self.CRY_ZH, out, "日志不落中文原文")
        self.assertNotIn("うっ", out, "日志不落日文译文")

    def test_prepare_keeps_cry_caption_instead_of_intimate(self):
        """接线：D12 这种单元在 prepare 结果里没有段级 intimate，voice_caption 是哭描述。"""
        s, _ = svc(ja=self.CRY_JA, emo=dict(self.NEG_EMO))
        with mock.patch.dict(os.environ, ON):
            res = prepare(s, req(unit_id="cry", speech=self.CRY_ZH, raw=self.CRY_ZH))
        seg = res.ja_segments[0]
        self.assertNotIn("intimate", seg)
        self.assertEqual(seg["voice_caption"], VC.compose_caption("cry", "normal"))


class TestIntimateAnchorReachesPlan(unittest.TestCase):
    """2026-11-09 样张 B:1：桥判了 intimate/strong，规划器却折成 bright/strong cfg=3.2。

    原因在规划器的弱线索闸门（`scene_plan` 里"闸门弃权就作废 hint phonation"那条）：桥抬上去的
    breathy 被当成"上游自述"剥掉，只剩 arousal/intensity=0.9 ⇒ `family_from_hint` 给出 bright。
    修法是桥把判定显式带出来（`emotion.intimate_anchor`），闸门见到它就不剥 —— 只对桥真的打过
    标记的单元例外，别的 hint 逐字不变。
    """

    ANCHORED = {"arousal": 0.65, "intensity": 0.9, "valence": 0.0,
                "phonation": "breathy", "intimate_anchor": "strong"}

    def setUp(self):
        B2._last_intimate_at = None

    def _plan(self, text, emotion, prev=None):
        units = [{"unit_id": "u0", "text": text, "advance": True, "emotion": emotion}]
        recs, state = SP.plan_units_v3(units, "", prev=prev, plan_version=4,
                                       allow_neutral_whisper=True, weak_delivery=True,
                                       cue_scope=False, refusal_guard=False,
                                       hint_phonation=False, cross_sentence=False,
                                       ja_stage_cue=False, level_rebase=False,
                                       voice_caption=True)
        return recs[0], state

    def test_anchored_hint_wins_over_weak_delivery_gate(self):
        rec, _ = self._plan("あっ……", self.ANCHORED)
        self.assertEqual((rec["family"], rec["tier"]), ("intimate", "strong"))
        self.assertAlmostEqual(rec["cfg"], 4.5)
        self.assertEqual(rec["caption"], CB.A_BREATHY)
        # `/v2/plan` 处理器会再给记录补 codebook_version=V2（v4 渲染必填）——cf. scene_plan.install
        self.assertEqual(CB.CODEBOOK_VERSION_V2, 2)

    def test_same_hint_without_marker_is_still_bright(self):
        """对照：没有桥的标记（= 上游自述）就照旧折成 bright —— 非亲密句一点没变。"""
        plain = {k: v for k, v in self.ANCHORED.items() if k != "intimate_anchor"}
        rec, _ = self._plan("あっ……", plain)
        self.assertEqual(rec["family"], "bright")
        self.assertAlmostEqual(rec["cfg"], 3.2)

    def test_bridge_marks_and_strips_interjection(self):
        """接线：桥的亲密锚一起带出 `intimate` 段标记 + 提示标记，并去掉非高潮拟声的「！」。"""
        emo = {"arousal": 0.65, "intensity": 0.6, "valence": 0.0, "phonation": "breathy"}
        B2.intimate_codebook_anchor(emo, "はぁ……指揮官……", "")        # 让"刚才在亲密"成立
        s, _ = svc(ja="あっ……！", emo=emo)
        with mock.patch.dict(os.environ, ON):
            res = prepare(s, req(unit_id="b1", speech="啊……！", raw="啊……！"))
        seg = res.ja_segments[0]
        self.assertTrue(seg.get("intimate"))
        self.assertEqual(seg["emotion"]["intimate_anchor"], "strong")
        self.assertEqual(seg["text"], "あっ……")
        rec, _ = self._plan(seg["text"], seg["emotion"])
        self.assertEqual((rec["family"], rec["tier"]), ("intimate", "strong"))
        self.assertAlmostEqual(rec["cfg"], 4.5)

    def test_plain_line_has_no_intimate_marker(self):
        """非亲密单元：不带 `intimate` 段字段、不带提示标记、文本一字不动。"""
        s, _ = svc(ja="今日はいい天気ですね。",
                   emo={"arousal": 0.2, "intensity": 0.3, "valence": 0.0, "phonation": "voiced"})
        with mock.patch.dict(os.environ, ON):
            res = prepare(s, req(unit_id="n1", speech="今天天气不错。", raw="今天天气不错。"))
        seg = res.ja_segments[0]
        self.assertNotIn("intimate", seg)
        self.assertNotIn("intimate_anchor", seg.get("emotion") or {})
        self.assertEqual(seg["text"], "今日はいい天気ですね。")


class TestBangStrip(unittest.TestCase):
    """非高潮纯拟声去「！」（2026-11-09）：只动送去渲染的日文，字幕不受影响。"""

    def test_rules(self):
        f = B2.strip_nonclimax_bang
        self.assertEqual(f("はぁ……！"), "はぁ……")
        self.assertEqual(f("あっ！"), "あっ")
        self.assertEqual(f("んっ……！ "), "んっ……")
        # 高潮固定式：那个「！」是表演本身的一部分，保留
        self.assertEqual(f("んんんっ……！！"), "んんんっ……！！")
        self.assertEqual(f("はぁ……——っ！"), "はぁ……——っ！")
        # 不是纯拟声 / 本来没「！」 ⇒ 原样
        self.assertEqual(f("指揮官……はぁ……！"), "指揮官……はぁ……！")
        self.assertEqual(f("はぁ……"), "はぁ……")
        self.assertEqual(f("普通の文です。"), "普通の文です。")
        self.assertEqual(f(""), "")


try:
    import httpx
except ImportError:              # 生产 venv 有 httpx；缺了就把转发测试标 skip，别让整套挂掉
    httpx = None
    TestGatewayForwarding = unittest.skip("没有 httpx")(TestGatewayForwarding)


class TestIntimateActStage(unittest.TestCase):
    """脑在 ACT 里标亲密阶段（2026-11-10）。

    任务 #4 的结论：亲密与否现在由她本人写在 ACT 里（"slow"/"steady"/"fast"/"peak"/"after"），
    桥的句面词表 + 30 分钟窗口退成后备。这里锁四件事：各阶段档位、有拟声抬提示、
    没有标记照旧走猜测、非法值当没写。
    """

    def setUp(self):
        B2._last_intimate_at = None

    @staticmethod
    def act(stage):
        return '<|ACT:{"emotion":"awkward","intimate":"%s"}|>' % stage

    def anchor(self, stage=None, ja="はい、わかりました。", zh="好，我知道了。", ctx="", intensity=0.3):
        return B2.intimate_codebook_anchor(
            {"arousal": intensity, "intensity": intensity, "valence": 0.0},
            ja, (self.act(stage) + zh) if stage else zh, context_before=ctx)

    def test_stages_map_to_tiers(self):
        """steady/fast/peak 一律强锚；slow/after 没拟声按提示强度（0.3 ⇒ 弱锚）。"""
        for stage in ("steady", "fast", "peak"):
            a = self.anchor(stage)
            self.assertIsNotNone(a, stage)
            self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"), stage)
            self.assertEqual(a["caption"], CB.A_BREATHY, stage)
            self.assertAlmostEqual(a["cfg"], 4.5, msg=stage)
            self.assertEqual(a["why"], "act:" + stage)
            self.assertIsNone(a["hint"], stage)          # 没拟声不动提示
        for stage in ("slow", "after"):
            a = self.anchor(stage)
            self.assertIsNotNone(a, stage)
            self.assertEqual((a["family"], a["tier"]), ("intimate", "weak"), stage)
            self.assertEqual(a["caption"], CB.A_WHISPER, stage)
            self.assertEqual(a["why"], "act:" + stage)

    def test_strong_hint_follows_intensity_for_slow(self):
        """slow 没拟声时还是看强度：0.8 ⇒ 强锚。"""
        a = self.anchor("slow", intensity=0.8)
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))
        self.assertEqual(a["caption"], CB.A_BREATHY)

    def test_moan_makes_slow_and_after_strong(self):
        """有拟声命中 ⇒ 强锚，并把提示抬成 breathy + 高强度（照旧 INTIMATE_STRONG_HINT）。"""
        for stage in ("slow", "after", "steady"):
            a = self.anchor(stage, ja="はぁ……！", zh="哈啊……！")
            self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"), stage)
            self.assertEqual(a["hint"]["phonation"], "breathy", stage)
            self.assertGreaterEqual(a["hint"]["intensity"], 0.9, stage)
            self.assertEqual(a["why"], "act:" + stage)

    def test_survives_without_emotion_hint(self):
        """emotion 提示缺失（emo=None）时标记照样成立，慢档按默认强度定档。"""
        a = B2.intimate_codebook_anchor(None, "はい。", self.act("steady") + "好。")
        self.assertEqual((a["family"], a["tier"]), ("intimate", "strong"))

    def test_no_key_keeps_old_guess(self):
        """不写这个键 ⇒ 逐字段走改动前的规则：这句句面读不出亲密、窗口是空的，照旧 None。"""
        self.assertIsNone(self.anchor(None))
        self.assertIsNone(self.anchor(None, ja="はぁっ……！", zh="哈啊……！"))

    def test_illegal_value_is_ignored(self):
        """白名单外 / 非字符串 ⇒ 当没写（不报错、也不凭空变亲密）。"""
        for bad in ("climax", "sloww", "", None):
            zh = '好。<|ACT:{"emotion":"shy","intimate":%s}|>' % (
                json.dumps(bad) if bad is not None else "null")
            self.assertIsNone(B2.act_intimate_stage(zh), bad)
            self.assertIsNone(B2.intimate_codebook_anchor(
                {"intensity": 0.3}, "はい。", zh), bad)

    def test_stage_can_come_from_source_prefix(self):
        """ACT 只在首单元的 raw_text 里：后面几个单元的 raw_text 没有它，靠 context_before 读到。"""
        stage = B2.act_intimate_stage(_PREFIX_ONLY := self.act("peak") + "第一句。")
        self.assertEqual(stage, "peak")
        a = self.anchor(None, ctx=_PREFIX_ONLY)
        self.assertIsNotNone(a)
        self.assertEqual((a["family"], a["tier"], a["why"]), ("intimate", "strong", "act:peak"))

    def test_last_act_wins_and_case_insensitive(self):
        """大小写/前后空白都不挑；两条 ACT 时以最后一条为准。"""
        self.assertEqual(B2.act_intimate_stage(self.act(" Slow ")), "slow")
        text = self.act("slow") + "嗯……" + '<|ACT:{"emotion":"shy","intimate":"Peak"}|>后面。'
        self.assertEqual(B2.act_intimate_stage(text), "peak")

    def test_mark_refreshes_recent_window(self):
        """标了亲密就续期：下一轮纯拟声句还能靠跨轮兜底（与原句面路径一致）。"""
        self.anchor("steady")
        self.assertIsNotNone(B2._last_intimate_at)


if __name__ == "__main__":
    unittest.main(verbosity=2)
