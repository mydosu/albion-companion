# -*- coding: utf-8 -*-
"""情绪渐变转换句探针（#68）：T01–T06 + 4 句新增转折中文 × 2 轮。

从主仓库 `config/local.env` 加载生产配置（不打印任何凭据），直接进程内调用工作树中的
`bridge.to_japanese_ex`，输出明细与统计到工作树 `tests/output/voice-tags-20261217/transition/`。
"""
import argparse
import json
import os
import pathlib
import statistics
import sys
import time

WORKTREE_ROOT = pathlib.Path(__file__).resolve().parents[3]
MAIN_REPO_ROOT = pathlib.Path(r"D:\AI\Wife")
DEFAULT_TUNE_LINES = MAIN_REPO_ROOT / "tests" / "tts" / "data" / "v5_tune_lines.json"
DEFAULT_OUT_DIR = WORKTREE_ROOT / "tests" / "output" / "voice-tags-20261217" / "transition"

EXTRA_CASES = [
    {
        "id": "X01",
        "arc": "开心→害羞",
        "allow_cry": False,
        "zh": "指挥官，您看我今天做的柠檬司康，烤得金黄酥脆的呢！……哎呀、您别一直盯着我的嘴角笑呀，难道刚才试吃的时候沾到碎屑了吗？真、真是太丢人了……",
    },
    {
        "id": "X02",
        "arc": "平静→担心",
        "allow_cry": False,
        "zh": "指挥官，今天的舰队巡航日志和物资清单我已经核对完毕放在桌上了。……不过，看您刚才一直按着额头，是不是还没休息好？要是哪里不舒服可千万别硬撑着啊。",
    },
    {
        "id": "X03",
        "arc": "不满→心软",
        "allow_cry": False,
        "zh": "哼，明明说好晚饭前就会回来的，结果又让我在港区门口等了这么久！……真是的，手怎么冰凉成这样。快进来吧，热茶我还一直给您温着呢。",
    },
    {
        "id": "X04",
        "arc": "强撑→快哭",
        "allow_cry": True,
        "zh": "没关系的，这次远航的补给任务我一个人就能应付过来，不用为我操心……真的没事……对不起，一想到又要这么久听不到您的声音，眼眶还是忍不住发酸了……",
    },
]


def _load_env_file(path: pathlib.Path) -> None:
    if not path.is_file():
        return
    for raw in path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = raw.rstrip("\r\n")
        if not line or line.lstrip().startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        if k:
            os.environ.setdefault(k, v)


def _load_cases(tune_lines_path: pathlib.Path) -> list[dict]:
    items = json.loads(tune_lines_path.read_text(encoding="utf-8"))
    out = []
    for row in items:
        if row.get("group") == "transition":
            out.append({
                "id": row["id"],
                "arc": row.get("emotion", ""),
                "allow_cry": row["id"] == "T01",
                "zh": row["zh"],
            })
    out.extend(EXTRA_CASES)
    return out


def _analyze_graded(tags: list[dict]) -> dict:
    tones = [t for t in (tags or []) if t.get("kind") == "tone"]
    sounds = [t for t in (tags or []) if t.get("kind") == "sound"]
    turn_tones = [t for t in tones if int(t.get("pos", 0)) > 0]
    distinct_tones = []
    for t in tones:
        if not distinct_tones or distinct_tones[-1] != t["tag"]:
            distinct_tones.append(t["tag"])
    has_progressive_tones = len(distinct_tones) >= 2 and bool(turn_tones)
    turn_positions = {int(t.get("pos", 0)) for t in turn_tones}
    sound_positions = {int(t.get("pos", 0)) for t in sounds}
    has_sound_pad = bool(turn_positions & sound_positions) or any(int(s.get("pos", 0)) > 0 for s in sounds)
    is_graded = has_progressive_tones and has_sound_pad
    return {
        "tone_count": len(tones),
        "distinct_tone_count": len(set(distinct_tones)),
        "sound_count": len(sounds),
        "has_progressive_tones": has_progressive_tones,
        "has_sound_pad": has_sound_pad,
        "is_graded": is_graded,
    }


def run_probe(tune_lines_path: pathlib.Path, out_dir: pathlib.Path, env_file: pathlib.Path,
              rounds: int = 2) -> dict:
    _load_env_file(env_file)
    sys.path.insert(0, str(WORKTREE_ROOT / "tts" / "irodori"))

    import bridge  # noqa: E402
    import voice_tags  # noqa: E402
    from voice_tags_probe import _dropped_tokens  # noqa: E402

    cases = _load_cases(tune_lines_path)
    route = bridge.brain_route()
    print(f"route: provider={route.get('provider')} model={route.get('model')} fallback={bridge.MAGPIE_FALLBACK_MODEL}", flush=True)

    orig_parse = bridge._parse_emotion_json
    orig_complete = bridge._complete
    orig_split = voice_tags.split
    probe_state = {}

    def spy_parse(txt):
        ja, emo = orig_parse(txt)
        probe_state.setdefault("parse_calls", []).append({
            "ja_extracted": bool(ja),
            "json_parsed": bool(ja and emo is not None),
            "raw_ja_after_parse": ja,
        })
        return ja, emo

    def spy_complete(zh, ja):
        ok = orig_complete(zh, ja)
        probe_state.setdefault("complete_calls", []).append(bool(ok))
        return ok

    def spy_split(ja):
        plain, tags = orig_split(ja)
        probe_state.setdefault("split_calls", []).append({"raw_ja": ja, "plain": plain, "tags": tags})
        return plain, tags

    bridge._parse_emotion_json = spy_parse
    bridge._complete = spy_complete
    voice_tags.split = spy_split

    runs = []
    try:
        os.environ["ALBION_VOICE_TAGS"] = "1"
        for r_idx in range(1, rounds + 1):
            print(f"--- Transition Round {r_idx}/{rounds} ({len(cases)} cases) ---", flush=True)
            for item in cases:
                probe_state.clear()
                t0 = time.perf_counter()
                ja, emo = bridge.to_japanese_ex(item["zh"])
                elapsed = time.perf_counter() - t0

                p_calls = probe_state.get("parse_calls", [])
                c_calls = probe_state.get("complete_calls", [])
                s_calls = probe_state.get("split_calls", [])

                json_ok = bool(p_calls and p_calls[0]["json_parsed"])
                complete_ok = bool(c_calls[0]) if c_calls else False
                raw_ja = s_calls[0]["raw_ja"] if s_calls else (p_calls[0]["raw_ja_after_parse"] if p_calls else "")
                vtags = (emo or {}).get("voice_tags", []) if isinstance(emo, dict) else []
                dropped = _dropped_tokens(raw_ja, vtags, orig_split)
                tagged_ja = voice_tags.join(ja, vtags) if vtags else ja
                strip_ok = (orig_split(tagged_ja)[0] == ja) if ja else False
                _, final_tags = orig_split(tagged_ja) if tagged_ja else ("", [])
                analysis = _analyze_graded(final_tags)
                false_cry = (not item["allow_cry"]) and any(t["tag"] == "[tearful, trembling]" for t in final_tags)

                rec = {
                    "round": r_idx,
                    "id": item["id"],
                    "arc": item["arc"],
                    "zh": item["zh"],
                    "elapsed_s": round(elapsed, 3),
                    "json_ok": json_ok,
                    "complete_ok": complete_ok,
                    "strip_ok": strip_ok,
                    "false_cry": false_cry,
                    "plain_ja": ja,
                    "raw_ja": raw_ja,
                    "tagged_ja": tagged_ja,
                    "tags": final_tags,
                    "dropped_tags": dropped,
                    **analysis,
                }
                runs.append(rec)
                print(
                    f"[R{r_idx} {item['id']}] {elapsed:5.2f}s graded={analysis['is_graded']} "
                    f"tones={analysis['tone_count']} sound_pad={analysis['has_sound_pad']} "
                    f"tags={[t['tag'] for t in final_tags]}",
                    flush=True,
                )
    finally:
        bridge._parse_emotion_json = orig_parse
        bridge._complete = orig_complete
        voice_tags.split = orig_split

    prog_runs = sum(1 for r in runs if r["has_progressive_tones"])
    pad_runs = sum(1 for r in runs if r["has_sound_pad"])
    graded_runs = sum(1 for r in runs if r["is_graded"])
    strip_ok_cnt = sum(1 for r in runs if r["strip_ok"])
    false_cry_cnt = sum(1 for r in runs if r["false_cry"])

    by_id = {}
    for r in runs:
        by_id.setdefault(r["id"], []).append(r)
    graded_cases_any = sum(1 for rs in by_id.values() if any(r["is_graded"] for r in rs))
    graded_cases_both = sum(1 for rs in by_id.values() if all(r["is_graded"] for r in rs))

    summary = {
        "total_calls": len(runs),
        "cases": len(cases),
        "rounds": rounds,
        "progressive_tone_runs": prog_runs,
        "progressive_tone_ratio": round(prog_runs / len(runs), 3),
        "sound_pad_runs": pad_runs,
        "sound_pad_ratio": round(pad_runs / len(runs), 3),
        "graded_runs": graded_runs,
        "graded_ratio": round(graded_runs / len(runs), 3),
        "graded_cases_any": graded_cases_any,
        "graded_cases_both": graded_cases_both,
        "strip_ok": strip_ok_cnt,
        "false_cry": false_cry_cnt,
        "median_s": round(statistics.median([r["elapsed_s"] for r in runs]), 3),
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "transition_results.json").write_text(
        json.dumps({"summary": summary, "runs": runs}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    md = [
        "# 句内语音标签渐变转换句探针报告",
        "",
        f"- 运行时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 路由：`provider={route.get('provider')}`、`model={route.get('model')}`、退路=`{bridge.MAGPIE_FALLBACK_MODEL}`",
        f"- 样本：{len(cases)} 句 × {rounds} 轮 = {len(runs)} 次",
        f"- 转折处 ≥ 2 个递进语气标签：{prog_runs}/{len(runs)} ({summary['progressive_tone_ratio']*100:.1f}%)",
        f"- 转折处垫了声音标签：{pad_runs}/{len(runs)} ({summary['sound_pad_ratio']*100:.1f}%)",
        f"- 完整渐变（递进语气 + 声音垫片）：{graded_runs}/{len(runs)} 次；按句计 ≥1 轮达标 {graded_cases_any}/{len(cases)}、两轮全达标 {graded_cases_both}/{len(cases)}",
        f"- 剥标签逐字相等：{strip_ok_cnt}/{len(runs)}；无哭标哭腔：{false_cry_cnt}",
        f"- 耗时中位数：{summary['median_s']:.2f}s",
        "",
        "## 全部输出原文",
        "",
        "| 轮次 | ID | 转折 | 递进语气 | 垫声音 | 渐变 | 带标签输出原文 |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        tg = " ".join(r["tagged_ja"].splitlines()).replace("|", "\\|")
        md.append(
            f"| R{r['round']} | {r['id']} | {r['arc']} | {'✅' if r['has_progressive_tones'] else '❌'} | "
            f"{'✅' if r['has_sound_pad'] else '❌'} | {'✅' if r['is_graded'] else '❌'} | {tg} |"
        )
    (out_dir / "REPORT.md").write_text("\n".join(md) + "\n", encoding="utf-8")
    print("SUMMARY:", json.dumps(summary, ensure_ascii=False), flush=True)
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--tune-lines", type=pathlib.Path, default=DEFAULT_TUNE_LINES)
    ap.add_argument("--out-dir", type=pathlib.Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--env-file", type=pathlib.Path, default=MAIN_REPO_ROOT / "config" / "local.env")
    ap.add_argument("--rounds", type=int, default=2)
    args = ap.parse_args()
    run_probe(args.tune_lines, args.out_dir, args.env_file, rounds=args.rounds)


if __name__ == "__main__":
    main()
