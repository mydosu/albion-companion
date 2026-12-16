# -*- coding: utf-8 -*-
"""67 收尾：v5 调参短盲听页（8 题 20 条，种子 47 定死）。

第一部分「情绪转得自不自然」：T01/T03/T05/T02 各 2 条 —— `text5`+`ja_tagged` 对
`text5`+`ja_tagged_graded`（问一条：哪条的情绪转得更自然）。
第二部分「轻声」：S01/S02/S03/S05 各 3 条 —— B0 / `text5` / `text5_simple`（问两条：
哪条咬字最清楚、哪条最像她在轻声说话）。

句子与种子看之前就定死，不看结果换。响度归一（含 S02 耳语走本组中位数）、写 wav、泄漏检查
全部复用 `v5_scene_ab.py`；答案写页面目录外的 `listen_key.json`。

    D:\\AI\\Wife\\ear\\.venv\\Scripts\\python.exe tests/tts/eval/v5_tune_page.py
    D:\\AI\\Wife\\ear\\.venv\\Scripts\\python.exe tests/tts/eval/v5_tune_page.py --selftest
"""
from __future__ import annotations

import argparse
import itertools
import json
import random
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
EVAL_DIR = HERE.parent
sys.path.insert(0, str(EVAL_DIR))
import v5_scene_ab as SS          # noqa: E402

OUT = Path(r"D:\AI\Wife\tests\output\tts-v5-tune-20261217")
PAGE = Path(r"D:\AI\Wife\tests\output\listen-tune-20261217")
KEY = OUT / "listen_key.json"
DATA = ROOT / "tests" / "tts" / "data" / "v5_tune_lines.json"
RENDER = OUT / "render.jsonl"
SEED = 47
SHUFFLE_SEED = 20261217
WHISPER = tuple("S02_%s" % p for p in "ABC")   # 耳语：响度按本组中位数，不按有声帧 RMS 拉平
EXTRA_LEAK_WORDS = ("text5", "graded", "simple", "b0", "dur", "ja_tagged", "ja_plain",
                    "style_en", "style_ja", "lora", "embed")

# 每一部分：句子、候选（组合 id + 用哪个文本字段）、问法
PARTS = [
    {"id": "T", "title": "情绪转得自不自然",
     "lines": ["T01", "T03", "T05", "T02"],
     "variants": [("text5", "ja_tagged"), ("text5_graded", "ja_tagged_graded")],
     "asks": [{"id": "about", "label": "自然", "text": "哪条的情绪转得更自然"}]},
    {"id": "S", "title": "轻声",
     "lines": ["S01", "S02", "S03", "S05"],
     "variants": [("B0", "ja_tagged"), ("text5", "ja_tagged"),
                  ("text5_simple", "ja_tagged_simple")],
     "asks": [{"id": "clear", "label": "咬字", "text": "哪条咬字最清楚"},
              {"id": "soft", "label": "轻声", "text": "哪条最像她在轻声说话"}]},
]


def load_lines() -> dict:
    return {l["id"]: l for l in json.loads(DATA.read_text(encoding="utf-8"))}


def wav_of(combo: str, line_id: str, seed: int = SEED) -> Path:
    return OUT / "wavs" / combo / ("%s_s%d.wav" % (line_id, seed))


def orders(n: int, k: int, seed: int) -> list[tuple]:
    """k 条音频在 A/B/C… 上的排列：固定随机种子，尽量均匀（同一部分内可复现）。"""
    perms = list(itertools.permutations(range(k)))
    random.Random(seed).shuffle(perms)
    return [perms[i % len(perms)] for i in range(n)]


def build_questions(lines: dict) -> list[dict]:
    """8 题：每题带候选 wav 路径、问法、排列（A/B/C… 顺序随机）。"""
    out = []
    q = 0
    for part in PARTS:
        ords = orders(len(part["lines"]), len(part["variants"]),
                      SHUFFLE_SEED + (0 if part["id"] == "T" else 1))
        for line_id, order in zip(part["lines"], ords):
            q += 1
            line = lines[line_id]
            slots = {}
            for pos, vi in zip(("A", "B", "C")[:len(part["variants"])], order):
                combo, field = part["variants"][vi]
                slots[pos] = {"combo": combo, "text_field": field,
                              "wav": str(wav_of(combo, line_id))}
            out.append({"q": q, "id": line_id, "part": part["id"], "title": part["title"],
                        "scene": line["scene"], "zh": line["zh"], "ja": line["ja_plain"],
                        "asks": part["asks"], "slots": slots})
    return out


def page_orders(questions: list[dict]) -> list[dict]:
    """核对每题排列在该部分内均匀（每版本落在各位置的次数最多差 1）。"""
    bad = []
    for part in PARTS:
        qs = [x for x in questions if x["part"] == part["id"]]
        vs = [x["slots"][pos]["combo"] + "/" + x["slots"][pos]["text_field"]
              for x in qs for pos in x["slots"]]
        cells = {}
        for x in qs:
            for pos, slot in x["slots"].items():
                cells.setdefault(slot["combo"], []).append(pos)
        for combo, poss in cells.items():
            counts = [poss.count(p) for p in ("A", "B", "C")[:len(part["variants"])]]
            if max(counts) - min(counts) > 1:
                bad.append("%s %s 位置分布不均：%s" % (part["id"], combo, counts))
    return bad


def _css() -> str:
    return ("body{font:16px/1.6 system-ui,'Microsoft YaHei',sans-serif;max-width:720px;"
            "margin:28px auto;padding:0 16px;color:#222;background:#fbfbfb}"
            "h1{font-size:20px}h2{font-size:17px;margin:26px 0 10px;color:#333}"
            "fieldset{border:1px solid #ddd;border-radius:8px;margin:0 0 18px;padding:12px 16px;"
            "background:#fff}legend{font-weight:600;padding:0 6px}"
            ".scene{color:#555;margin:2px 0 8px}.zh{margin:2px 0 4px}"
            ".ja{color:#333;margin:2px 0 12px}"
            ".clip{display:flex;gap:10px;align-items:center;margin:6px 0}"
            "audio{flex:1;min-width:0}.opts{display:flex;gap:16px;flex-wrap:wrap;margin-top:8px}"
            ".opts b{min-width:86px}label{cursor:pointer;padding:4px 0}"
            ".note{margin-top:8px}.note input{width:100%;box-sizing:border-box;padding:6px 8px;"
            "border:1px solid #ddd;border-radius:6px;font:14px system-ui}"
            "#out{font:600 16px ui-monospace,monospace;user-select:all;overflow-wrap:anywhere;"
            "background:#fff;border:1px dashed #bbb;padding:10px;border-radius:6px;"
            "min-height:44px;margin:6px 0}"
            "#copy{padding:6px 14px;border:1px solid #bbb;border-radius:6px;background:#fff;"
            "cursor:pointer;font:14px system-ui}")


def _js(questions: list[dict]) -> str:
    meta = [{"q": x["q"], "id": x["id"], "asks": x["asks"]} for x in questions]
    return """
const TOK = {A:"A", B:"B", C:"C", X:"听不出差别"};
const QS = %s;
const f = document.getElementById('f'), out = document.getElementById('out');
function pad(n){ return String(n).padStart(2, '0'); }
function val(name){
  const el = f.elements[name];
  return el ? (el.value || '') : '';
}
function refresh(){
  const parts = [], notes = [];
  for (const q of QS) {
    const bits = [];
    for (const a of q.asks) {
      const v = val('q' + pad(q.q) + '_' + a.id);
      bits.push(a.label + '=' + (v ? TOK[v] : '_'));
    }
    parts.push(q.id + ' ' + bits.join(' '));
    const nt = val('note' + pad(q.q)).trim();
    if (nt) notes.push(q.id + ':' + nt);
  }
  out.textContent = parts.join(' | ')
    + (notes.length ? ' | 备注 ' + notes.join(' ') : '');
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
    const ta = document.createElement('textarea');
    ta.value = text; document.body.appendChild(ta); ta.select();
    try { document.execCommand('copy'); done(); } catch (e) {}
    document.body.removeChild(ta);
  };
  if (navigator.clipboard && navigator.clipboard.writeText) {
    navigator.clipboard.writeText(text).then(done, fallback);
  } else { fallback(); }
});
refresh();
""" % json.dumps(meta, ensure_ascii=False)


def page_html(questions: list[dict], files: dict) -> str:
    """files = {(q, pos): 文件名}。"""
    head = ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>阿尔比恩 盲听 8 句</title><style>%s</style></head><body>\n" % _css())
    body = ["<h1>阿尔比恩 · 盲听 8 句</h1>", "<form id=\"f\">"]
    cur_part = None
    for x in questions:
        if x["part"] != cur_part:
            cur_part = x["part"]
            body.append("<h2>%s</h2>" % ("第一部分 · " if cur_part == "T" else "第二部分 · ")
                        + x["title"])
        pos_list = list(x["slots"].keys())
        clips = "".join(
            "<div class=\"clip\"><b>%s</b><audio controls preload=\"none\" src=\"%s\"></audio></div>"
            % (pos, files[(x["q"], pos)]) for pos in pos_list)
        opts = ""
        for a in x["asks"]:
            opts += ("<div class=\"opts\"><b>%s</b>" % a["text"]
                     + "".join(
                         "<label><input type=\"radio\" name=\"q%02d_%s\" value=\"%s\">%s</label>"
                         % (x["q"], a["id"], pos, pos) for pos in pos_list)
                     + "<label><input type=\"radio\" name=\"q%02d_%s\" value=\"X\">"
                       "听不出差别</label></div>" % (x["q"], a["id"]))
        body.append(
            "<fieldset><legend>%d</legend>"
            "<p class=\"scene\">%s</p><p class=\"zh\">%s</p><p class=\"ja\">%s</p>%s%s"
            "<div class=\"note\"><span>备注</span>"
            "<input type=\"text\" name=\"note%02d\"></div></fieldset>"
            % (x["q"], x["scene"], x["zh"], x["ja"], clips, opts, x["q"]))
    body.append("<p>做完把这行发回聊天里：</p><p id=\"out\"></p>"
                "<button type=\"button\" id=\"copy\">复制</button></form>")
    body.append("<script>%s</script>" % _js(questions))
    body.append("</body></html>\n")
    return head + "\n".join(body)


def page_leaks(page_dir: Path, html: str = "") -> list[str]:
    """页面目录里不能看出是哪个版本：先跑 v5_scene_ab 那份，再查本单新加的版本词。"""
    bad = SS.page_leaks(page_dir, html)
    src = html
    if page_dir.is_dir():
        for p in page_dir.rglob("*.html"):
            src += p.read_text(encoding="utf-8", errors="replace")
    low = src.lower()
    for w in EXTRA_LEAK_WORDS:
        if ("%s" % w) in low:
            bad.append("源码里有 %r" % w)
        if page_dir.is_dir():
            for p in page_dir.rglob("*"):
                if w in p.name.lower():
                    bad.append("文件名里有 %r：%s" % (w, p.name))
    return sorted(set(bad))


def run_page(args) -> int:
    lines = load_lines()
    questions = build_questions(lines)
    if len(questions) != 8:
        raise SystemExit("[page] 题数 %d != 8" % len(questions))
    bad_orders = page_orders(questions)
    if bad_orders:
        raise SystemExit("[page] 排列不均：%s" % "；".join(bad_orders))
    missing = [s["wav"] for x in questions for s in x["slots"].values()
               if not Path(s["wav"]).is_file()]
    if missing:
        raise SystemExit("[page] 缺 wav（先跑 --render --seeds review）：%s" % missing)

    # 响度：与 v5_scene_ab 同一套；耳语（S02）走本组中位数
    old_whisper = SS.WHISPER_LINES
    SS.WHISPER_LINES = WHISPER
    try:
        # 每题多版本要分别做响度：按 (题, 位置) 摊平成 master_loudness 能吃的字典
        flat = {}
        for x in questions:
            for pos, s in x["slots"].items():
                flat["%s_%s" % (x["id"], pos)] = SS.read_wav(s["wav"])
        lines_for_loud = [{"id": k} for k in flat]
        loud = SS.master_loudness(flat, lines_for_loud, "tune")
    finally:
        SS.WHISPER_LINES = old_whisper
    PAGE.mkdir(parents=True, exist_ok=True)
    for old in PAGE.glob("*.wav"):
        old.unlink()
    files, key_questions = {}, []
    for x in questions:
        for pos, s in x["slots"].items():
            name = "q%02d_%s.wav" % (x["q"], pos)
            SS.write_wav(PAGE / name, *flat["%s_%s" % (x["id"], pos)])
            files[(x["q"], pos)] = name
        key_questions.append({"q": x["q"], "id": x["id"], "part": x["part"],
                              "asks": [{"id": a["id"], "text": a["text"]} for a in x["asks"]],
                              **{pos: {"combo": s["combo"], "text_field": s["text_field"]}
                                 for pos, s in x["slots"].items()}})
    html = page_html(questions, files)
    (PAGE / "index.html").write_text(html, encoding="utf-8")
    leaks = page_leaks(PAGE, html)
    if leaks:
        raise SystemExit("[page] 页面会泄漏分组：%s" % "；".join(leaks))
    KEY.parent.mkdir(parents=True, exist_ok=True)
    KEY.write_text(json.dumps({
        "note": "67 调参盲听页答案（种子 %d，排列种子 %d）；不在页面目录里" % (SEED, SHUFFLE_SEED),
        "seed": SEED, "shuffle_seed": SHUFFLE_SEED, "questions": key_questions,
        "loudness": loud}, ensure_ascii=False, indent=1), encoding="utf-8")
    print("[page] %s：%d 题 %d 条" % (PAGE, len(questions), len(files)))
    print("[page] 答案：%s（页面目录外）" % KEY)
    return 0


def run_selftest(args) -> int:
    problems = []
    lines = load_lines()
    questions = build_questions(lines)
    if len(questions) != 8:
        problems.append("题数 %d != 8" % len(questions))
    n_clips = sum(len(x["slots"]) for x in questions)
    if n_clips != 20:
        problems.append("音频数 %d != 20" % n_clips)
    if [x["id"] for x in questions if x["part"] == "T"] != ["T01", "T03", "T05", "T02"]:
        problems.append("第一部分句子不对")
    if [x["id"] for x in questions if x["part"] == "S"] != ["S01", "S02", "S03", "S05"]:
        problems.append("第二部分句子不对")
    problems += page_orders(questions)
    again = build_questions(lines)
    if [(x["q"], sorted(x["slots"].items())) for x in questions] != \
       [(x["q"], sorted(x["slots"].items())) for x in again]:
        problems.append("排列不可复现")
    for x in questions:
        need = ("scene", "zh", "ja_plain")
        miss = [k for k in need if not (lines[x["id"]].get(k) or "").strip()]
        if miss:
            problems.append("%s 缺中文/台词字段：%s" % (x["id"], miss))
    html = page_html(questions, {(x["q"], p): "q%02d_%s.wav" % (x["q"], p)
                                 for x in questions for p in x["slots"]})
    if html.count("<audio") != 20:
        problems.append("页面音频播放器 %d != 20" % html.count("<audio"))
    if "id=\"out\"" not in html or "id=\"copy\"" not in html:
        problems.append("页面缺「一行答案」或复制按钮")
    for need in ("哪条的情绪转得更自然", "哪条咬字最清楚", "哪条最像她在轻声说话",
                 "听不出差别", "备注"):
        if need not in html:
            problems.append("页面缺 %r" % need)
    squashed = page_leaks(Path("/nonexistent-page-dir"), html)
    if squashed:
        problems.append("页面源码有版本线索：%s" % "；".join(squashed))
    if problems:
        print("[selftest] 失败：\n- " + "\n- ".join(problems), file=sys.stderr)
        return 1
    print("[selftest] OK：8 题 20 条、排列可复现且均匀、页面源码无线索")
    return 0


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--selftest", action="store_true", help="不占显卡、不读 wav 的自检")
    args = ap.parse_args()
    if args.selftest:
        return run_selftest(args)
    return run_page(args)


if __name__ == "__main__":
    raise SystemExit(main())
