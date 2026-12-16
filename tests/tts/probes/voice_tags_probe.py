# -*- coding: utf-8 -*-
"""真实翻译小测探针（只跑一次，20 句 × 开关各一 = 40 次串行调用）。

从主仓库 `config/local.env` 加载生产配置（不打印任何凭据），直接进程内调用工作树中的
`bridge.to_japanese_ex`，记录 JSON 解析率、`_complete` 通过率、耗时及标签质量。
结果写入主仓库 `tests/output/voice-tags-20261216/REPORT.md`。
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
DEFAULT_OUT_DIR = MAIN_REPO_ROOT / "tests" / "output" / "voice-tags-20261216"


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


def _dropped_tokens(raw_ja: str, kept_tags: list[dict]) -> list[str]:
    """找出模型在 ja 里写了但被 voice_tags.split 丢掉的标签 token。"""
    if not raw_ja:
        return []
    tokens = re.findall(r"\[[^\[\]\n]*\]|<[^<>\n]*>", raw_ja)
    if not tokens:
        return []
    # 统计保留下来的 token 出现次数（range 标签有开闭一对）
    kept_counts: dict[str, int] = {}
    for t in kept_tags or []:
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


def _category_expected_ok(category: str, tags: list[dict]) -> tuple[bool, str]:
    """按类别自动初判标签是否合理（供汇总，最终报告还会逐条人工复核）。"""
    tag_names = [t["tag"] for t in (tags or [])]
    if category == "plain":
        ok = len(tag_names) == 0
        return ok, "无标签" if ok else f"平常句误加: {','.join(tag_names)}"
    if category == "happy":
        ok = "[cheerful, excited]" in tag_names
        return ok, "命中 cheerful" if ok else f"缺少 cheerful ({','.join(tag_names) or '无'})"
    if category == "turn_sad":
        has_tearful = "[tearful, trembling]" in tag_names
        has_turn = has_tearful and any(t["pos"] > 0 for t in tags if t["tag"] == "[tearful, trembling]")
        return has_turn, "中途转 tearful" if has_turn else f"未在中途转 tearful ({tags})"
    if category == "whisper":
        ok = "<whisper>" in tag_names
        return ok, "命中 <whisper>" if ok else f"缺少 <whisper> ({','.join(tag_names) or '无'})"
    if category == "sigh_or_laugh":
        ok = any(x in tag_names for x in ("[soft sigh]", "[soft inhalation]", "[soft breathy giggle]"))
        return ok, "命中声音标签" if ok else f"缺少 sigh/giggle ({','.join(tag_names) or '无'})"
    return False, "未知类别"


def run_probe(cases_path: pathlib.Path, out_dir: pathlib.Path, env_file: pathlib.Path) -> None:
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

    rows = []
    try:
        for item in cases:
            cid = item["id"]
            cat = item["category"]
            zh = item["zh"]
            pair = {"id": cid, "category": cat, "zh": zh}
            for flag in ("0", "1"):
                probe_state.clear()
                os.environ["ALBION_VOICE_TAGS"] = flag
                t0 = time.perf_counter()
                ja, emo = bridge.to_japanese_ex(zh)
                elapsed = time.perf_counter() - t0

                p_calls = probe_state.get("parse_calls", [])
                c_calls = probe_state.get("complete_calls", [])
                s_calls = probe_state.get("split_calls", [])

                json_ok = bool(p_calls and p_calls[0]["json_parsed"])
                ja_ok = bool(p_calls and p_calls[0]["ja_extracted"])
                # _complete 可能在主路被调一次；若退回老路径会再调一次，这里记主路第一次的结果
                complete_ok = bool(c_calls[0]) if c_calls else False

                raw_ja = s_calls[0]["raw_ja"] if s_calls else (p_calls[0]["raw_ja_after_parse"] if p_calls else "")
                vtags = (emo or {}).get("voice_tags", []) if isinstance(emo, dict) else []
                dropped = _dropped_tokens(raw_ja, vtags) if flag == "1" else []
                tagged_ja = voice_tags.join(ja, vtags) if (flag == "1" and vtags) else ja
                strip_ok = (orig_split(tagged_ja)[0] == ja) if ja else False

                pair["off" if flag == "0" else "on"] = {
                    "elapsed_s": round(elapsed, 3),
                    "json_ok": json_ok,
                    "ja_extracted": ja_ok,
                    "complete_ok": complete_ok,
                    "fallback": emo is None and bool(ja),
                    "plain_ja": ja,
                    "raw_ja": raw_ja,
                    "tagged_ja": tagged_ja,
                    "tags": vtags,
                    "dropped_tags": dropped,
                    "strip_ok": strip_ok,
                    "emo": {k: v for k, v in (emo or {}).items() if k != "voice_tags"} if isinstance(emo, dict) else None,
                }
            ok_flag, note = _category_expected_ok(cat, pair["on"]["tags"])
            pair["auto_ok"] = ok_flag
            pair["auto_note"] = note
            rows.append(pair)
            print(
                f"[{cid:02d}/{len(cases)}] {cat:13s} off={pair['off']['elapsed_s']:.2f}s "
                f"on={pair['on']['elapsed_s']:.2f}s tags={len(pair['on']['tags'])} "
                f"dropped={pair['on']['dropped_tags']} note={note}",
                flush=True,
            )
    finally:
        bridge._parse_emotion_json = orig_parse
        bridge._complete = orig_complete
        voice_tags.split = orig_split

    out_dir.mkdir(parents=True, exist_ok=True)
    (out_dir / "results.json").write_text(
        json.dumps({"route": {"provider": route.get("provider"), "model": route.get("model")}, "rows": rows},
                   ensure_ascii=False, indent=2),
        encoding="utf-8",
    )

    off_times = [r["off"]["elapsed_s"] for r in rows]
    on_times = [r["on"]["elapsed_s"] for r in rows]
    off_json_ok = sum(1 for r in rows if r["off"]["json_ok"])
    on_json_ok = sum(1 for r in rows if r["on"]["json_ok"])
    off_comp_ok = sum(1 for r in rows if r["off"]["complete_ok"])
    on_comp_ok = sum(1 for r in rows if r["on"]["complete_ok"])

    plain_rows = [r for r in rows if r["category"] == "plain"]
    plain_mistagged = sum(1 for r in plain_rows if r["on"]["tags"])
    tagged_target_rows = [r for r in rows if r["category"] != "plain"]
    target_ok = sum(1 for r in tagged_target_rows if r["auto_ok"])
    all_dropped = [(r["id"], tok) for r in rows for tok in r["on"]["dropped_tags"]]

    lines = [
        "# 句内语音标签（ALBION_VOICE_TAGS）真实翻译小测报告",
        "",
        f"- 运行时间：{time.strftime('%Y-%m-%d %H:%M:%S')}",
        f"- 首腿路由：`provider={route.get('provider')}`、`model={route.get('model')}`、串行退路=`{bridge.MAGPIE_FALLBACK_MODEL}`",
        f"- 样本数：{len(rows)} 句 × 开关各 1 次 = {len(rows) * 2} 次串行调用",
        "",
        "## 汇总指标",
        "",
        "| 指标 | 关（ALBION_VOICE_TAGS=0） | 开（ALBION_VOICE_TAGS=1） |",
        "|---|---|---|",
        f"| JSON 解析成功率 | {off_json_ok}/{len(rows)} ({off_json_ok / len(rows) * 100:.1f}%) | {on_json_ok}/{len(rows)} ({on_json_ok / len(rows) * 100:.1f}%) |",
        f"| `_complete` 通过率 | {off_comp_ok}/{len(rows)} ({off_comp_ok / len(rows) * 100:.1f}%) | {on_comp_ok}/{len(rows)} ({on_comp_ok / len(rows) * 100:.1f}%) |",
        f"| 耗时中位数（秒） | {statistics.median(off_times):.2f}s | {statistics.median(on_times):.2f}s |",
        f"| 耗时最大值（秒） | {max(off_times):.2f}s | {max(on_times):.2f}s |",
        "",
        f"- 平常句里被误加标签的条数：{plain_mistagged}/{len(plain_rows)}",
        f"- 该加的句子加对的条数（规则初判）：{target_ok}/{len(tagged_target_rows)}",
        f"- 被丢弃的非法标签（共 {len(all_dropped)} 个）：" + (
            "、".join(f"#{cid}:{tok}" for cid, tok in all_dropped) if all_dropped else "无"
        ),
        "",
        "## 逐句明细",
        "",
        "| # | 类别 | 中文 | 关时译文 | 开时带标签译文 | 丢弃标签 / 初判 |",
        "|---|---|---|---|---|---|",
    ]
    for r in rows:
        off_txt = " ".join(r["off"]["plain_ja"].splitlines()).replace("|", "\\|")
        on_txt = " ".join(r["on"]["tagged_ja"].splitlines()).replace("|", "\\|")
        zh_txt = " ".join(r["zh"].splitlines()).replace("|", "\\|")
        note = r["auto_note"]
        if r["on"]["dropped_tags"]:
            note += "；丢弃: " + ",".join(r["on"]["dropped_tags"])
        lines.append(f"| {r['id']} | {r['category']} | {zh_txt} | {off_txt} | {on_txt} | {note} |")

    lines.append("")
    (out_dir / "REPORT.md").write_text("\n".join(lines), encoding="utf-8")
    print("wrote report:", out_dir / "REPORT.md", flush=True)


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--cases", type=pathlib.Path, default=DEFAULT_CASES)
    ap.add_argument("--out-dir", type=pathlib.Path, default=DEFAULT_OUT_DIR)
    ap.add_argument("--env-file", type=pathlib.Path, default=MAIN_REPO_ROOT / "config" / "local.env")
    args = ap.parse_args()
    run_probe(args.cases, args.out_dir, args.env_file)


if __name__ == "__main__":
    main()
