# -*- coding: utf-8 -*-
"""真实翻译小测探针。

支持两种模式：
  * `round1`：20 句 × 开关各 1 次（40 次）
  * `round2`：只跑「开」，34 句 × 2 轮 = 68 次串行，按可接受标签集合验收。

从主仓库 `config/local.env` 加载生产配置（不打印任何凭据），直接进程内调用工作树中的
`bridge.to_japanese_ex`。
"""
import argparse
import json
import os
import pathlib
import re
import statistics
import sys
import time

WORKTREE_ROOT = pathlib.Path(__file__).resolve().parents[3]
MAIN_REPO_ROOT = pathlib.Path(r"D:\AI\Wife")
DEFAULT_CASES = WORKTREE_ROOT / "tests" / "tts" / "data" / "voice_tags_cases.json"
DEFAULT_OUT_DIR = WORKTREE_ROOT / "tests" / "output" / "voice-tags-20261217" / "round2"


def _load_env_file(path: pathlib.Path) -> None:
    """按 launch/load_env.bat 同规则加载 KEY=VALUE，已有环境变量不覆盖，绝不打印任何值。"""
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


def _dropped_tokens(raw_ja: str, kept_tags: list[dict], orig_split_fn) -> list[str]:
    """找出模型在 ja 里写了但被 voice_tags.split 丢掉的标签 token（不含兜底补的）。"""
    if not raw_ja:
        return []
    tokens = re.findall(r"\[[^\[\]\n]*\]|<[^<>\n]*>", raw_ja)
    if not tokens:
        return []
    _, raw_kept = orig_split_fn(raw_ja)
    kept_counts: dict[str, int] = {}
    for t in raw_kept:
        tok = t.get("tag", "")
        kept_counts[tok] = kept_counts.get(tok, 0) + 1
        if t.get("kind") == "range":
            cl = "</" + tok[1:] if tok.startswith("<") else ""
            if cl:
                kept_counts[cl] = kept_counts.get(cl, 0) + 1
    dropped = []
    for tok in tokens:
        if kept_counts.get(tok, 0) > 0:
            kept_counts[tok] -= 1
        else:
            dropped.append(tok)
    return dropped


def _judge_case(item: dict, tags: list[dict]) -> tuple[bool, bool, str]:
    """按题面可接受标签集合判题，返回 `(ok, false_cry, note)`。"""
    cat = item["category"]
    acceptable = item.get("acceptable_tags") or []
    allow_cry = bool(item.get("allow_cry", False))
    require_turn = bool(item.get("require_turn", False))
    tag_names = [t["tag"] for t in (tags or [])]
    false_cry = (not allow_cry) and ("[tearful, trembling]" in tag_names)

    if cat == "plain":
        ok = len(tag_names) == 0
        note = "无标签" if ok else f"平常句误加: {','.join(tag_names)}"
        return ok, false_cry, note

    if false_cry:
        return False, True, f"无哭内容却标哭腔 ({','.join(tag_names)})"

    matched = [t for t in (tags or []) if t["tag"] in acceptable]
    if not matched:
        return False, False, f"未命中可接受标签 {acceptable}，实际: {tag_names or '无'}"

    if require_turn:
        has_turn = any(t["tag"] == "[tearful, trembling]" and t["pos"] > 0 for t in matched)
        if not has_turn:
            return False, False, f"哭腔未在中途出现 (pos=0): {tags}"

    return True, False, f"命中 {','.join(t['tag'] for t in matched)}"


def run_round2(cases_path: pathlib.Path, out_dir: pathlib.Path, env_file: pathlib.Path,
               rounds: int = 2, prefix: str = "pass1") -> dict:
    _load_env_file(env_file)
    sys.path.insert(0, str(WORKTREE_ROOT / "tts" / "irodori"))

    import bridge  # noqa: E402
    import voice_tags  # noqa: E402

    print("imported bridge:", bridge.__file__, flush=True)
    print("imported voice_tags:", voice_tags.__file__, flush=True)
    route = bridge.brain_route()
    print(f"route: provider={route.get('provider')} model={route.get('model')} fallback={bridge.MAGPIE_FALLBACK_MODEL}", flush=True)

    payload = json.loads(cases_path.read_text(encoding="utf-8"))
    cases = payload["cases"]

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
        probe_state.setdefault("split_calls", []).append({
            "raw_ja": ja,
            "plain": plain,
            "tags": tags,
        })
        return plain, tags

    bridge._parse_emotion_json = spy_parse
    bridge._complete = spy_complete
    voice_tags.split = spy_split

    runs = []
    try:
        os.environ["ALBION_VOICE_TAGS"] = "1"
        for r_idx in range(1, rounds + 1):
            print(f"--- Round {r_idx}/{rounds} ({len(cases)} cases) ---", flush=True)
            for item in cases:
                cid = item["id"]
                cat = item["category"]
                zh = item["zh"]
                probe_state.clear()
                t0 = time.perf_counter()
                ja, emo = bridge.to_japanese_ex(zh)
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
                ok, false_cry, note = _judge_case(item, vtags)

                rec = {
                    "round": r_idx,
                    "id": cid,
                    "category": cat,
                    "is_new": bool(item.get("is_new")),
                    "zh": zh,
                    "elapsed_s": round(elapsed, 3),
                    "json_ok": json_ok,
                    "complete_ok": complete_ok,
                    "strip_ok": strip_ok,
                    "plain_ja": ja,
                    "raw_ja": raw_ja,
                    "tagged_ja": tagged_ja,
                    "tags": vtags,
                    "dropped_tags": dropped,
                    "emo": {k: v for k, v in (emo or {}).items() if k != "voice_tags"} if isinstance(emo, dict) else None,
                    "ok": ok,
                    "false_cry": false_cry,
                    "note": note,
                }
                runs.append(rec)
                print(
                    f"[R{r_idx} {cid:02d}/{len(cases)}] {cat:11s} {'NEW' if item.get('is_new') else 'OLD'} "
                    f"{elapsed:5.2f}s ok={ok} tags={[t['tag'] for t in vtags]} note={note}",
                    flush=True,
                )
    finally:
        bridge._parse_emotion_json = orig_parse
        bridge._complete = orig_complete
        voice_tags.split = orig_split

    plain_runs = [r for r in runs if r["category"] == "plain"]
    emo_runs = [r for r in runs if r["category"] != "plain"]
    new_emo_runs = [r for r in emo_runs if r["is_new"]]
    plain_mistag = sum(1 for r in plain_runs if not r["ok"])
    emo_ok = sum(1 for r in emo_runs if r["ok"])
    new_emo_ok = sum(1 for r in new_emo_runs if r["ok"])
    false_cry_cnt = sum(1 for r in runs if r["false_cry"])
    json_ok_cnt = sum(1 for r in runs if r["json_ok"])
    comp_ok_cnt = sum(1 for r in runs if r["complete_ok"])
    strip_ok_cnt = sum(1 for r in runs if r["strip_ok"])
    times = [r["elapsed_s"] for r in runs]
    plain_times = [r["elapsed_s"] for r in plain_runs]
    emo_times = [r["elapsed_s"] for r in emo_runs]
    all_dropped = [(r["round"], r["id"], tok) for r in runs for tok in r["dropped_tags"]]

    passed_all = (
        plain_mistag == 0
        and emo_ok >= 39
        and new_emo_ok >= 12
        and false_cry_cnt == 0
        and json_ok_cnt == len(runs)
        and comp_ok_cnt == len(runs)
        and strip_ok_cnt == len(runs)
    )

    summary = {
        "prefix": prefix,
        "total_calls": len(runs),
        "json_ok": json_ok_cnt,
        "complete_ok": comp_ok_cnt,
        "strip_ok": strip_ok_cnt,
        "plain_mistag": plain_mistag,
        "plain_total": len(plain_runs),
        "emo_ok": emo_ok,
        "emo_total": len(emo_runs),
        "new_emo_ok": new_emo_ok,
        "new_emo_total": len(new_emo_runs),
        "false_cry": false_cry_cnt,
        "median_s": round(statistics.median(times), 3),
        "plain_median_s": round(statistics.median(plain_times), 3) if plain_times else None,
        "emo_median_s": round(statistics.median(emo_times), 3) if emo_times else None,
        "max_s": round(max(times), 3),
        "dropped_tags": all_dropped,
        "passed_all": passed_all,
    }

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / f"{prefix}_results.json").write_text(
        json.dumps({"summary": summary, "runs": runs}, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    lines = [
        f"# 句内语音标签 Round 2 考题报告（{prefix}）",
        "",
        f"- 运行时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 首腿路由：`provider={route.get('provider')}`、`model={route.get('model')}`、串行退路=`{bridge.MAGPIE_FALLBACK_MODEL}`",
        f"- 样本：{len(cases)} 句 × {rounds} 轮 = {len(runs)} 次（仅 `ALBION_VOICE_TAGS=1`）",
        f"- 整体是否过验收线：**{'通过' if passed_all else '未通过'}**",
        "",
        "## 验收线对照",
        "",
        "| 验收项 | 指标 | 验收线 | 达标 |",
        "|---|---|---|---|",
        f"| 平常句误加 | {plain_mistag}/{len(plain_runs)} | 0 | {'✅' if plain_mistag == 0 else '❌'} |",
        f"| 有情绪句加对 | {emo_ok}/{len(emo_runs)} | ≥ 39 | {'✅' if emo_ok >= 39 else '❌'} |",
        f"| 新题情绪句加对 | {new_emo_ok}/{len(new_emo_runs)} | ≥ 12 | {'✅' if new_emo_ok >= 12 else '❌'} |",
        f"| 无哭内容标哭腔 | {false_cry_cnt} | 0 | {'✅' if false_cry_cnt == 0 else '❌'} |",
        f"| JSON 解析 | {json_ok_cnt}/{len(runs)} | 全过 | {'✅' if json_ok_cnt == len(runs) else '❌'} |",
        f"| `_complete` | {comp_ok_cnt}/{len(runs)} | 全过 | {'✅' if comp_ok_cnt == len(runs) else '❌'} |",
        f"| 剥标签逐字相等 | {strip_ok_cnt}/{len(runs)} | 全过 | {'✅' if strip_ok_cnt == len(runs) else '❌'} |",
        "",
        (
            f"- 耗时中位数 / 平常 / 情绪 / 最大值：{summary['median_s']:.2f}s / "
            f"{(summary['plain_median_s'] or 0):.2f}s / {(summary['emo_median_s'] or 0):.2f}s / {summary['max_s']:.2f}s"
        ),
        f"- 被丢弃的非法标签（共 {len(all_dropped)} 个）：" + (
            "、".join(f"R{r}#{i}:{tok}" for r, i, tok in all_dropped) if all_dropped else "无"
        ),
        "",
        "## 判错条目明细",
        "",
        "| 轮次 | # | 类别 | 新题 | 中文 | 带标签译文 | 错因 |",
        "|---|---|---|---|---|---|---|",
    ]
    for r in runs:
        if not r["ok"]:
            zh_s = " ".join(r["zh"].splitlines()).replace("|", "\\|")
            tg_s = " ".join(r["tagged_ja"].splitlines()).replace("|", "\\|")
            lines.append(f"| R{r['round']} | {r['id']} | {r['category']} | {'是' if r['is_new'] else '否'} | {zh_s} | {tg_s} | {r['note']} |")

    lines.extend([
        "",
        "## 全部 68 次明细",
        "",
        "| 轮次 | # | 类别 | 新题 | 中文 | 带标签译文 | phonation | 判定 |",
        "|---|---|---|---|---|---|---|---|",
    ])
    for r in runs:
        zh_s = " ".join(r["zh"].splitlines()).replace("|", "\\|")
        tg_s = " ".join(r["tagged_ja"].splitlines()).replace("|", "\\|")
        ph = (r["emo"] or {}).get("phonation", "-")
        lines.append(
            f"| R{r['round']} | {r['id']} | {r['category']} | {'是' if r['is_new'] else '否'} | "
            f"{zh_s} | {tg_s} | {ph} | {'✅' if r['ok'] else '❌'} {r['note']} |"
        )
    lines.append("")
    report_path = out_dir / f"{prefix}_REPORT.md"
    report_path.write_text("\n".join(lines), encoding="utf-8")
    (out_dir / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    print("wrote report:", report_path, flush=True)
    return summary


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=pathlib.Path, default=DEFAULT_CASES)
    ap.add_argument("--out-dir", type=pathlib.Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--env-file", type=pathlib.Path, default=MAIN_REPO_ROOT / "config" / "local.env")
    ap.add_argument("--rounds", type=int, default=2)
    ap.add_argument("--prefix", default="pass1")
    args = ap.parse_args()
    summary = run_round2(args.cases, args.out_dir, args.env_file, rounds=args.rounds, prefix=args.prefix)
    print("SUMMARY:", json.dumps(summary, ensure_ascii=False), flush=True)


if __name__ == "__main__":
    main()
