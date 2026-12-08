#!/usr/bin/env python3
"""albion-draw 的 agy 生图后端自检（2026-12-08）。

不联网、不调真的 agy、不碰生产的 app data / 画廊：
  · 把 brain/agent/extensions/albion-draw.ts 原样拷进临时目录，用 node 直接跑
    （Node 22.18+ 默认剥 TypeScript 类型，所以不需要编译步骤）；
  · 假 agy 是一个 bash 脚本，按 FAKE_AGY_MODE 分三种行为：
      ok    —— 往 $HOME/.gemini/antigravity-cli/brain/<id>/ 写一张真 JPEG，再 echo 一句；
      quota —— 打一句 image generation quota exceeded 然后 exit 1；
      sleep —— 睡 30 秒（用来撞超时）。
  · 临时 HOME / 画廊 / app data 全在 tail 里建，跑完就删。

验的规则：
  1) 成功：图被拷进 ALBION_DRAW_DIR、mime 认成 image/jpeg、usedReference=False
  2) 成功：工具 execute() 交回 text + image 两个 content block（壳才看得见图）
  3) 成功：子进程 env 里 AGY_CLI_DISABLE_AUTO_UPDATE=true，且 HOME 指向临时目录（不是真的 /root）
  4) 成功：画完临时 HOME 整个被删掉
  5) 失败：agy 报 quota → 「画画失败」里写明额度用完，且不留图、不留临时目录
  6) 失败：超过 ALBION_DRAW_TIMEOUT → 子进程被掐掉，报超时，不留临时目录
  7) 失败：agy 什么都没产出 → 报「没给出图片」
  8) reference 在 agy 后端下明确拒绝，不偷偷走别的路

跑：python3 tests/pi-brain/check_albion_draw_agy.py
    python3 tests/pi-brain/check_albion_draw_agy.py --extension /path/to/albion-draw.ts
"""
from __future__ import annotations

import argparse
import json
import os
import shutil
import subprocess
import sys
import tempfile
import textwrap
from pathlib import Path

_HERE = Path(__file__).resolve()
# 正常就在 <repo>/tests/pi-brain/ 下；被单独拷到别处跑时退回当前目录
REPO = _HERE.parents[2] if len(_HERE.parents) >= 3 else Path.cwd()
DEFAULT_EXTENSION = REPO / "brain" / "agent" / "extensions" / "albion-draw.ts"

# 16x16 纯红 JPEG（633 字节），假 agy 用它冒充生成结果
TINY_JPEG_B64 = (
    "/9j/4AAQSkZJRgABAQAAAQABAAD/2wBDAAYEBQYFBAYGBQYHBwYIChAKCgkJChQODwwQFxQYGBcUFhYaHSUfGh"
    "sjHBYWICwgIyYnKSopGR8tMC0oMCUoKSj/2wBDAQcHBwoIChMKChMoGhYaKCgoKCgoKCgoKCgoKCgoKCgoKCgo"
    "KCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCgoKCj/wAARCAAQABADASIAAhEBAxEB/8QAHwAAAQUBAQEBAQEAAAAA"
    "AAAAAAECAwQFBgcICQoL/8QAtRAAAgEDAwIEAwUFBAQAAAF9AQIDAAQRBRIhMUEGE1FhByJxFDKBkaEII0KxwRVS"
    "0fAkM2JyggkKFhcYGRolJicoKSo0NTY3ODk6Q0RFRkdISUpTVFVWV1hZWmNkZWZnaGlqc3R1dnd4eXqDhIWGh4"
    "iJipKTlJWWl5iZmqKjpKWmp6ipqrKztLW2t7i5usLDxMXGx8jJytLT1NXW19jZ2uHi4+Tl5ufo6erx8vP09fb3"
    "+Pn6/8QAHwEAAwEBAQEBAQEBAQAAAAAAAAECAwQFBgcICQoL/8QAtREAAgECBAQDBAcFBAQAAQJ3AAECAxEEBSEx"
    "BhJBUQdhcRMiMoEIFEKRobHBCSMzUvAVYnLRChYkNOEl8RcYGRomJygpKjU2Nzg5OkNERUZHSElKU1RVVldYWVpj"
    "ZGVmZ2hpanN0dXZ3eHl6goOEhYaHiImKkpOUlZaXmJmaoqOkpaanqKmqsrO0tba3uLm6wsPExcbHyMnK0tPU1d"
    "bX2Nna4uPk5ebn6Onq8vP09fb3+Pn6/9oADAMBAAIRAxEAPwDgKKKK+eP2E//Z"
)

FAKE_AGY = """#!/bin/bash
# 假 agy：按 FAKE_AGY_MODE 表演。真 agy 的 generate_image 只会把 jpg 写进
# $HOME/.gemini/antigravity-cli/brain/<conversationId>/，这里照那个形状写。
set -u
mode="${FAKE_AGY_MODE:-ok}"
record="${FAKE_AGY_RECORD:-}"
if [ -n "$record" ]; then
  {
    printf 'AGY_CLI_DISABLE_AUTO_UPDATE=%s\\n' "${AGY_CLI_DISABLE_AUTO_UPDATE:-}"
    printf 'HOME=%s\\n' "${HOME:-}"
    printf 'ARGS=%s\\n' "$*"
  } > "$record"
fi
case "$mode" in
  ok)
    d="$HOME/.gemini/antigravity-cli/brain/11111111-2222-3333-4444-555555555555"
    mkdir -p "$d"
    echo '__B64__' | base64 -d > "$d/cat_on_windowsill_1796731000000.jpg"
    echo '已生成图片，保存到 artifact 目录。'
    ;;
  quota)
    echo 'Your image generation quota has been exceeded. Please try again later.' >&2
    exit 1
    ;;
  nothing)
    echo '我没办法画图。'
    exit 0
    ;;
  sleep)
    sleep 30
    ;;
esac
exit 0
"""

HARNESS_DRAW = """
const mod = await import(process.env.DRAW_MODULE_URL);
try {
  const out = await mod.drawImage({ prompt: process.env.DRAW_PROMPT || "一只白猫趴在窗台上，傍晚", ...(process.env.DRAW_REFERENCE ? { reference: process.env.DRAW_REFERENCE } : {}) });
  console.log(JSON.stringify({ ok: true, path: out.path, bytes: out.bytes.length, mimeType: out.mimeType, usedReference: out.usedReference }));
} catch (e) {
  console.log(JSON.stringify({ ok: false, error: String((e && e.message) || e) }));
}
"""

HARNESS_TOOL = """
const mod = await import(process.env.DRAW_MODULE_URL);
let registered = null;
mod.default({ registerTool: (def) => { registered = def; } });
if (!registered) { console.log(JSON.stringify({ ok: false, error: "registerTool 没被调用" })); process.exit(0); }
const res = await registered.execute("tool-call-1", { prompt: process.env.DRAW_PROMPT || "一只白猫趴在窗台上，傍晚" });
const blocks = (res && res.content) || [];
console.log(JSON.stringify({
  ok: true,
  types: blocks.map((b) => b.type),
  text: (blocks.find((b) => b.type === "text") || {}).text || "",
  hasImage: blocks.some((b) => b.type === "image" && typeof b.data === "string" && b.data.length > 100),
  mimeType: (blocks.find((b) => b.type === "image") || {}).mimeType || "",
}));
"""

STUB_TYPEBOX_PKG = '{"name":"typebox","version":"0.0.0-stub","type":"module","main":"index.mjs"}\n'
STUB_TYPEBOX = "export const Type = { Object: (v) => v, String: (v) => v, Optional: (v) => v };\n"


def _write(path: Path, text: str, mode: int | None = None) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    if mode is not None:
        path.chmod(mode)


def build_workspace(extension: Path, root: Path) -> Path:
    """临时工作区：扩展 + typebox 桩 + harness + 假 agy。"""
    ws = root / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    shutil.copyfile(extension, ws / "albion-draw.ts")
    _write(ws / "package.json", '{"type":"module"}\n')
    _write(ws / "node_modules" / "typebox" / "package.json", STUB_TYPEBOX_PKG)
    _write(ws / "node_modules" / "typebox" / "index.mjs", STUB_TYPEBOX)
    _write(ws / "draw.mjs", HARNESS_DRAW)
    _write(ws / "tool.mjs", HARNESS_TOOL)
    _write(ws / "fake-agy", FAKE_AGY.replace("__B64__", TINY_JPEG_B64), 0o755)
    return ws


def run_node(ws: Path, harness: str, env: dict) -> dict:
    proc = subprocess.run(
        ["node", harness],
        cwd=str(ws),
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
    )
    out = (proc.stdout or "").strip().splitlines()
    if not out:
        raise AssertionError("node 没有输出: rc=%s stderr=%s" % (proc.returncode, (proc.stderr or "")[-400:]))
    try:
        return json.loads(out[-1])
    except json.JSONDecodeError as exc:
        raise AssertionError("node 输出不是 JSON: %r (%s) stderr=%s" % (out[-1][:200], exc, (proc.stderr or "")[-300:]))


def base_env(ws: Path, case_dir: Path, app_data: Path, gallery: Path, mode: str, timeout_s: str | None = None) -> dict:
    env = dict(os.environ)
    env.pop("ALBION_DRAW_BACKEND", None)
    env.update(
        {
            "DRAW_MODULE_URL": (ws / "albion-draw.ts").as_uri(),
            "ALBION_DRAW_AGY_BIN": str(ws / "fake-agy"),
            "ALBION_DRAW_AGY_APP_DATA": str(app_data),
            "ALBION_DRAW_DIR": str(gallery),
            "FAKE_AGY_MODE": mode,
            "FAKE_AGY_RECORD": str(case_dir / "fake-agy-record.txt"),
            "DRAW_PROMPT": "一只白猫趴在窗台上，傍晚",
        }
    )
    if timeout_s is not None:
        env["ALBION_DRAW_TIMEOUT"] = timeout_s
    return env


def fresh_dirs(case_dir: Path) -> tuple[Path, Path]:
    app_data = case_dir / "app-data" / "antigravity-cli"
    app_data.mkdir(parents=True, exist_ok=True)
    # 真的 app data 里就是这两个文件，内容无所谓（自检不联网）
    (app_data / "antigravity-oauth-token").write_text('{"stub":"token"}\n', encoding="utf-8")
    (app_data / "installation_id").write_text("stub-installation\n", encoding="utf-8")
    gallery = case_dir / "gallery"
    gallery.mkdir(parents=True, exist_ok=True)
    return app_data, gallery


def tmp_homes_left(root: Path) -> list[str]:
    """临时 HOME 应该被清掉：/tmp 下本次用例留下的 albion-draw-* （排除自检自己的工作区）。"""
    base = Path(tempfile.gettempdir())
    return sorted(
        p.name
        for p in base.glob("albion-draw-*")
        if not p.name.startswith("albion-draw-check-") and p.stat().st_mtime >= root.stat().st_mtime - 2
    )


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--extension", default=None, help="albion-draw.ts 路径（默认用仓库里的）")
    args = ap.parse_args(argv)

    extension = Path(args.extension).resolve() if args.extension else DEFAULT_EXTENSION
    if not extension.is_file():
        print("FAIL 找不到扩展文件: %s" % extension)
        return 1
    if not shutil.which("node"):
        print("SKIP 这台机器没有 node，跑不了 albion-draw 的自检")
        return 0

    results: list[tuple[str, bool, str]] = []

    def record(name: str, ok: bool, detail: str = "") -> None:
        results.append((name, ok, detail))
        print("%s %s%s" % ("PASS" if ok else "FAIL", name, ("  — " + detail) if detail else ""))

    root = Path(tempfile.mkdtemp(prefix="albion-draw-check-"))
    try:
        ws = build_workspace(extension, root)

        # ── 1/2/3/4 成功路径 ────────────────────────────────────────────────
        case = root / "case-ok"
        case.mkdir()
        app_data, gallery = fresh_dirs(case)
        env = base_env(ws, case, app_data, gallery, "ok")
        res = run_node(ws, "draw.mjs", env)

        record("成功路径：drawImage 返回图", bool(res.get("ok")), str(res.get("error", ""))[:160])
        gallery_files = sorted(gallery.glob("*"))
        record(
            "成功路径：图被拷进画廊",
            bool(gallery_files) and gallery_files[0].stat().st_size > 100,
            ",".join(p.name for p in gallery_files) or "画廊是空的",
        )
        record(
            "成功路径：mime 按文件头认成 image/jpeg",
            res.get("mimeType") == "image/jpeg" and res.get("usedReference") is False,
            "mimeType=%s usedReference=%s" % (res.get("mimeType"), res.get("usedReference")),
        )

        record_text = (case / "fake-agy-record.txt").read_text(encoding="utf-8") if (case / "fake-agy-record.txt").is_file() else ""
        record(
            "成功路径：子进程 env 带 AGY_CLI_DISABLE_AUTO_UPDATE=true",
            "AGY_CLI_DISABLE_AUTO_UPDATE=true" in record_text,
            record_text.strip().replace("\n", " | ")[:200] or "假 agy 没被调到",
        )
        home_line = next((ln for ln in record_text.splitlines() if ln.startswith("HOME=")), "")
        home_value = home_line.partition("=")[2]
        real_home = os.path.expanduser("~")
        record(
            "成功路径：HOME 指向临时目录（不是真的 HOME）",
            bool(home_value) and home_value != real_home and "/root" != home_value.rstrip("/"),
            "HOME=%s（真 HOME=%s）" % (home_value or "?", real_home),
        )
        record(
            "成功路径：画完临时 HOME 被删掉",
            not tmp_homes_left(root),
            "残留: %s" % (tmp_homes_left(root),) if tmp_homes_left(root) else "无残留",
        )

        # 工具层：execute() 要交回 text + image
        env_tool = dict(env)
        env_tool["ALBION_DRAW_DIR"] = str(case / "gallery-tool")
        (case / "gallery-tool").mkdir(exist_ok=True)
        tres = run_node(ws, "tool.mjs", env_tool)
        record(
            "工具层：execute() 交回 text + image block",
            bool(tres.get("ok")) and tres.get("hasImage") is True and "text" in (tres.get("types") or []),
            "types=%s hasImage=%s text=%r" % (tres.get("types"), tres.get("hasImage"), str(tres.get("text"))[:80]),
        )
        record(
            "工具层：文案是「画好了」而不是「画画失败」",
            "画好了" in str(tres.get("text") or "") and "画画失败" not in str(tres.get("text") or ""),
            str(tres.get("text"))[:120],
        )

        # ── 5 quota 报错 ───────────────────────────────────────────────────
        case = root / "case-quota"
        case.mkdir()
        app_data, gallery = fresh_dirs(case)
        qres = run_node(ws, "draw.mjs", base_env(ws, case, app_data, gallery, "quota"))
        qerr = str(qres.get("error") or "")
        record("quota：明确报额度用完", (not qres.get("ok")) and "额度用完" in qerr, qerr[:160])
        record("quota：画廊里没留图", not list(gallery.glob("*")), ",".join(p.name for p in gallery.glob("*")))
        record("quota：临时 HOME 被删掉", not tmp_homes_left(root), str(tmp_homes_left(root)))

        # ── 6 超时 ────────────────────────────────────────────────────────
        case = root / "case-timeout"
        case.mkdir()
        app_data, gallery = fresh_dirs(case)
        tres2 = run_node(ws, "draw.mjs", base_env(ws, case, app_data, gallery, "sleep", timeout_s="1"))
        terr = str(tres2.get("error") or "")
        record("超时：报超时并掐掉子进程", (not tres2.get("ok")) and "超时" in terr, terr[:160])
        record("超时：画廊里没留图", not list(gallery.glob("*")), ",".join(p.name for p in gallery.glob("*")))
        record("超时：临时 HOME 被删掉", not tmp_homes_left(root), str(tmp_homes_left(root)))

        # ── 7 什么都没产出 ────────────────────────────────────────────────
        case = root / "case-nothing"
        case.mkdir()
        app_data, gallery = fresh_dirs(case)
        nres = run_node(ws, "draw.mjs", base_env(ws, case, app_data, gallery, "nothing"))
        nerr = str(nres.get("error") or "")
        record("无产出：报「没给出图片」", (not nres.get("ok")) and "没给出图片" in nerr, nerr[:160])

        # ── 8 reference 在 agy 后端下明确拒绝 ──────────────────────────────
        case = root / "case-ref"
        case.mkdir()
        app_data, gallery = fresh_dirs(case)
        ref_img = case / "ref.jpg"
        ref_img.write_bytes(b"\xff\xd8\xff\xe0" + b"0" * 64)
        renv = base_env(ws, case, app_data, gallery, "ok")
        renv["DRAW_REFERENCE"] = str(ref_img)
        rres = run_node(ws, "draw.mjs", renv)
        rerr = str(rres.get("error") or "")
        record(
            "reference：agy 后端明确说不支持（不硬做）",
            (not rres.get("ok")) and "不支持参照图" in rerr,
            rerr[:160],
        )
    finally:
        # 只删自检自己的工作区；不要去扫 /tmp/albion-draw-*——那可能是生产里正在画的那一张
        shutil.rmtree(root, ignore_errors=True)

    passed = sum(1 for _, ok, _ in results if ok)
    total = len(results)
    print("\n%d/%d 通过" % (passed, total))
    return 0 if passed == total else 1


if __name__ == "__main__":
    sys.exit(main())
