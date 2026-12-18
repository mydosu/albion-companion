# -*- coding: utf-8 -*-
"""v5 引擎开关接进 9889（2026-12-18 默认切到 v5）：v5 为默认，显式 v4 才走旧 v4.1 分支。

锁这几件事（不联网、不用 GPU；合成腿/v5 运行时都是替身或纯函数）：
  * `ALBION_TTS_ENGINE`：默认（含空值 / irodori / 非法值）走 v5、显式 `v4` 才走 v4.1、非法值能看出「不合法」；
  * v4.1 单元字段：`ALBION_VOICE_TAGS` 关着时整条链路字段集与改动前逐字节相同（没有
    `text_tagged`）；开着时桥写 `text_tagged`，9885 原样透传给 9889，v4.1 引擎忽略它；
  * v5 合成腿：文本优先 `text_tagged`、日文 caption 当 Style caption、四个 cfg/步数/时长倍率
    可配且默认就是阿尔比恩那套；别的船用参考音、不挂 LoRA；
  * v5 的分段男声漂移：≥0.3s 静音切段，每段 ≥0.5s 且有声比例 ≥0.15 的 F0 中位 <260Hz 算漂移；
  * 段尾残声（两个引擎都生效）：末尾还在响 + 那截 <0.3s + 前面 ≥0.4s 静音才裁；正常句尾、
    长的轻叹气、低于 -40dBFS 的叹气、连续的话都不裁；
  * 桥的切段上限随引擎变：v4.1=60、v5=120，`ALBION_JA_SEG_MAX` 可覆盖。
"""
import asyncio
import json
import os
import pathlib
import sys
import tempfile
import unittest
from types import SimpleNamespace
from unittest import mock

import numpy as np
import httpx

HERE = pathlib.Path(__file__).resolve()
ROOT = HERE.parents[2]
sys.path.insert(0, str(ROOT / "tts" / "irodori"))
sys.path.insert(0, str(ROOT / "tts" / "stream"))

import bridge_v2 as B2             # noqa: E402
import engine_v5 as E5             # noqa: E402
import render_queue as RQ          # noqa: E402
import scene_plan as SP            # noqa: E402
import stream_server as SS         # noqa: E402
import tts_engine as TE            # noqa: E402

SR = 16000


def tone(f0_hz=320.0, dur_s=0.5, amp=0.5):
    t = np.arange(int(dur_s * SR)) / float(SR)
    return (amp * np.sin(2 * np.pi * f0_hz * t)).astype("float32")


def silence(dur_s):
    return np.zeros(int(dur_s * SR), dtype="float32")


def wave(*parts):
    return np.concatenate(parts).astype("float32")


def unit(**extra):
    u = {"unit_id": "u0", "text": "はい、そうですね。", "caption": "自然な声で、丁寧に",
         "cfg": 3.0, "family": "neutral", "voice": "albion"}
    u.update(extra)
    return u


class EngineSwitchTest(unittest.TestCase):
    def test_default_is_v5(self):
        self.assertEqual(TE.engine_name({}), "v5")
        self.assertTrue(TE.engine_known({}))

    def test_irodori_and_v5_both_v5(self):
        for raw in ("irodori", "IRODORI", "v5", " V5 "):
            self.assertEqual(TE.engine_name({"ALBION_TTS_ENGINE": raw}), "v5", raw)
            self.assertTrue(TE.engine_known({"ALBION_TTS_ENGINE": raw}), raw)

    def test_explicit_v4_selects_v4(self):
        for raw in ("v4", " V4 "):
            self.assertEqual(TE.engine_name({"ALBION_TTS_ENGINE": raw}), "v4", raw)
            self.assertTrue(TE.engine_known({"ALBION_TTS_ENGINE": raw}), raw)

    def test_illegal_values_fall_back_to_v5_and_are_reported(self):
        for raw in ("v6", "nope", "gsv", "irodori-v5"):
            env = {"ALBION_TTS_ENGINE": raw}
            self.assertEqual(TE.engine_name(env), "v5", raw)
            self.assertFalse(TE.engine_known(env), "非法值要能被调用方看出来并打日志：%r" % raw)


class EngineV5ConfigTest(unittest.TestCase):
    def test_defaults_match_albion_config(self):
        cfg = E5.config({})
        self.assertTrue(cfg["root"].endswith(os.path.join("tts", "irodori-v5")))
        self.assertEqual(os.path.basename(cfg["checkpoint"]), "model.safetensors")
        self.assertTrue(cfg["checkpoint"].replace("\\", "/").endswith(
            "checkpoints/v5-Small/model.safetensors"))
        self.assertTrue(cfg["lora"].replace("\\", "/").endswith(
            "outputs/albion_lora/checkpoint_0000100"))
        self.assertTrue(cfg["embed"].replace("\\", "/").endswith(
            "outputs/albion_si/checkpoint_0001250.speaker.safetensors"))
        self.assertEqual((cfg["cfg_text"], cfg["cfg_tag"], cfg["cfg_speaker"], cfg["cfg_style"]),
                         (5.0, 5.0, 5.0, 5.0))
        self.assertEqual(cfg["num_steps"], 40)
        self.assertEqual(cfg["duration_scale"], 1.0)
        self.assertEqual((cfg["codec_device"], cfg["codec_precision"]), ("cuda", "bf16"))

    def test_cpu_codec_needs_fp32(self):
        with self.assertRaises(ValueError):
            E5.config({"ALBION_V5_CODEC_DEVICE": "cpu"})
        cfg = E5.config({"ALBION_V5_CODEC_DEVICE": "cpu",
                         "ALBION_V5_CODEC_PRECISION": "fp32"})
        self.assertEqual((cfg["codec_device"], cfg["codec_precision"]), ("cpu", "fp32"))

    def test_env_overrides_everything(self):
        with tempfile.TemporaryDirectory() as d:
            env = {
                "ALBION_IRODORI_V5": d,
                "ALBION_V5_CHECKPOINT": "ckpt/custom.safetensors",
                "ALBION_V5_LORA": "lora/custom",
                "ALBION_V5_EMBED": "emb/custom.safetensors",
                "ALBION_V5_CFG_TEXT": "2.5", "ALBION_V5_CFG_TAG": "4",
                "ALBION_V5_CFG_SPEAKER": "6", "ALBION_V5_CFG_STYLE": "7",
                "ALBION_V5_STEPS": "32", "ALBION_V5_DURATION_SCALE": "1.1",
            }
            cfg = E5.config(env)
        self.assertEqual(cfg["root"], os.path.abspath(d))
        self.assertEqual(cfg["checkpoint"], os.path.join(os.path.abspath(d), "ckpt/custom.safetensors"))
        self.assertEqual(cfg["lora"], os.path.join(os.path.abspath(d), "lora/custom"))
        self.assertEqual(cfg["embed"], os.path.join(os.path.abspath(d), "emb/custom.safetensors"))
        self.assertEqual((cfg["cfg_text"], cfg["cfg_tag"], cfg["cfg_speaker"], cfg["cfg_style"]),
                         (2.5, 4.0, 6.0, 7.0))
        self.assertEqual(cfg["num_steps"], 32)
        self.assertAlmostEqual(cfg["duration_scale"], 1.1)

    def test_bad_numbers_are_rejected_not_silently_defaulted(self):
        with self.assertRaises(ValueError):
            E5.config({"ALBION_V5_STEPS": "abc"})
        with self.assertRaises(ValueError):
            E5.config({"ALBION_V5_DURATION_SCALE": "0"})

    def test_lora_and_embed_can_be_disabled_explicitly(self):
        for word in ("none", "off", "NONE", "null"):
            cfg = E5.config({"ALBION_V5_LORA": word})
            self.assertEqual(cfg["lora"], "", word)
        root = os.path.abspath(E5.config({})["root"])
        self.assertEqual(os.path.normpath(E5.config({"ALBION_V5_LORA": "outputs/x"})["lora"]),
                         os.path.normpath(os.path.join(root, "outputs", "x")))
        with tempfile.TemporaryDirectory() as d:
            emb = os.path.join(d, "emb.safetensors")
            with open(emb, "wb") as f:
                f.write(b"x")
            cfg = dict(E5.config({"ALBION_IRODORI_V5": d, "ALBION_V5_LORA": "none"}),
                       embed=emb)
            got = E5.resolve_assets("albion", cfg, ["a.wav"], warn=lambda *_: None)
        self.assertIsNone(got["lora"], "显式 none ⇒ 不挂 LoRA，且不当作缺文件告警")
        self.assertEqual(got["embed"], emb)


class EngineV5RequestTest(unittest.TestCase):
    def test_text_prefers_text_tagged(self):
        cfg = E5.config({})
        assets = {"lora": None, "embed": None, "refs": ["a.wav"]}
        kw = E5.request_kwargs("はい、指揮官。", "[calm, composed]はい、指揮官。", "優しく",
                               44, cfg, assets)
        self.assertEqual(kw["text"], "[calm, composed]はい、指揮官。")
        self.assertEqual(kw["style_caption"], "優しく")
        self.assertEqual(kw["seed"], 44)
        self.assertEqual(kw["ref_wavs"], ["a.wav"])

    def test_text_fallback_and_cfgs_duration(self):
        cfg = dict(E5.config({}), duration_scale=1.15)
        assets = {"lora": "/lora", "embed": "/emb.safetensors", "refs": []}
        kw = E5.request_kwargs("本文", None, "", 7, cfg, assets)
        self.assertEqual(kw["text"], "本文")
        self.assertNotIn("style_caption", kw)          # 空 caption 不传
        self.assertEqual(kw["ref_embed"], "/emb.safetensors")
        self.assertEqual(kw["lora_adapter"], "/lora")
        self.assertEqual((kw["cfg_scale_text"], kw["cfg_scale_tag"],
                          kw["cfg_scale_speaker"], kw["cfg_scale_style"]), (5.0, 5.0, 5.0, 5.0))
        self.assertEqual(kw["num_steps"], 40)
        self.assertAlmostEqual(kw["duration_scale"], 1.15)

    def test_request_kwargs_strips_emoji_from_plain_and_tagged(self):
        cfg = E5.config({})
        assets = {"lora": None, "embed": None, "refs": ["a.wav"]}
        kw_plain = E5.request_kwargs("少し休んでくださいね……🥱", None, "", 7, cfg, assets)
        self.assertEqual(kw_plain["text"], "少し休んでくださいね……")
        kw_tagged = E5.request_kwargs(
            "少し休んでくださいね……🥱",
            "[gentle, breathy]少し休んでくださいね……😮‍💨🥱",
            "", 7, cfg, assets,
        )
        self.assertEqual(kw_tagged["text"], "[gentle, breathy]少し休んでくださいね……")
        # 若 tagged 剥完为空则兜底用剥完 emoji 的 plain
        kw_only_emoji = E5.request_kwargs("はい、指揮官。😊", "🥱", "", 7, cfg, assets)
        self.assertEqual(kw_only_emoji["text"], "はい、指揮官。")

    def test_assets_other_ship_uses_refs_without_lora(self):
        with tempfile.TemporaryDirectory() as d:
            lora = os.path.join(d, "lora")
            os.makedirs(lora)
            emb = os.path.join(d, "emb.safetensors")
            with open(emb, "wb") as f:
                f.write(b"x")
            cfg = dict(E5.config({}), lora=lora, embed=emb)
            other = E5.resolve_assets("taihou", cfg, ["t1.wav", "t2.wav"])
            self.assertEqual(other, {"lora": None, "embed": None, "refs": ["t1.wav", "t2.wav"]})
            albion = E5.resolve_assets("albion", cfg, ["a.wav"])
            self.assertEqual(albion, {"lora": lora, "embed": emb, "refs": []})

    def test_assets_albion_missing_embed_falls_back_to_refs(self):
        with tempfile.TemporaryDirectory() as d:
            cfg = dict(E5.config({}), lora=os.path.join(d, "nope"),
                       embed=os.path.join(d, "nope.safetensors"))
            got = E5.resolve_assets("albion", cfg, ["a.wav"], warn=lambda *_: None)
            self.assertEqual(got, {"lora": None, "embed": None, "refs": ["a.wav"]})


class EngineV5ImportOrderTest(unittest.TestCase):
    """「先 token_count、后 _load」不许误报；别的版本的包仍然报错（2026-12-17）。

    `token_count()` 自己会先导入 v5 的 `irodori_tts`，原实现 `_load()` 看到 `sys.modules`
    里有它就报「已经按别的版本导入过」——先数 token 再加载必炸（生产预热先跑所以碰不到）。
    """

    def setUp(self):
        self._old = sys.modules.get("irodori_tts")

    def tearDown(self):
        if self._old is None:
            sys.modules.pop("irodori_tts", None)
        else:
            sys.modules["irodori_tts"] = self._old

    @staticmethod
    def _fake_pkg(where_dir):
        sys.modules["irodori_tts"] = SimpleNamespace(
            __file__=os.path.join(where_dir, "irodori_tts", "__init__.py"))

    def test_already_imported_from_v5_is_fine(self):
        with tempfile.TemporaryDirectory() as d:
            self._fake_pkg(d)
            eng = E5.Engine(environ={"ALBION_IRODORI_V5": d})
            root = os.path.abspath(d)
            try:
                eng._ensure_path()          # `_load()` 的第一步；先 token 后加载就走这里
                self.assertEqual(os.path.normcase(sys.path[0]), os.path.normcase(root))
                self.assertIsNone(E5._check_import_root(root))
            finally:
                if root in sys.path:
                    sys.path.remove(root)

    def test_imported_from_other_version_still_raises(self):
        with tempfile.TemporaryDirectory() as d, tempfile.TemporaryDirectory() as other:
            self._fake_pkg(other)
            eng = E5.Engine(environ={"ALBION_IRODORI_V5": d})
            root = os.path.abspath(d)
            try:
                with self.assertRaises(RuntimeError) as cm:
                    eng._ensure_path()
                self.assertIn("别的版本", str(cm.exception))
            finally:
                if root in sys.path:
                    sys.path.remove(root)


class TextTaggedChainTest(unittest.TestCase):
    """9881 → 9885 → 9889 的 text_tagged 透传，以及 v4.1 的字段逐字节不变。"""

    def _prepare(self, tags_on):
        with mock.patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1" if tags_on else "0"}):
            svc = B2.PrepareService(None)
            req = B2.PrepareRequest("s", 1, "u1", "albion", (0, 5), "你好。")
            emo = {"voice_tags": [{"tag": "[calm, composed]", "pos": 0, "kind": "tone"}],
                   "arousal": 0.3}
            res = svc._ready(req, ["はい、指揮官。"], 0.0, True, [emo])
        return [dict(s) for s in res.ja_segments]

    def test_tags_off_has_no_text_tagged(self):
        seg = self._prepare(False)[0]
        self.assertEqual(seg["text"], "はい、指揮官。")
        self.assertNotIn("text_tagged", seg, "开关关着时字段集与改动前逐字节相同")
        self.assertTrue(set(seg) <= {"sub_index", "text", "emotion", "voice_caption",
                                     "intimate", "voice_caption_free"})

    def test_tags_on_bridge_writes_text_tagged(self):
        seg = self._prepare(True)[0]
        self.assertEqual(seg["text_tagged"], "[calm, composed]はい、指揮官。")
        self.assertEqual(seg["text"], "はい、指揮官。", "text 本身不许带标签（日志/字幕用）")

    def test_ja_direct_sound_fallback_and_translated_intimate_keep_no_tags(self):
        # 日语直通（translated=False / 没带情绪）：非亲密句只补声音兜底（はぁ→叹气），不加语气标签
        with mock.patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "0"}):
            svc = B2.PrepareService(None)
            req = B2.PrepareRequest("s", 1, "u1", "albion", (0, 5), "哈啊……")
            seg = dict(svc._ready(req, ["はぁ……"], 0.0, False, None).ja_segments[0])
        self.assertEqual(seg["text_tagged"], "[soft sigh]はぁ……")
        # 直通但没有笑声/叹气拟声 ⇒ 不挂 text_tagged
        with mock.patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1", "ALBION_VOICE_CAPTION": "0"}):
            svc = B2.PrepareService(None)
            req = B2.PrepareRequest("s", 1, "u1", "albion", (0, 5), "はい、そうです。")
            seg = dict(svc._ready(req, ["はい、そうです。"], 0.0, False, None).ja_segments[0])
        self.assertNotIn("text_tagged", seg)
        # 真翻译过的亲密段：桥把 voice_tags 丢掉（vtags=None），不写 text_tagged
        with mock.patch.dict(os.environ, {"ALBION_VOICE_TAGS": "1"}):
            svc = B2.PrepareService(None)
            req = B2.PrepareRequest("s", 1, "u1", "albion", (0, 5), "啊……")
            emo = {"voice_tags": [{"tag": "[shy, hesitant]", "pos": 0, "kind": "tone"}]}
            seg = dict(svc._ready(req, ["はぁ……"], 0.0, True, [emo]).ja_segments[0])
            seg["intimate"] = True
            seg = B2._split_ja_segments([{"sub_index": 0, "text": "はぁ……", "intimate": True,
                                          "emotion": emo}])[0]
        self.assertNotIn("text_tagged", seg)

    def test_v5_strips_emoji_and_never_appends_while_v41_still_appends(self):
        # 类似 I03：v4.1 会给她自己犯困的句子补 🥱，且译文自带不受控 emoji 😊
        # （74b 起「看累了/見疲れたら」这类劝对方休息的不再配 🥱，例句换成她自己犯困）
        zh = "好困啊……我先稍微休息一下吧……"
        ja = "眠くて……少し休みますね……😊"
        emo = {"arousal": 0.3, "intensity": 0.3, "valence": 0.1, "phonation": "soft",
               "voice_tags": [{"tag": "[gentle, breathy]", "pos": 0, "kind": "tone"}]}

        with mock.patch.dict(os.environ, {"ALBION_TTS_ENGINE": "v5", "ALBION_VOICE_TAGS": "1",
                                          "ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "1"}):
            svc5 = B2.PrepareService(None)
            req5 = B2.PrepareRequest("s_v5", 1, "u1", "albion", (0, len(zh)), zh, raw_text=zh)
            seg5 = dict(svc5._ready(req5, [ja], 0.0, True, [dict(emo)]).ja_segments[0])
        self.assertEqual(seg5["text"], "眠くて……少し休みますね……")
        self.assertNotIn("🥱", seg5["text"])
        self.assertNotIn("😊", seg5["text"])
        self.assertIn("text_tagged", seg5)
        self.assertNotIn("🥱", seg5["text_tagged"])
        self.assertNotIn("😊", seg5["text_tagged"])

        with mock.patch.dict(os.environ, {"ALBION_TTS_ENGINE": "v4", "ALBION_VOICE_TAGS": "0",
                                          "ALBION_VOICE_CAPTION": "1", "ALBION_VOICE_EMOJI": "1"}):
            svc4 = B2.PrepareService(None)
            req4 = B2.PrepareRequest("s_v4", 1, "u1", "albion", (0, len(zh)), zh, raw_text=zh)
            seg4 = dict(svc4._ready(req4, [ja], 0.0, True, [dict(emo)]).ja_segments[0])
        self.assertTrue(seg4["text"].endswith("🥱"), seg4["text"])
        self.assertNotIn("😊", seg4["text"])

    def test_v41_unit_fields_are_byte_identical_without_tags(self):
        seg = self._prepare(False)[0]
        cap, cfg = SP.FAMILIES["neutral"]
        unit_body = {"unit_id": "u1:0", "sub_index": 0, "text": seg["text"],
                     "family": "neutral", "caption": cap, "cfg": cfg, "scene_id": 1}
        if seg.get("emotion") is not None:
            unit_body["emotion"] = seg["emotion"]
        self.assertEqual(set(unit_body), {"unit_id", "sub_index", "text", "family",
                                          "caption", "cfg", "scene_id", "emotion"})
        self.assertNotIn("text_tagged", unit_body)
        self.assertEqual(RQ._check_unit(unit_body, 0), None)

    def test_queue_check_unit_accepts_text_tagged_str_and_rejects_other(self):
        cap, cfg = SP.FAMILIES["neutral"]
        u = {"unit_id": "u", "text": "はい。", "caption": cap, "cfg": cfg, "family": "neutral"}
        self.assertIsNone(RQ._check_unit(dict(u, text_tagged="[calm, composed]はい。"), 0))
        self.assertIn("text_tagged", RQ._check_unit(dict(u, text_tagged=123), 0))

    def test_run_infer_synth_passes_tagged_alongside_plain_text(self):
        seen = {}

        def fake(text, caption, cfg, out_wav, ship, seed=None, min_seconds=None,
                 duration_report=None, text_tagged=None):
            seen.update(text=text, text_tagged=text_tagged)
            import soundfile as sf
            sf.write(out_wav, silence(0.1), SR)

        with tempfile.TemporaryDirectory() as d:
            RQ.run_infer_synth(unit(text_tagged="[calm, composed]はい、そうですね。"),
                               os.path.join(d, "o.wav"), fake, "albion")
        self.assertEqual(seen["text"], "はい、そうですね。", "念的正文仍是 text")
        self.assertEqual(seen["text_tagged"], "[calm, composed]はい、そうですね。")

    def test_run_infer_synth_without_tags_keeps_old_call(self):
        seen = {}

        def fake(text, caption, cfg, out_wav, ship, seed=None, min_seconds=None,
                 duration_report=None, text_tagged="__missing__"):
            seen["text_tagged"] = text_tagged
            import soundfile as sf
            sf.write(out_wav, silence(0.1), SR)

        with tempfile.TemporaryDirectory() as d:
            RQ.run_infer_synth(unit(), os.path.join(d, "o.wav"), fake, "albion")
        self.assertEqual(seen["text_tagged"], "__missing__", "没标签就不传 text_tagged")


def _sse_render(wav):
    import base64
    chunk = json.dumps({"audio_base64": base64.b64encode(wav).decode()})
    return "event: audio_chunk\ndata: %s\n\nevent: done\ndata: {}\n\n" % chunk


def _wav_bytes(samples=800, sr=16000):
    import io
    import wave
    out = io.BytesIO()
    with wave.open(out, "wb") as w:
        w.setnchannels(1)
        w.setsampwidth(2)
        w.setframerate(sr)
        w.writeframes(b"\x00\x00" * samples)
    return out.getvalue()


class StreamGatewayPassThroughTest(unittest.IsolatedAsyncioTestCase):
    """9885：渲染请求带不带 text_tagged，字幕/显示仍用 text。"""

    TEXT = "指挥官，今天也辛苦了。"

    async def asyncSetUp(self):
        self.bodies = []

        def handler(req):
            if str(req.url).endswith("/v2/render"):
                self.bodies.append(json.loads(req.content.decode("utf-8")))
                return httpx.Response(
                    200, text=_sse_render(_wav_bytes()),
                    headers={"content-type": "text/event-stream"})
            return httpx.Response(200, json={"zh": "好的。"})

        self.co = SS.Coordinator(SS.Config(caption_zh=0))
        self.co._client = httpx.AsyncClient(transport=httpx.MockTransport(handler))
        self.sess = SS.Session(self.co.cfg, "s", 1, "albion", "wav")
        st, units = _make_units(self.TEXT)
        self.sess.text = st
        self.sess.text.text = self.TEXT
        self.unit = units[0]
        self.co.plan = mock.AsyncMock(return_value=(
            {"family": "neutral", "caption": "自然な声で", "cfg": 3.0, "scene_id": 1,
             "plan_version": 4}, None, False))
        self.co.open_render = mock.AsyncMock(return_value=("rs", 1))
        self.co._wait_credit = mock.AsyncMock(return_value=0)

    async def asyncTearDown(self):
        tasks = list(self.sess.captions.values()) + list(self.sess.caption_senders.values())
        for t in tasks:
            t.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        await self.co.aclose()

    async def test_text_tagged_reaches_render_body(self):
        loop = asyncio.get_running_loop()
        await self.co.render_unit(
            self.sess, self.unit,
            [(0, "指揮官、今日もお疲れさまでした。", None, None, False,
              "[calm, composed]指揮官、今日もお疲れさまでした。")],
            loop.time() + 30)
        u = self.bodies[-1]["units"][0]
        self.assertEqual(u["text"], "指揮官、今日もお疲れさまでした。")
        self.assertEqual(u["text_tagged"],
                         "[calm, composed]指揮官、今日もお疲れさまでした。")

    async def test_without_text_tagged_body_has_no_field(self):
        loop = asyncio.get_running_loop()
        await self.co.render_unit(
            self.sess, self.unit,
            [(0, "指揮官、今日もお疲れさまでした。", None, None, False)],
            loop.time() + 30)
        u = self.bodies[-1]["units"][0]
        self.assertNotIn("text_tagged", u, "v4.1 的请求字段集与改动前逐字节相同")

    async def test_pipeline_reads_text_tagged_from_prepare(self):
        """`_pipeline` 把桥给的 text_tagged 收进来并传到 /v2/render。"""
        self.co.prepare = mock.AsyncMock(return_value={
            "status": "ready", "translated": True, "ja_segments": [{
                "sub_index": 0, "text": "はい。", "text_tagged": "[calm, composed]はい。"}]})
        self.co._prefetch_next = mock.Mock()
        loop = asyncio.get_running_loop()
        self.co._T0[self.unit.unit_id] = loop.time()
        await self.co._pipeline(self.sess, self.unit)
        u = self.bodies[-1]["units"][0]
        self.assertEqual(u["text"], "はい。")
        self.assertEqual(u["text_tagged"], "[calm, composed]はい。")


def _make_units(text):
    """切出单元（与 test_ja_caption.unit_of 同一套 SessionText）。"""
    st = SS.ST.SessionText("s")
    units = []
    for ch in text:
        units += st.feed(ch, 0.0)
    units += st.finish(1.0)
    return st, units


class StreamEngineConfigTest(unittest.TestCase):
    def test_v5_keeps_irodori_route_without_warning(self):
        with mock.patch.dict(os.environ, {"ALBION_TTS_ENGINE": "v5"}):
            self.assertEqual(SS.Config().engine, "irodori")
        with mock.patch.dict(os.environ, {"ALBION_TTS_ENGINE": "v4"}):
            self.assertEqual(SS.Config().engine, "irodori")
        with mock.patch.dict(os.environ, {"ALBION_TTS_ENGINE": "gsv"}):
            self.assertEqual(SS.Config().engine, "gsv")


class SegMaxTest(unittest.TestCase):
    def test_default_v4_is_60_v5_is_120(self):
        with mock.patch.dict(os.environ, {"ALBION_TTS_ENGINE": "v4"}, clear=False):
            os.environ.pop("ALBION_JA_SEG_MAX", None)
            self.assertEqual(B2.ja_seg_max(), 60)
        for val in ("v5", "irodori", ""):
            with mock.patch.dict(os.environ, {"ALBION_TTS_ENGINE": val}, clear=False):
                os.environ.pop("ALBION_JA_SEG_MAX", None)
                self.assertEqual(B2.ja_seg_max(), 120, val)

    def test_env_override_wins_for_both_engines(self):
        for engine in ("v4", "v5"):
            env = {"ALBION_TTS_ENGINE": engine, "ALBION_JA_SEG_MAX": "80"}
            self.assertEqual(B2.ja_seg_max(env), 80, engine)
        self.assertEqual(B2.ja_seg_max({"ALBION_TTS_ENGINE": "v5", "ALBION_JA_SEG_MAX": "x"}),
                         120, "非法覆盖值按引擎默认")

    def test_120_limit_keeps_100_chars_in_one_piece(self):
        text = "あ" * 50 + "。" + "い" * 50 + "。"
        self.assertEqual(len(B2._ja_split_text(text, limit=120)), 1)
        self.assertEqual(len(B2._ja_split_text(text, limit=60)), 2)
        segs = [{"sub_index": 0, "text": text}]
        self.assertEqual(len(B2._split_ja_segments(segs, limit=120)), 1)
        self.assertEqual(len(B2._split_ja_segments(segs, limit=60)), 2)


class TailResidueTest(unittest.TestCase):
    def test_short_burst_after_silence_is_trimmed(self):
        w = wave(tone(dur_s=1.0), silence(0.6), tone(amp=0.1, dur_s=0.12))
        out, info = RQ._trim_tail_residue(w, SR)
        self.assertAlmostEqual(info["cut_s"], 0.12, places=2)
        self.assertGreaterEqual(info["peak_db"], -40.0)
        self.assertAlmostEqual(len(out) / SR, 1.60, delta=0.02)
        self.assertLess(abs(out[-1]), 0.01, "裁点要淡出，不能留台阶")

    def test_normal_sentence_ending_is_untouched(self):
        w = wave(tone(dur_s=1.0), silence(0.5))
        out, info = RQ._trim_tail_residue(w, SR)
        self.assertEqual(info["cut_s"], 0.0)
        self.assertTrue(np.array_equal(out, w))

    def test_long_soft_sigh_is_not_trimmed(self):
        """轻叹气有 0.45s（≥0.3s）—— 是一口气，不是残声。"""
        w = wave(tone(dur_s=1.0), silence(0.5), tone(amp=0.2, dur_s=0.45))
        out, info = RQ._trim_tail_residue(w, SR)
        self.assertEqual(info["cut_s"], 0.0)
        self.assertTrue(np.array_equal(out, w))

    def test_quiet_sigh_below_minus_40_dbfs_is_not_trimmed(self):
        """小声叹气峰值低于 -40 dBFS：末尾不算「还在出声」。"""
        w = wave(tone(dur_s=1.0), silence(0.5), tone(amp=0.005, dur_s=0.12))
        out, info = RQ._trim_tail_residue(w, SR)
        self.assertEqual(info["cut_s"], 0.0)
        self.assertTrue(np.array_equal(out, w))

    def test_continuous_short_speech_is_not_trimmed(self):
        """前面没有 ≥0.4s 静音（连续说话，哪怕总共很短）：不裁。"""
        w = wave(tone(dur_s=0.2))
        out, info = RQ._trim_tail_residue(w, SR)
        self.assertEqual(info["cut_s"], 0.0)
        self.assertTrue(np.array_equal(out, w))
        w2 = wave(tone(dur_s=0.2), silence(0.2), tone(amp=0.1, dur_s=0.12))
        out2, info2 = RQ._trim_tail_residue(w2, SR)
        self.assertEqual(info2["cut_s"], 0.0, "静音只有 0.2s < 0.4s")

    def test_render_one_applies_trim_for_both_engines(self):
        raw = wave(tone(dur_s=1.0), silence(0.6), tone(amp=0.1, dur_s=0.12))

        def synth(u, out_wav):
            return SR, raw

        q = RQ.RenderQueue(synth=synth, encode=lambda *a: b"wav")
        sid, gen = q.open("taihou")
        res = q._render_one(SimpleNamespace(unit=unit(voice="taihou"), session_id=sid,
                                            generation=gen))
        self.assertAlmostEqual(len(res["wave"]) / SR, 1.60, delta=0.02)
        self.assertAlmostEqual(res["quality"][0]["tail_cut_s"], 0.12, places=2)
        self.assertEqual(res["picked"], 1)


class SegmentDriftTest(unittest.TestCase):
    """v5 的分段男声漂移（MALE_GUARD_MODE="segment"）。"""

    def test_segment_mode_catches_short_male_tail(self):
        w = wave(tone(320.0, 2.0), silence(0.5), tone(180.0, 0.8), silence(0.5))
        whole = RQ._quality(SR, w, "albion", mode="whole")
        seg = RQ._quality(SR, w, "albion", mode="segment")
        self.assertFalse(whole["male"], "整句中位被 2.0s 的 320Hz 拉回正常区（v4.1 判不出的那种）")
        self.assertTrue(seg["male"], "后半段 180Hz 要被抓出来")
        self.assertIn("1/2段<260Hz", seg["drift"])

    def test_short_intimate_breathy_segment_uses_210hz_threshold(self):
        """2026-12-17：≤3 字亲密气声段（「はぁ……」）分段口径也降到 210Hz；普通段仍 260Hz。"""
        w = wave(tone(252.0, 1.0), silence(0.5))
        seg = RQ._quality(SR, w, "albion", mode="segment", text="はぁ……", family="intimate")
        self.assertFalse(seg["male"], "252Hz 短气声段不算漂移")
        self.assertIn("0/1段<210Hz", seg["drift"])
        normal = RQ._quality(SR, w, "albion", mode="segment", text="はい、そうですね。",
                             family="intimate")
        self.assertTrue(normal["male"], "字数 >3 的普通亲密段仍按 260Hz 判")
        self.assertIn("1/1段<260Hz", normal["drift"])

    def test_segment_mode_clean_voice_is_not_drift(self):
        w = wave(tone(320.0, 1.0), silence(0.5), tone(300.0, 0.8), silence(0.5))
        seg = RQ._quality(SR, w, "albion", mode="segment")
        self.assertFalse(seg["male"])
        self.assertIn("0/2段<260Hz", seg["drift"])

    def test_short_segment_is_skipped(self):
        w = wave(tone(320.0, 1.0), silence(0.5), tone(180.0, 0.3), silence(0.5))
        seg = RQ._quality(SR, w, "albion", mode="segment")
        self.assertFalse(seg["male"], "短于 0.5s 的段不判 F0")
        self.assertEqual(seg["drift"], "0/1段<260Hz")

    def test_breathy_noise_segment_is_skipped(self):
        rng = np.random.default_rng(0)
        noise = (0.03 * rng.standard_normal(int(0.8 * SR))).astype("float32")
        w = wave(tone(320.0, 1.0), silence(0.5), noise, silence(0.5))
        seg = RQ._quality(SR, w, "albion", mode="segment")
        self.assertFalse(seg["male"], "有声比例 <0.15 的气声段不判")
        self.assertEqual(seg["drift"], "0/1段<260Hz")

    def test_other_ship_still_skipped_in_segment_mode(self):
        w = wave(tone(180.0, 1.0), silence(0.5))
        seg = RQ._quality(SR, w, "taihou", mode="segment")
        self.assertFalse(seg["male"], "男声判据只对 albion 生效")
        self.assertNotIn("drift", seg, "别的船连漂移诊断都不记（v4.1 同口径）")

    def test_whole_mode_log_has_no_drift_field(self):
        w = wave(tone(320.0, 1.0), silence(0.5))
        whole = RQ._quality(SR, w, "albion", mode="whole")
        self.assertNotIn("drift", whole, "v4.1 日志字段不变")

    def test_render_one_rerenders_on_segment_drift_when_mode_is_segment(self):
        drift = wave(tone(320.0, 2.0), silence(0.5), tone(180.0, 0.8), silence(0.5))
        clean = wave(tone(320.0, 2.0), silence(0.5), tone(300.0, 0.8), silence(0.5))
        waves = [drift, clean]
        calls = []

        def synth(u, out_wav):
            calls.append(dict(u))
            return SR, waves[min(len(calls) - 1, len(waves) - 1)]

        old = RQ.MALE_GUARD_MODE
        RQ.MALE_GUARD_MODE = "segment"
        try:
            q = RQ.RenderQueue(synth=synth, encode=lambda *a: b"wav")
            sid, gen = q.open("albion")
            res = q._render_one(SimpleNamespace(unit=unit(), session_id=sid, generation=gen))
        finally:
            RQ.MALE_GUARD_MODE = old
        self.assertEqual(len(calls), 2, "分段漂移 ⇒ 换 seed 重渲一次")
        self.assertEqual(res["rerender"], "male")
        self.assertEqual(res["picked"], 2)
        note = RQ._quality_note(SimpleNamespace(unit=unit()), res)
        self.assertIn("drift=", note)

    def test_split_by_silence_finds_both_segments(self):
        w = wave(tone(320.0, 1.0), silence(0.5), tone(180.0, 1.0), silence(0.5))
        spans = RQ._split_by_silence(w, SR)
        self.assertEqual(len(spans), 2)
        self.assertAlmostEqual(spans[0][0], 0.0, delta=0.03)
        self.assertAlmostEqual(spans[0][1], 1.0, delta=0.03)
        self.assertAlmostEqual(spans[1][0], 1.5, delta=0.03)
        self.assertAlmostEqual(spans[1][1], 2.5, delta=0.03)


if __name__ == "__main__":
    unittest.main()
