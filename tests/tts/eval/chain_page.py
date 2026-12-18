# -*- coding: utf-8 -*-
"""70 · 真实链路（9885→9881→9889）v4.1 vs v5 盲听页生成器（2026-12-17）。

来源：12-17 那次盲听页 `tests/output/listen-chain-20261217/index.html` 由一次性脚本
`_tmp/build_page70.py`（未入 Git）生成，本文件是它**加上 -84 dBFS 噪声底**后的入库版
（`tests/output` 产物不入 Git；旧页面不重生成）。

为什么要噪声底（12-17 D07 误报「截尾」）：`gap_shaper` 在每段末尾拼了精确数字零，主力机
扬声器 APO 遇全零会砍掉末 ~60 ms；生产壳 `shell/packages/stage-ui/src/libs/speech/
streaming-playback.ts` 在播放期间用 Web Audio 垫一层 -84 dBFS 噪声（1 s 均匀噪声循环，
播放时起、停播/结束后 0.25 s 停），盲听页裸 `<audio>` 原来没有 ⇒ 听起来像截尾。
这里按同口径补上（只垫在页面播放期间，不碰 WAV 文件）。
"""
import datetime
import hashlib
import html
import json
import pathlib
import random
import re
import shutil
import sys

ROOT = pathlib.Path(__file__).resolve().parents[3]
OUT = ROOT / "tests" / "output" / "tts-v5-chain-20261217"
PAGE = ROOT / "tests" / "output" / "listen-chain-20261217"
SEL = OUT / "selection.json"
SEED = 20261217
FORBIDDEN = ("v4", "v5", "irodori", "old", "new", "v41", "baseline")

# 口径照 `streaming-playback.ts`（NOISE_BED_DBFS / NOISE_BED_HOLD）：播放时在 destination 上
# 垫一层 -84 dBFS 均匀噪声（RMS = peak/√3），停播/结束后 0.25 s 停，不挡浏览器静默时挂起声卡。
NOISE_BED_JS = """
// 句尾噪声底（口径同生产壳 shell/.../streaming-playback.ts）：-84 dBFS 均匀噪声，1 s 循环；
// 播放时起，停播/结束后 0.25s 停。避免裸 WAV 句尾精确数字零被扬声器 APO 砍掉末 ~60ms。
let _nctx = null, _nbed = null, _nstop = null;
function noiseCtx() {
  const AC = window.AudioContext || window.webkitAudioContext;
  if (!AC) return null;
  if (!_nctx) _nctx = new AC();
  if (_nctx.state === 'suspended' && _nctx.resume) _nctx.resume().catch(function () {});
  return _nctx;
}
function noiseBuffer(ctx) {
  const buf = ctx.createBuffer(1, ctx.sampleRate, ctx.sampleRate);   // 1s，循环播放
  const data = buf.getChannelData(0);
  const peak = Math.pow(10, -84 / 20) * Math.sqrt(3);                // 均匀分布：RMS = peak/√3
  for (let i = 0; i < data.length; i++) data[i] = (Math.random() * 2 - 1) * peak;
  return buf;
}
function startNoiseBed() {
  const ctx = noiseCtx();
  if (!ctx) return;
  if (_nstop) { clearTimeout(_nstop); _nstop = null; }
  if (_nbed) return;                                                 // 已在垫着就不重起
  try {
    const bed = ctx.createBufferSource();
    bed.buffer = noiseBuffer(ctx);
    bed.loop = true;
    bed.connect(ctx.destination);
    bed.start(0);
    _nbed = bed;
  } catch (e) { _nbed = null; }
}
function stopNoiseBed() {
  if (_nstop) { clearTimeout(_nstop); _nstop = null; }
  _nstop = setTimeout(function () {                                   // 停播/结束后 0.25s 停
    _nstop = null;
    const bed = _nbed; _nbed = null;
    if (!bed) return;
    try { bed.stop(0); } catch (e) {}
    try { bed.disconnect(); } catch (e) {}
  }, 250);
}
document.addEventListener('play', startNoiseBed, true);
document.addEventListener('pause', stopNoiseBed, true);
document.addEventListener('ended', stopNoiseBed, true);
document.addEventListener('error', stopNoiseBed, true);
"""


def esc(s):
    return html.escape(str(s or ""))


def context_line(item):
    if item["kind"] == "daily" and item["selection"].get("slot") == "cry_placeholder":
        return "情境：%s" % esc(item.get("emotion") or "")
    emo = item.get("emotion") or ""
    face = item.get("face")
    if item["kind"] == "intimate":
        return "情境：亲密 · %s%s" % (esc(emo), (" / " + esc(face)) if face else "")
    return "情境：%s%s" % (esc(emo), (" / " + esc(face)) if face else "")


CSS = ("body{font:16px/1.6 system-ui,'Microsoft YaHei',sans-serif;max-width:760px;margin:28px auto;"
       "padding:0 16px;color:#222;background:#fbfbfb}h1{font-size:20px}h2{font-size:17px;margin:26px 0 10px;color:#333}"
       "fieldset{border:1px solid #ddd;border-radius:8px;margin:0 0 18px;padding:12px 16px;background:#fff}"
       "legend{font-weight:600;padding:0 6px}.scene{color:#555;margin:2px 0 8px}.zh{margin:2px 0 12px;white-space:pre-wrap}"
       ".clip{display:flex;gap:10px;align-items:center;margin:6px 0}audio{flex:1;min-width:0}"
       ".opts{display:flex;gap:16px;flex-wrap:wrap;margin-top:8px}.opts b{min-width:180px}label{cursor:pointer;padding:4px 0}"
       ".note{margin-top:8px}.note input{width:100%;box-sizing:border-box;padding:6px 8px;border:1px solid #ddd;"
       "border-radius:6px;font:14px system-ui}#out{font:600 15px ui-monospace,monospace;user-select:all;"
       "overflow-wrap:anywhere;background:#fff;border:1px dashed #bbb;padding:10px;border-radius:6px;min-height:44px;margin:6px 0}"
       "#copy{padding:6px 14px;border:1px solid #bbb;border-radius:6px;background:#fff;cursor:pointer;font:14px system-ui}")

PAGE_JS = """
const TOK = {A:"A", B:"B", X:"听不出差别"};
const QS = %s;
const f = document.getElementById('f'), out = document.getElementById('out');
function pad(n){ return String(n).padStart(2, '0'); }
function val(name){ const el = f.elements[name]; return el ? (el.value || '') : ''; }
function refresh(){
  const parts = [], notes = [];
  for (const q of QS) {
    const v = val('q' + pad(q.q));
    parts.push(q.id + '=' + (v ? TOK[v] : '_'));
    const nt = val('note' + pad(q.q)).trim();
    if (nt) notes.push(q.id + ':' + nt);
  }
  out.textContent = parts.join(' | ') + (notes.length ? ' | 备注 ' + notes.join(' ') : '');
}
f.addEventListener('change', refresh);
f.addEventListener('input', refresh);
f.addEventListener('play', e => {
  f.querySelectorAll('audio').forEach(a => { if (a !== e.target) a.pause(); });
}, true);
const btn = document.getElementById('copy');
if (btn) btn.addEventListener('click', () => {
  const text = out.textContent;
  const done = () => { btn.textContent = '已复制'; setTimeout(() => { btn.textContent = '复制'; }, 1200); };
  const fallback = () => {
    const ta = document.createElement('textarea'); ta.value = text;
    document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); done(); } catch (e) {}
    document.body.removeChild(ta);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, fallback);
  } else { fallback(); }
});
refresh();
"""


def page_js(questions):
    """页面脚本：题目输出逻辑 + 句尾噪声底（`NOISE_BED_JS`）。"""
    qs = [{"q": x["q"], "id": x["id"]} for x in questions]
    return (PAGE_JS % json.dumps(qs, ensure_ascii=False)) + NOISE_BED_JS


_SCRIPT_RE = re.compile(r"<script\b[\s\S]*?</script>", re.I)
_STYLE_RE = re.compile(r"<style\b[\s\S]*?</style>", re.I)
_TAG_RE = re.compile(r"<[^>]+>")
_FORBIDDEN_RE = {w: re.compile(r"(?<![a-z0-9])%s(?![a-z0-9])" % re.escape(w)) for w in FORBIDDEN}


def visible_text(page_html):
    """用户看得见的文字（小写）：去掉 `<script>…</script>` / `<style>…</style>` 再剥标签。

    整页源码会把自带 `NOISE_BED_JS` 里的 JS 关键字 `new`（`new AC()`）误报成版本泄露，
    所以泄露检查只看用户能看到的文字（2026-12-18，#77）。
    """
    t = _SCRIPT_RE.sub(" ", page_html or "")
    t = _STYLE_RE.sub(" ", t)
    return _TAG_RE.sub(" ", t).lower()


def leak_check(page_html, page_dir=None):
    """盲听页泄露检查：只扫用户看得见的文字 + 页面目录文件名（不扫脚本源码）。返回命中列表。"""
    bad = []
    vis = visible_text(page_html)
    for w in FORBIDDEN:
        if _FORBIDDEN_RE[w].search(vis):
            bad.append("visible word " + w)
    if page_dir is not None:
        for p in pathlib.Path(page_dir).iterdir():
            for w in FORBIDDEN:
                if _FORBIDDEN_RE[w].search(p.name.lower()):
                    bad.append("filename word %s: %s" % (w, p.name))
    return bad


def main():
    sel = json.loads(SEL.read_text(encoding="utf-8"))
    items = list(sel["daily"]) + list(sel["intimate"])
    PAGE.mkdir(parents=True, exist_ok=True)
    # clear old wavs/index in page dir
    for p in PAGE.iterdir():
        if p.is_file():
            p.unlink()
    rng = random.Random(SEED)
    questions = []
    missing = []
    for qi, item in enumerate(items, 1):
        engines = ["v41", "v5"]
        rng.shuffle(engines)
        slots = {}
        qname = "q%02d" % qi
        for pos, eng in zip(("A", "B"), engines):
            src = OUT / "norm" / eng / (item["id"] + ".wav")
            dst = PAGE / ("%s_%s.wav" % (qname, pos))
            if src.is_file() and src.stat().st_size > 44:
                shutil.copyfile(src, dst)
            else:
                missing.append({"q": qi, "id": item["id"], "pos": pos, "engine": eng})
                # placeholder 0.5s silence so page still has a playable clip; logged in key
                import wave
                with wave.open(str(dst), "wb") as w:
                    w.setnchannels(1)
                    w.setsampwidth(2)
                    w.setframerate(44100)
                    w.writeframes(b"\x00\x00" * 22050)
            slots[pos] = {"engine": eng, "file": dst.name,
                          "missing": not (src.is_file() and src.stat().st_size > 44)}
        questions.append({"q": qi, "id": item["id"], "kind": item["kind"], "item": item,
                          "slots": slots})

    JS = page_js(questions)
    body = ["<h1>阿尔比恩 · 盲听 18 句</h1>",
            "<p>每题听 A、B 两条，选「哪条更像她在这个情境里说的话」，也可选「听不出差别」并写备注。做完把最后那行复制发回。</p>",
            '<form id="f">']
    cur_kind = None
    for x in questions:
        if x["kind"] != cur_kind:
            cur_kind = x["kind"]
            if cur_kind == "daily":
                body.append("<h2>第一部分 · 日常 12 句</h2>")
            else:
                body.append("<h2>第二部分 · 亲密 6 句</h2>")
        item = x["item"]
        qn = x["q"]
        clips = "".join('<div class="clip"><b>%s</b><audio controls preload="none" src="%s"></audio></div>'
                        % (pos, x["slots"][pos]["file"]) for pos in ("A", "B"))
        opts = ('<div class="opts"><b>哪条更像她在这个情境里说的话</b>'
                '<label><input type="radio" name="q%02d" value="A">A</label>'
                '<label><input type="radio" name="q%02d" value="B">B</label>'
                '<label><input type="radio" name="q%02d" value="X">听不出差别</label></div>' % (qn, qn, qn))
        body.append('<fieldset><legend>%d</legend><p class="scene">%s</p><p class="zh">%s</p>%s%s'
                    '<div class="note"><span>备注</span><input type="text" name="note%02d"></div></fieldset>'
                    % (qn, context_line(item), esc(item["text"]), clips, opts, qn))
    body.append('<p>做完把这行发回聊天里：</p><p id="out"></p><button type="button" id="copy">复制</button></form>')
    body.append("<script>%s</script>" % JS)
    page_html = ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
                 "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
                 "<title>阿尔比恩 盲听 18 句</title><style>%s</style></head><body>\n" % CSS
                 + "\n".join(body) + "\n</body></html>\n")
    (PAGE / "index.html").write_text(page_html, encoding="utf-8")
    # listen_key outside page dir
    key = {
        "note": "70 v4.1 vs v5 全链路盲听答案；排列种子 20261217；不在页面目录里",
        "shuffle_seed": SEED,
        "selection_sha256": hashlib.sha256(SEL.read_bytes()).hexdigest(),
        "questions": [{
            "q": x["q"], "id": x["id"], "kind": x["kind"],
            "A": {"engine": "v4.1" if x["slots"]["A"]["engine"] == "v41" else "v5",
                  "file": x["slots"]["A"]["file"], "missing": x["slots"]["A"]["missing"]},
            "B": {"engine": "v4.1" if x["slots"]["B"]["engine"] == "v41" else "v5",
                  "file": x["slots"]["B"]["file"], "missing": x["slots"]["B"]["missing"]},
        } for x in questions],
        "missing_audio": missing,
    }
    (OUT / "listen_key.json").write_text(json.dumps(key, ensure_ascii=False, indent=2), encoding="utf-8")
    # leak check：只扫可见文字 + 文件名（脚本里的 JS 关键字 new 不是版本泄露）
    bad = leak_check(page_html, page_dir=PAGE)
    summary = {"page": str(PAGE / "index.html"), "wavs": len(list(PAGE.glob("*.wav"))),
               "questions": len(questions), "missing": missing, "leak_bad": bad,
               "written_at": datetime.datetime.now().strftime("%Y-%m-%dT%H:%M:%S")}
    (OUT / "page_build.json").write_text(json.dumps(summary, ensure_ascii=False, indent=2), encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False)[:600])


if __name__ == "__main__":
    main()
