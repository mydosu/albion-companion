# -*- coding: utf-8 -*-
"""v5 三版盲听页：同一句的「零训练 / 选中嵌入 / 选中嵌入+LoRA」A/B/C 盲听（2026-12-18，#95/#107）。

每题用这个角色**自己的**台词（`--lines`，结构同 `tests/tts/data/<id>_v5_eval_lines.json`），
页面显示情境、日文原文和中文，让听的人知道这句该是什么情绪。

- 三个臂的顺序每题随机（每个排列轮流用一遍再打乱，位置均衡），答案写在页面目录外。
- 响度：同一句的三版共用同一增益（有声帧 RMS 归一到 −20 dBFS、峰值 ≤ −1 dBFS），
  耳语句（line_id=L10）沿用其余句的增益中位数，免得把耳语拉成喊。
- 页面目录里的 wav 是拷贝，并烘 −84 dBFS 噪声底（`chain_page.copy_wav_with_noise_bed`），
  与生产壳的播放口径一致；泄露检查只扫可见文字和文件名。

用法（耳语/测量环境都行，只有 numpy/soundfile）：
    ear/.venv/Scripts/python.exe tests/tts/eval/v5_blind_3way.py \\
        --out tests/output/tts-v5-aemeath-20261218 --title "爱弥斯（鸣潮）" \\
        --lines tests/tts/data/aemeath_v5_eval_lines.json \\
        --p-step 250 --l-step 300
"""
from __future__ import annotations

import argparse
import hashlib
import itertools
import json
import random
import re
import sys
from pathlib import Path

HERE = Path(__file__).resolve()
ROOT = HERE.parents[3]
sys.path.insert(0, str(HERE.parent))
import chain_page as CP  # noqa: E402
import v5_scene_ab as SA  # noqa: E402
import numpy as np  # noqa: E402

ARMS = ("ctrl", "embed", "lora")
POSITIONS = ("A", "B", "C")
NO_DIFF = "X"
# 单选值 → 结果行里显示的串，从本页选项生成（旧版复用二选一的 TOK 漏了 C，选 C 就成了
# `3=undefined`）；`check_radio_tokens` 会核对页面里每个 value 都在这里。
TOKENS = dict([(pos, pos) for pos in POSITIONS] + [(NO_DIFF, "听不出差别")])
TARGET_RMS_DBFS = SA.TARGET_RMS_DBFS
PEAK_CEIL_DBFS = SA.PEAK_CEIL_DBFS
WHISPER_LINE_IDS = {"L10"}

_RADIO_VALUE_RE = re.compile(r'<input type="radio"[^>]*\bvalue="([^"]+)"')


def check_radio_tokens(page: str) -> None:
    """页面里每个 radio value 都得在 TOKENS 里有显示串，缺了就报错（别让 undefined 上线）。"""
    missing = sorted({v for v in _RADIO_VALUE_RE.findall(page) if v not in TOKENS})
    if missing:
        raise SystemExit("[blind] radio value 在 TOK 里没有对应：%s" % "、".join(missing))


def _esc(text: str) -> str:
    return (str(text or "").replace("&", "&amp;").replace("<", "&lt;")
            .replace(">", "&gt;").replace('"', "&quot;"))


def wav_path(out: Path, arm: str, line: dict, seed: int, p_step: int, l_step: int) -> Path:
    sid = line["id"]
    if arm == "ctrl":
        return out / "si" / ("s%d_ctrl_seed%d.wav" % (sid, seed))
    if arm == "embed":
        return out / "si" / ("s%d_p%d_seed%d.wav" % (sid, p_step, seed))
    return out / "lora" / ("s%d_l%de_seed%d.wav" % (sid, l_step, seed))


def page_html(items: list[dict], title: str) -> str:
    body = [
        "<h1>%s · 盲听 8 句 · A/B/C</h1>" % _esc(title),
        "<p>每题的 A/B/C 是同一句台词的三个版本，顺序每题随机。"
        "看清情境和中文意思再听，选「哪条最像这个角色正常说话」，可写备注；"
        "拿不准就选「听不出差别」。做完把最后那行复制发回。</p>",
        '<form id="f">',
    ]
    for it in items:
        qn = it["q"]
        clips = "".join(
            '<div class="clip"><b>%s</b><audio controls preload="none" src="%s"></audio></div>'
            % (pos, it["files"][pos]) for pos in POSITIONS)
        opts = ('<div class="opts"><b>哪条最像这个角色正常说话</b>'
                + "".join('<label><input type="radio" name="q%02d" value="%s">%s</label>'
                          % (qn, pos, pos) for pos in POSITIONS)
                + '<label><input type="radio" name="q%02d" value="%s">%s</label></div>'
                % (qn, NO_DIFF, TOKENS[NO_DIFF]))
        body.append('<fieldset><legend>%d</legend><p class="scene">%s</p>'
                    '<p class="ja">%s</p><p class="zh">%s</p>%s%s'
                    '<div class="note"><span>备注</span><input type="text" name="note%02d"></div>'
                    '</fieldset>'
                    % (qn, _esc(it["scene"]), _esc(it["ja"]), _esc(it["zh"]), clips, opts, qn))
    body.append('<p>做完把这行发回聊天里：</p><p id="out"></p>'
                '<button type="button" id="copy">复制</button></form>')
    questions = [{"q": it["q"], "id": it["id"]} for it in items]
    body.append("<script>%s</script>" % CP.page_js(questions, tokens=TOKENS))
    html = ("<!DOCTYPE html><html lang=\"zh-CN\"><head><meta charset=\"utf-8\">"
            "<meta name=\"viewport\" content=\"width=device-width,initial-scale=1\">"
            "<title>%s 盲听 8 句 A/B/C</title><style>%s</style></head><body>\n"
            % (_esc(title), CP.CSS) + "\n".join(body) + "\n</body></html>\n")
    check_radio_tokens(html)
    return html


def main() -> int:
    ap = argparse.ArgumentParser(description=__doc__.splitlines()[0], allow_abbrev=False)
    ap.add_argument("--out", required=True, help="角色输出目录（含 si/ 与 lora/）")
    ap.add_argument("--lines", required=True, help="该角色自己的 8 句台词 json")
    ap.add_argument("--title", required=True, help="页面上的角色名")
    ap.add_argument("--p-step", type=int, required=True, help="选中的嵌入步数")
    ap.add_argument("--l-step", type=int, required=True, help="选中的 LoRA 步数")
    ap.add_argument("--seed", type=int, default=11, help="取哪一颗种子的样音")
    ap.add_argument("--shuffle-seed", type=int, default=20261218)
    ap.add_argument("--page-out", default="")
    ap.add_argument("--key-out", default="")
    args = ap.parse_args()

    out = Path(args.out)
    lines = json.loads(Path(args.lines).read_text(encoding="utf-8"))["sentences"]
    page_dir = Path(args.page_out) if args.page_out else out / "blind"
    key_path = Path(args.key_out) if args.key_out else out / "blind_key.json"

    wavs: dict[str, dict[int, tuple[np.ndarray, int]]] = {arm: {} for arm in ARMS}
    for arm in ARMS:
        for line in lines:
            path = wav_path(out, arm, line, args.seed, args.p_step, args.l_step)
            if not path.is_file():
                raise SystemExit("[blind] missing wav: %s" % path)
            wavs[arm][line["id"]] = SA.read_wav(path)

    # One gain per line for the three arms: the median of their voiced RMS, so the three
    # versions stay comparable and the lines do not differ in level.
    line_gains = {}
    for line in lines:
        gains = [TARGET_RMS_DBFS - SA.voiced_rms_db(*wavs[arm][line["id"]]) for arm in ARMS]
        line_gains[line["id"]] = float(np.median(gains))
    whisper_gains = [line_gains[line["id"]] for line in lines
                     if line.get("line_id") not in WHISPER_LINE_IDS]
    whisper_med = float(np.median(whisper_gains)) if whisper_gains else 0.0
    for line in lines:
        if line.get("line_id") in WHISPER_LINE_IDS:
            line_gains[line["id"]] = whisper_med

    norm = out / "norm"
    loud = {}
    for arm in ARMS:
        (norm / arm).mkdir(parents=True, exist_ok=True)
        for line in lines:
            lid = line["id"]
            y, sr = wavs[arm][lid]
            g = line_gains[lid]
            y2 = SA.apply_gain(y, g)
            pk = SA.peak_db(y2)
            if pk > PEAK_CEIL_DBFS:
                g -= (pk - PEAK_CEIL_DBFS)
                y2 = SA.apply_gain(y, g)
            y2 = np.clip(y2, -1.0, 1.0)
            SA.write_wav(norm / arm / ("%s.wav" % line.get("line_id", lid)), y2, sr)
            loud.setdefault(str(lid), {})[arm] = {
                "gain_db": round(g, 2), "peak_out_db": round(SA.peak_db(y2), 2),
                "rms_out_db": round(SA.voiced_rms_db(y2, sr), 2)}

    page_dir.mkdir(parents=True, exist_ok=True)
    for p in page_dir.iterdir():
        if p.is_file():
            p.unlink()
    rng = random.Random(args.shuffle_seed)
    perms = [list(p) for p in itertools.permutations(ARMS)]
    orders = [perms[i % len(perms)] for i in range(len(lines))]
    rng.shuffle(orders)
    items, key_q = [], []
    a_counts = {arm: 0 for arm in ARMS}
    for i, line in enumerate(lines, start=1):
        order = list(orders[i - 1])
        a_counts[order[0]] += 1
        qn = "q%02d" % i
        files, slots = {}, {}
        for pos, arm in zip(POSITIONS, order):
            src = norm / arm / ("%s.wav" % line.get("line_id", line["id"]))
            dst = page_dir / ("%s_%s.wav" % (qn, pos))
            CP.copy_wav_with_noise_bed(src, dst)
            files[pos] = dst.name
            slots[pos] = {"arm": arm, "source": str(src.relative_to(out)),
                          "file": dst.name,
                          "sha256": hashlib.sha256(dst.read_bytes()).hexdigest()}
        items.append({"q": i, "id": line["id"], "scene": line.get("scene", ""),
                      "ja": line["plain"], "zh": line.get("zh", ""), "files": files})
        key_q.append({"q": i, "id": line["id"], "line_id": line.get("line_id"), **slots})

    html = page_html(items, args.title)
    (page_dir / "index.html").write_text(html, encoding="utf-8")
    leaks = CP.leak_check(html, page_dir=page_dir)
    if leaks:
        raise SystemExit("[blind] page leaks the arms: %s" % "；".join(leaks))

    key = {
        "note": "3 版盲听答案（零训练 / 选中嵌入 / 选中嵌入+LoRA）；排列种子 %d；"
                "不在页面目录里" % args.shuffle_seed,
        "role": args.title, "seed": args.seed, "p_step": args.p_step, "l_step": args.l_step,
        "shuffle_seed": args.shuffle_seed, "positions": list(POSITIONS),
        "lines": str(Path(args.lines)), "questions": key_q, "loudness": loud,
    }
    key_path.write_text(json.dumps(key, ensure_ascii=False, indent=1), encoding="utf-8")
    summary = {"page": str(page_dir / "index.html"), "key": str(key_path),
               "wavs": len(list(page_dir.glob("*.wav"))), "questions": len(items),
               "a_slot": a_counts, "leak_bad": leaks,
               "median_gain_db": round(float(np.median(list(line_gains.values()))), 2)}
    (out / "page_build.json").write_text(json.dumps(summary, ensure_ascii=False, indent=1),
                                         encoding="utf-8")
    print(json.dumps(summary, ensure_ascii=False))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
