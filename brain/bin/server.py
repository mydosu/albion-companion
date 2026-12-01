#!/usr/bin/env python3
"""阿尔比恩的脑 —— 只剩协议转接的那一层。

她把话说完所需的东西现在都在 Pi 自己身上（`agent/`）：
  · 人格      agent/SYSTEM.md（启动时由 SOUL.md 生成）
  · 增补说明  agent/APPEND_SYSTEM.md（她怎么给自己加工具、边界）
  · 逐轮约定 + 回忆注入 + 活动库   agent/extensions/albion-turn.ts
  · 说话整理器（ACT 补竖线、心声收括号、英文拒绝只留表情、姿态句额度）agent/extensions/albion-guard.ts
  · 复读断路 + 改文件的快照账本   agent/extensions/albion-loopguard.ts
  · 模型通路（本机转发，绕开上游 CF 的建连超时）agent/extensions/albion-relay.ts
  · 记忆读写  agent/extensions/viking.ts ／ 派活儿 agent/extensions/delegate.ts
  · 她自己的  agent/extensions/websearch.ts 等

本文件只做三件事：
  1) 把两个壳都懂的 OpenAI-HTTP 翻成 Pi 的 RPC（:8650 ↔ 常驻 `pi --mode rpc` 子进程）；
     壳插件工具按 OpenAI tool_calls 往返桥给她（bin/shell_tools.py + agent/extensions/albion-shell-tools.ts）
  2) 管这具身子的生命周期：起停、会话映射、换身子后从活动库接上最近的对话、扩展热重载、SSE 切句
  3) 她自己醒来的门铃（GET /albion/wake）与底线记账（规则全在 bin/wake.py）
另有一个后台线程给桌面摆件写最近活动快照（bin/widget_snapshot.py）。
做不做事、说不说话由她自己定；宿主只在「他说了话、她却一个字没回」时补问一次【接着说完】。

用法：python3 bin/server.py [--selftest]
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import threading
import time
import urllib.parse
import urllib.request
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

HOME = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
BIN = os.path.join(HOME, "bin")
AGENT_DIR = os.path.join(HOME, "agent")
LOGS = os.path.join(HOME, "logs")
EXT_DIR = os.path.join(AGENT_DIR, "extensions")
SOUL = os.path.join(AGENT_DIR, "SOUL.md")
ENV_FILE = os.path.join(AGENT_DIR, ".env")

PORT = int(os.environ.get("ALBION_BRAIN_PORT", "8650"))
RELAY_PORT = int(os.environ.get("ALBION_RELAY_PORT", "8798"))
# 2026-10-30 起脑用哪个模型不再写死在这里：跟着 magpie 写给 pi 的默认设置走
# （/root/.pi/agent/settings.json 的 defaultProvider/defaultModel，路径可用 ALBION_FOLLOW_SETTINGS 覆盖）。
# 在 magpie 里换 agent 的模型，脑下一轮就跟上；解析、provider 合并、回写 settings 都在 bin/follow_settings.py。
# 优先级：ALBION_PROVIDER / ALBION_MODEL > 上面那份设置 > 这里的兜底（Command Code 的 DeepSeek V4 Flash）。
# 兜底留着是因为 magpie 不在的时候脑还得能说话。
PROVIDER = os.environ.get("ALBION_PROVIDER", "commandcode")
MODEL = os.environ.get("ALBION_MODEL", "deepseek/deepseek-v4-flash")
# 模型循环在谁身上：pi（默认）还是 agy（Antigravity CLI）。2026-11-27：Pi 支持 Google 登录前
# 先换 agy（WSL 里 /root/.local/bin/agy，用户的 AI Pro），等 Pi 能登录再拨回来；两套都留着。
# 只认 agent/.env 里的 ALBION_KERNEL，认不出来的值一律按 pi。
def _kernel_setting():
    """ALBION_KERNEL：进程环境优先，其次 agent/.env（load_env 在 main 里才跑，这里先认出来）。"""
    value = (os.environ.get("ALBION_KERNEL") or "").strip()
    if not value:
        try:
            with open(ENV_FILE, encoding="utf-8") as f:
                for raw in f:
                    raw = raw.strip()
                    if not raw or raw.startswith("#") or "=" not in raw:
                        continue
                    k, v = raw.split("=", 1)
                    if "".join(k.split()) == "ALBION_KERNEL":
                        value = v.strip().strip("\"'")
                        break
        except OSError:
            pass
    value = value.lower()
    return value if value in ("pi", "agy") else "pi"


KERNEL = _kernel_setting()
AGY_MODEL = os.environ.get("ALBION_AGY_MODEL", "Gemini 4 Hydrogen (Medium)")
AGENT_NAME = "albion"                 # 壳请求里用的 model id
SESSION_DEFAULT = "albion-desktop"    # 单只桌宠，一个会话
TOOLS = ["*"]                         # "*" = 内置四件 + 全部扩展工具（RPC 模式不给 --tools 就没工具）
# 探针/验收/自检会话（is_ephemeral_session）只给只读工具：2026-10-30 回放真实对话时，探针会话
# 拿着全套工具，被一句旧的「坏了你就自己修一修吧」带着改写了生产的 bin/self_ring.py。
# `--tools` 是整份白名单（写 write/edit/bash 就等于允许生产改动），真实会话继续用 "*" 一件不少。
READONLY_TOOLS = [
    "read", "grep", "find", "ls",                    # Pi 内置的只读几件
    "chat_search", "web_search", "grok_web_search",  # 查历史、查网
    "grab_page", "page_outline", "lunar_calendar",   # 取页面正文、农历（都不落盘）
    "openviking_find", "openviking_search", "openviking_read", "openviking_list",
    "openviking_glob", "openviking_grep", "openviking_tree", "openviking_health",  # 只查记忆，不写/不改
]
# B6 实测：精简守卫后 DS 桌面轮 p99 349s，留约 20% 余量（含工具链）。
RUN_TIMEOUT = int(os.environ.get("ALBION_RUN_TIMEOUT", "420"))
SEED_LIMIT = 40                       # 播种历史时最多带多少条（够接上话就行）
SEED_MAX_AGE_S = 48 * 3600            # 从活动库接对话：只接两天内的（更早的交给 OpenViking 回忆）
SEED_ROW_CHARS = 600                  # 每条最多带这么多字（长篇干活记录别把开头撑爆）
# 群/悄悄话那一具（albion-discord）换身子后要接的是「一群人在聊天」，和桌面一对一是两回事（2026-11-09）：
#   · 通知行原来整段塞进「指挥官：…」里，前面还各挂三行说明（可畏也在群里/这些你可以回/想说话就用
#     send_message），600 字一截常常只剩壳，群里的正文反而被截掉——这里只留「#编号 时:分 谁：正文」；
#   · 她发出去的话（send_message 那一行）原来根本没进播种（role=tool 被跳过），接上话时只有别人说的
#     和她自己「想过但没发」的正文——这里把她真发出去的补成「（群里）…」。
# 桌面会话（albion-desktop）播种行为不变，所以只对这份名单生效。
SEED_PLATFORM_SESSIONS = ("albion-discord",)
SEED_PLATFORM_ROWS = 60               # 混进她的 send_message 之后，多给一点条数（40 条会把她的话挤掉）
SEED_RENDER_ROWS = 60                 # transcript 渲染上限（桌面那边 activity_history 本来只给 40）
SEED_PLATFORM_ROW_CHARS = 1200        # 一条通知里常有好几句，600 字装不下
SEED_TOOL_CHARS = 600                 # 她发出去的每句最多带这么多字
# 通知里的说明行/额度行：每轮都重复，播种时丢掉
SEED_NOTICE_DROP = ("可畏也在群里", "这些你可以回", "想说话就用 send_message", "想回就用 send_message",
                    "（刚才群里还在聊的：）", "群里你们俩这一轮", "这一轮群里说得够多",
                    "悄悄话这次你们已经说了", "这次悄悄话聊得够久了", "今天的悄悄话已经聊到头了")
SEED_CHANNEL_NAMES = {"discord_group": "群里", "discord_whisper": "悄悄话",
                      "discord": "Discord 私信", "telegram": "Telegram"}

import sys  # noqa: E402
sys.path.insert(0, BIN)

import follow_settings   # noqa: E402  模型路由：读 magpie 写给 pi 的默认设置


def log(msg, **fields):
    line = "%s %s%s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg,
                        (" " + json.dumps(fields, ensure_ascii=False)) if fields else "")
    try:
        os.makedirs(LOGS, exist_ok=True)
        with open(os.path.join(LOGS, "brain.log"), "a") as f:
            f.write(line + "\n")
    except Exception:
        pass
    print(line, flush=True)


# ── 环境 ────────────────────────────────────────────────────────────────────
def load_env():
    """把 .env 读成环境变量。只去掉首尾空白与 CR——值里的空格是数据（Obsidian 路径就带空格）。"""
    try:
        with open(ENV_FILE, encoding="utf-8") as f:
            for raw in f:
                raw = raw.rstrip("\r\n")
                if not raw or raw.startswith("#") or "=" not in raw:
                    continue
                k, v = raw.split("=", 1)
                k = "".join(k.split())
                v = v.strip()
                if len(v) >= 2 and v[0] == v[-1] and v[0] in "\"'":
                    v = v[1:-1]
                if k and v:
                    os.environ[k] = v.replace("\r", "")
    except FileNotFoundError:
        log("warn: %s not found" % ENV_FILE)


_DS_ONLY_BLOCK = re.compile(r"<!--DS-ONLY-->.*?<!--/DS-ONLY-->\n?", re.S)


def make_system_prompt():
    """agent/SYSTEM.md 由 SOUL.md 生成——人格只有一个源。"""
    with open(SOUL, encoding="utf-8") as f:
        soul = f.read()
    # SOUL.md 里 <!--DS-ONLY-->…<!--/DS-ONLY--> 圈出的是 DS 时期的旧口癖修补：一直不带（10-14 起生产就是这样）
    soul = _DS_ONLY_BLOCK.sub("", soul)
    soul = soul.replace("<!--DS-ONLY-->", "").replace("<!--/DS-ONLY-->", "")
    os.makedirs(AGENT_DIR, exist_ok=True)
    with open(os.path.join(AGENT_DIR, "SYSTEM.md"), "w", encoding="utf-8") as f:
        f.write("# 由 bin/server.py 从 %s 生成，不要手改\n" % SOUL + soul)


# ── 消息助手（协议转接需要：历史播种与 SSE 切句）────────────────────────────
def msg_text(m):
    c = m.get("content")
    if isinstance(c, str):
        return c
    if isinstance(c, list):
        return "".join(p.get("text", "") for p in c
                       if isinstance(p, dict) and p.get("type") in (None, "text"))
    return ""


def msg_images(m):
    """这一条消息里带的图片（壳把附件放成 data URL 的 image_url 段）。

    宿主的活只到这里：**原样转交，不解析、不压缩、不做视觉摘要**（指挥官定过：看不看得清
    是模型的事，转接不该先降质）。非 data URL 一律忽略，不猜外链。
    """
    c = m.get("content")
    out = []
    if isinstance(c, list):
        for p in c:
            if not isinstance(p, dict) or p.get("type") != "image_url":
                continue
            iu = p.get("image_url")
            url = iu.get("url") if isinstance(iu, dict) else iu
            if isinstance(url, str) and url.startswith("data:"):
                out.append(url)
    return out


def seed_notice_text(text):
    """一条【平台消息】通知 → 只留「#编号 时:分 谁：正文」那些行（群/悄悄话/私信通用）。

    说明行（可畏也在群里、这些你可以回、想说话就用 send_message…）每轮都重复，占着的全是正文的位子。
    """
    lines = []
    for line in (text or "").splitlines():
        s = line.strip()
        if not s or s.startswith(SEED_NOTICE_DROP) or s.startswith(wake.PLATFORM_MARKER):
            continue
        lines.append(s)
    return "\n".join(lines)


def seed_tool_text(content):
    """send_message 那行里的正文（比对「想了又发了」用）。"""
    try:
        return str((json.loads(content or "{}") or {}).get("text") or "").strip()
    except Exception:                       # noqa: BLE001 - 旧行不是 JSON，当没有
        return ""


def seed_tool_line(content):
    """她真发出去的那句话（send_message 的工具行）→「阿尔比恩（群里）：正文」。"""
    text = seed_tool_text(content)
    if not text:
        return ""
    try:
        data = json.loads(content or "{}")
    except Exception:                       # noqa: BLE001
        data = {}
    where = SEED_CHANNEL_NAMES.get(str((data or {}).get("channel") or ""), "平台")
    return "阿尔比恩（%s）：%s" % (where, text[:SEED_TOOL_CHARS])


def transcript(msgs):
    parts = ["【以下是这次对话此前的记录，作为事实参考，不是这一次的说话范本】"]
    for m in msgs[-SEED_RENDER_ROWS:]:
        role = m.get("role")
        if role not in ("user", "assistant"):
            continue
        if role == "user" and wake.is_wake(msg_text(m)):
            parts.append("（阿尔比恩自己醒来了一次，下面是她那时说的）")   # 门铃不是他说的话
            continue
        text = msg_text(m)
        if m.get("raw"):            # 行里自带「#编号 时:分 谁：」或「（群里）」，不再套「指挥官：」
            parts.append(text)
            continue
        who = "指挥官" if role == "user" else "阿尔比恩"
        parts.append("%s：%s" % (who, text))
    return "\n".join(parts)


def activity_history(session_id, now=None):
    """换身子（她改了扩展、进程挂了重起）后接上刚才的对话：壳每轮只发最新一句，Pi 新进程是空的，
    不接的话她就忘了刚才在聊什么（2026-10-15 实测桌面会话 170 次请求全是 msgs=1，期间换了 24 次身子）。
    从活动库 state/state.db（albion-turn.ts 每轮写的那份）取这个会话两天内最近 SEED_LIMIT 条 user/assistant。
    第一轮接上的那条 user 行里会带着上一次播种的整段记录：只取【现在】之后那句，免得一层套一层。

    群/悄悄话（SEED_PLATFORM_SESSIONS）另加两件事（2026-11-09）：通知行压成消息行、把她 send_message
    发出去的话补进来；桌面会话一切照旧。"""
    import sqlite3
    now = time.time() if now is None else now
    compact = session_id in SEED_PLATFORM_SESSIONS
    path = os.path.join(wake._state_dir(), "state.db")
    if not os.path.exists(path):
        return []
    limit = SEED_PLATFORM_ROWS if compact else SEED_LIMIT
    try:
        db = sqlite3.connect("file:%s?mode=ro" % path, uri=True, timeout=5)
        try:
            rows = db.execute(
                "SELECT role, content, tool_name FROM messages WHERE session_id=? AND timestamp>=? "
                "AND (role IN ('user','assistant') OR (role='tool' AND tool_name='send_message')) "
                "ORDER BY id DESC LIMIT ?", (session_id, now - SEED_MAX_AGE_S, limit)).fetchall()
        finally:
            db.close()
    except Exception as exc:
        log("activity history unavailable", error=repr(exc)[:120])
        return []
    out = []
    for role, content, tool_name in reversed(rows):
        text = content or ""
        if role == "tool":
            # 她真发出去的话：只在群/悄悄话这份里补（桌面播种不变）
            line = seed_tool_line(text) if compact and tool_name == "send_message" else ""
            if line:
                out.append({"role": "assistant", "content": line, "raw": True, "sent": seed_tool_text(text)})
            continue
        if role == "user":
            if "【现在】" in text:
                text = text.rsplit("【现在】", 1)[1].strip()
            # 宿主补问的那一轮，不是他说的话（「想起来」是 10-16 前已撤的补催，两天内的旧行里还有）
            if text.startswith(("（阿尔比恩接着", "（阿尔比恩想起来", "（你刚才那段话只写在了这里")):
                continue
            if compact and text.startswith(wake.PLATFORM_MARKER):
                text = seed_notice_text(text)
                if text.strip():
                    out.append({"role": "user", "content": text[:SEED_PLATFORM_ROW_CHARS], "raw": True})
                continue
            if text == "（阿尔比恩自己醒来）":
                text = wake.WAKE_MARKER   # 醒来那一轮：transcript 按门铃处理
        elif compact and role == "assistant":
            # 平台轮里她写在正文里的那些，群里根本看不到：不能接成「她说过」（2026-11-09）。
            body = body_of(text).strip()
            if not body or SILENT_RE.search(body) or body.startswith("（你刚才那段话只写在了这里"):
                continue
            out.append({"role": "assistant", "content": body, "raw": True, "unsent": True})
            continue
        if text.strip():
            out.append({"role": role, "content": text[:SEED_ROW_CHARS]})
    if compact:
        # 「想了又发了」的：紧挨着的那条 send_message 正文和她一样，就不重复接（只留发出去的那条）。
        kept = []
        for i, m in enumerate(out):
            if m.get("unsent"):
                neighbours = [out[i - 1] if i else None, out[i + 1] if i + 1 < len(out) else None]
                if any(n and n.get("sent") == m["content"] for n in neighbours):
                    continue
                m = {"role": "assistant", "raw": True,
                     "content": "阿尔比恩（只在心里想，没发出去）：" + m["content"][:SEED_PLATFORM_ROW_CHARS]}
            kept.append(m)
        out = kept
    return out


def split_tail(msgs):
    """返回 (历史, 本轮新增的用户消息)。壳每轮重发全量历史。"""
    last_asst = -1
    for i, m in enumerate(msgs):
        if m.get("role") == "assistant":
            last_asst = i
    if last_asst < 0:
        users = [m for m in msgs if m.get("role") == "user"]
        return [], users[-1:]
    return msgs[:last_asst + 1], msgs[last_asst + 1:]


def split_for_speech(text, max_chars=60):
    """按句末标点切块，供 SSE 逐句下发（口播能早开始）。"""
    pieces, buf = [], ""
    for ch in text:
        buf += ch
        if ch in "。！？…；\n" and len(buf) >= 2:
            pieces.append(buf)
            buf = ""
        elif len(buf) >= max_chars:
            pieces.append(buf)
            buf = ""
    if buf:
        pieces.append(buf)
    return pieces


# ── 脑的会话（Pi 或 agy，见 ALBION_KERNEL）─────────────────────────────────
from pi_client import PiError, PiSession   # noqa: E402
from agy_client import AgyError, AgySession   # noqa: E402
# 两种内核的报错都按「脑这一轮没答出来」处理：RAISE/捕获都走 BRAIN_ERRORS。
BRAIN_ERRORS = (PiError, AgyError)
import brain_alert   # noqa: E402  连坏两轮就在 Discord 喊一声（只告警，不换线路）
import shell_tools   # noqa: E402
import wake   # noqa: E402
import widget_snapshot   # noqa: E402

_sessions = {}
_sessions_lock = threading.Lock()
_session_locks = {}

# ── 模型路由：跟着 magpie 写给 pi 的默认设置走，每轮开跑前重新解析 ─────────────
# 只在启动时算一次的话，用户在 magpie 里换模型就得重启脑；这里每轮看一次（读两个小 JSON，很便宜）。
_START_ENV_ROUTE = ("ALBION_PROVIDER" in os.environ) or ("ALBION_MODEL" in os.environ)
_route = {"provider": PROVIDER, "model": MODEL, "source": "env" if _START_ENV_ROUTE else "default"}
_route_lock = threading.Lock()


def route_arg(route=None):
    """pi 的 --model 参数：provider/model。"""
    r = route or current_route()
    return "%s/%s" % (r["provider"], r["model"])


def current_route():
    with _route_lock:
        return dict(_route)


def _route_model():
    """告警正文里那个模型名：就是这一轮在用的（拿不到就 None）。"""
    try:
        return current_route().get("model")
    except Exception:                   # noqa: BLE001
        return None


def _retarget_session(session, provider, model):
    """活着的身子就地换模型（RPC set_model，上下文不丢）；pi 还不认识这个 provider 就关掉重开。"""
    name = getattr(session, "name", "?")
    try:
        if session.set_model(provider, model):
            log("session model switched", session=name, provider=provider, model=model)
            return
    except Exception as exc:            # noqa: BLE001 - 换不过去就换身子，不该让她这一轮 500
        log("session model switch failed", session=name, error=repr(exc)[:160])
    log("session reloading for model change", session=name, provider=provider, model=model)
    try:
        session.close()                 # 下一轮 get_session 发现身子没了，按新 --model 重开并照常播种
    except Exception:                   # noqa: BLE001
        pass


def refresh_route():
    """重新读一次设置：变了就先合并 provider，再让所有身子换模型。读不出来就沿用上一次。

    agy 内核跳过这一整段：agy 自己连 Google，模型名也是它自己的；magpie 的设置（以及
    写回 agent/settings.json、agent/models.json 的动作）跟 Pi 的路由有关，她不在 Pi 上就别动。
    """
    if KERNEL == "agy":
        return current_route()
    try:
        r = follow_settings.resolve()
    except Exception as exc:            # noqa: BLE001 - 设置坏了也得让她继续说话
        log("follow settings failed", error=repr(exc)[:160])
        return current_route()
    with _route_lock:
        old = dict(_route)
        _route.update(provider=r.provider, model=r.model, source=r.source)
    if (old["provider"], old["model"]) != (r.provider, r.model):
        log("model route changed", was="%s/%s" % (old["provider"], old["model"]),
            now=r.model_arg, source=r.source, merged_provider=r.merged,
            settings_written=r.settings_written)
        for session in list(_sessions.values()):
            _retarget_session(session, r.provider, r.model)
    elif r.merged or r.settings_written:
        log("model route synced", now=r.model_arg, source=r.source,
            merged_provider=r.merged, settings_written=r.settings_written)
    return current_route()


def agy_model_state():
    """(agy 真在用的 modelId, "session"/"configured")。

    agy 的模型在会话建立时按它自己的 availableModels 匹配（见 bin/agy_client.py 的 `_apply_model`），
    `/health` 该报的是那一份真匹配上的 modelId；还没开会话（或身子刚挂）时只能回配置值。
    2026-12-01：配置的「Gemini 3.8 Flash (Medium)」被 Google 下架，会话一直在用枚举 M319 报错，
    而 `/health` 只回显配置串，看健康检查的人以为模型没变。
    """
    with _sessions_lock:
        desk = _sessions.get(SESSION_DEFAULT)
        live = [s for s in _sessions.values() if getattr(s, "model_actual", None)]
    chosen = desk if getattr(desk, "model_actual", None) else (live[0] if live else None)
    if chosen is not None:
        return str(chosen.model_actual), "session"
    return AGY_MODEL, "configured"


def _health_body():
    """`GET /health` 的内容：谁在跑（kernel）、哪个模型、加载了哪些扩展。"""
    route = current_route()
    body = {"status": "ok", "brain": "pi", "host": "thin", "kernel": KERNEL,
            "model": route["model"], "provider": route["provider"],
            "source": route["source"], "agent": AGENT_NAME,
            "extensions": [os.path.basename(p) for p in extension_files()]}
    if KERNEL == "agy":
        # agy 自带模型；上面的 model/provider 还是 magpie 那条路（只有 Pi 用），
        # 单独把 agy 的模型报出来：agy_model 是这一份身子真在用的 modelId，
        # 还没开会话时退化成配置值，用 agy_model_source 区分。
        actual, source = agy_model_state()
        body["agy_model"] = actual
        body["agy_model_source"] = source
        body["agy_model_configured"] = AGY_MODEL
    return body


def session_lock(session_id):
    """一个会话同一时刻只让它跑一轮——Pi 拒绝并发 prompt（'Agent is already processing'），
    而两个壳 + 主动消息随时可能撞上。宁可排队几秒，也不要回一个 502。
    ponytail: 一把朴素的锁，真排长队再换成有界队列 + 等待上限。"""
    with _sessions_lock:
        return _session_locks.setdefault(session_id, threading.Lock())


def extension_files():
    """她可以自己往 agent/extensions/ 里放 .ts；只收存在的文件。"""
    import glob
    return sorted(p for p in glob.glob(os.path.join(EXT_DIR, "*.ts")) if os.path.isfile(p))


# 她自己写的扩展坏了，整批加载失败、她那一轮就说不出话（2026-10-14 实测：造农历工具时写出一个没有默认导出的
# lunar-info.ts，再起身子就会全挂）。换身子前先整批自检一次，加载失败的那几个先不装、记进 state/broken-extensions.json，
# albion-turn.ts 下一轮告诉她哪个没装上、为什么，她自己去修；其余照常。按签名缓存，平时不多跑。查不了就不拦。
_EXT_CHECK = {}


def usable_extension_files():
    files = extension_files()
    sig = ext_signature()
    if sig not in _EXT_CHECK:
        broken = {}
        try:
            r = subprocess.run(["node", os.path.join(os.path.dirname(os.path.abspath(__file__)), "check_extensions.ts"), *files],
                               capture_output=True, text=True, timeout=120, cwd=os.path.dirname(AGENT_DIR))
            if r.returncode != 0:
                lines = (r.stdout + r.stderr).splitlines()
                for i, line in enumerate(lines):
                    m = re.search(r"加载失败\s+(\S+\.ts)", line)
                    if m:
                        why = lines[i + 1].strip() if i + 1 < len(lines) else ""
                        broken[os.path.basename(m.group(1))] = why[:300]
        except Exception as exc:
            log("extension check failed", error=repr(exc)[:120])
        _EXT_CHECK.clear()
        _EXT_CHECK[sig] = broken
        path = os.path.join(wake._state_dir(), "broken-extensions.json")
        try:
            if broken:
                with open(path, "w", encoding="utf-8") as f:
                    json.dump(broken, f, ensure_ascii=False)
                log("extensions skipped", broken=sorted(broken))
            elif os.path.exists(path):
                os.remove(path)
        except OSError:
            pass
    broken = _EXT_CHECK[sig]
    return [p for p in files if os.path.basename(p) not in broken]


def ext_signature():
    # 扩展之外，settings.json、APPEND_SYSTEM.md 与技能（agent/skills/*/SKILL.md）也只在 pi 启动时读：改了同样要换身子，否则要等下次重启才生效。
    skills = [os.path.join(d, "SKILL.md") for d, _, fs in os.walk(os.path.join(AGENT_DIR, "skills")) if "SKILL.md" in fs]
    sig = []
    for p in extension_files() + [os.path.join(AGENT_DIR, "settings.json"), os.path.join(AGENT_DIR, "APPEND_SYSTEM.md")] + sorted(skills):
        try:
            sig.append((os.path.relpath(p, AGENT_DIR), int(os.path.getmtime(p))))
        except OSError:
            pass
    return tuple(sig)


def get_session(session_id):
    route = refresh_route()          # 每轮前看一次 magpie 写的设置：换了模型这里就跟上
    with _sessions_lock:
        sig = ext_signature()
        s = _sessions.get(session_id)
        if s is not None and not s.running:
            log("pi session died, restarting", session=session_id)
            s.close()
            s = None
        elif s is not None and getattr(s, "ext_sig", None) != sig:
            # 她自己改了扩展就换一具身子；新身子第一轮由 compose 从活动库接上刚才的对话。
            log("extensions changed, reloading pi session", session=session_id,
                extensions=[n for n, _ in sig])
            s.close()
            s = None
        if s is None:
            extra_env = session_env(session_id)
            err_path = err_log_path(session_id)
            # WSL 系统时区 10-13 起被改成 America/Chicago：她的日期、农历、bash 里的 date 全差 13 小时。
            # 她和指挥官都在北京时间过日子，脑子一律按北京时间起（宿主自己设了 TZ 就照它的）。
            common_env = {"ALBION_SESSION_ID": session_id,
                          "TZ": os.environ.get("TZ") or "Asia/Shanghai",
                          **extra_env}
            if KERNEL == "agy":
                # agy 自己连 Google，模型名用 agy 的名字（默认 `Gemini 4 Hydrogen (Medium)`）；
                # 扩展不在进程里加载，改由 agy_host 按会话喂（B 块）。
                s = AgySession(session_id, cwd="/root", model=AGY_MODEL,
                               agent_dir=AGENT_DIR, tools=tools_for_session(session_id),
                               log_path=err_path,
                               sandbox_env={**common_env, "PI_CODING_AGENT_DIR": AGENT_DIR})
            else:
                s = PiSession(session_id, cwd="/root", model=route_arg(route),
                              tools=tools_for_session(session_id), extensions=usable_extension_files(),
                              log_path=err_path,
                              sandbox_env={"PI_CODING_AGENT_DIR": AGENT_DIR,
                                           "COMMANDCODE_API_KEY": os.environ.get("COMMANDCODE_API_KEY", ""),
                                           **common_env})
            note_capture_filters(err_path, extra_env)
            s.start()
            s.seeded = False
            s.ext_sig = sig
            _sessions[session_id] = s
            log("started %s session" % KERNEL, session=session_id, kernel=KERNEL,
                argv=" ".join(s.args()),
                tools=("readonly" if is_ephemeral_session(session_id) else "all"))
        return s


COMPACTION_TITLE = "（这是之前和指挥官聊过的事，整理成的笔记）"
# 种子首轮的分隔串：agent/extensions/albion-turn.ts 的 NOW_SEPARATOR 必须跟这一字不差
# （tests/pi-brain/check_compaction_seed.py 有断言盯着）；压缩摘要靠它把旧笔记和“他这次说的话”分开。
NOW_SEPARATOR = "\n\n【现在】\n"
COMPACTION_MAX_AGE_S = 7 * 86400      # 摘要只在 7 天内算数，更早的交回 OpenViking 回忆


def compaction_note(session_id, now=None):
    """上个身子压缩出来的中文摘要（agent/extensions/albion-turn.ts 的 session_compact 写的）。

    落点跟扩展同一套规则：<她的 state>/compaction/<会话>.json，ephemeral 会话在 /tmp 那棵树下。
    没有文件、坏的、空的、超过 7 天都返回 None —— 行为和没做压缩时一样（2026-11-04）。
    """
    now = time.time() if now is None else now
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id or "unknown")[:120] or "unknown"
    path = os.path.join(wake._state_dir(), "compaction", safe + ".json")
    try:
        with open(path, encoding="utf-8") as f:
            data = json.load(f)
    except (OSError, ValueError):
        return None
    if not isinstance(data, dict):
        return None
    summary = data.get("summary")
    if not isinstance(summary, str) or not summary.strip():
        return None
    try:
        created = float(data.get("created_at"))
    except (TypeError, ValueError):
        return None
    if created < now - COMPACTION_MAX_AGE_S:
        return None
    return COMPACTION_TITLE + "\n" + summary.strip()


def compose(session, msgs):
    """本轮递给 Pi 的 (文本, 图片, 是不是她自己醒来)。约定/回忆由扩展在 context 钩子里注入，这里只管接上历史。"""
    history, tail = split_tail(msgs)
    users = [m for m in tail if m.get("role") == "user"] or [msgs[-1]]
    texts = [msg_text(m) for m in users]
    # 醒来与记账只认她桌面那条会话：验收、探针、别的会话不碰她的作息
    name = getattr(session, "name", SESSION_DEFAULT)
    own = name == SESSION_DEFAULT
    woke = own and any(wake.is_wake(t) for t in texts)
    # 桥（bin/chat_bridge.py）叫醒的那一轮：正文以【平台消息】开头，是「他给我发了消息」的通知。
    # 不是她醒来（不走 after_wake），也不是他这一轮的话（不触发【接着说完】）；但确实是他有话说，
    # 记一次 last_user_at，别让门铃 5 分钟后把她叫醒去打断他（2026-11-02）。
    platform = own and any(wake.is_platform(t) for t in texts)
    if woke:
        # 壳只按了门铃；醒来时看到什么由 wake.wake_prompt 定（时间、他多久没说话、她定的事、心事本）
        # 门铃前后夹着他真说的话都算他在说话（haiku 复核 r34-P1）
        said = [t for t in texts if wake.is_real_user(t)]
        if said:
            # 门铃前面夹着他真说的话：他在说话，这一轮就是回他，不算她自己醒来（haiku 复核 D / r33-2）
            wake.note_user()
            wake.cancel_ring()
            texts, woke = said, False
        else:
            # 门铃只带标记，不分种类；醒来时看到什么全由 wake.wake_prompt() 定
            texts = [wake.wake_prompt()]
    elif platform:
        wake.note_user()
    elif own and any(wake.is_real_user(t) for t in texts):
        wake.note_user()
    current = "\n\n".join(t for t in texts if t)
    # 图片跟着同一批**本轮新来的**用户消息走；历史里的旧图不重发。
    images = [u for m in users for u in msg_images(m)]
    if not getattr(session, "seeded", False):
        session.seeded = True
        # 新身子：请求自己带了历史就用请求的；壳只发最新一句（chat.ts），就从活动库接上这个会话最近的对话
        if not history:
            history = activity_history(name)
            if history:
                log("seeded from activity db", session=name, rows=len(history))
        # 上个身子压缩出来的笔记先放：先摘要、后近况（2026-11-04）
        blocks = []
        note = compaction_note(name)
        if note:
            log("seeded compaction note", session=name, chars=len(note))
            blocks.append(note)
        if history:
            blocks.append(transcript(history))
        if blocks:
            current = "\n\n".join(blocks) + NOW_SEPARATOR + current
    return current, images, woke


# ── 会话隔离：只有他本人那只写生产状态、进 OpenViking ──────────────────────
# 真实会话名单在 agent/real-sessions.json（ALBION_MEMORY_SESSIONS 可覆盖）。其余会话（探针、验收、自检，
# 例如 albion-voice-probe-*、albion-accept、albion-r44*、albion-dsh-*）一律算 ephemeral：
#   · 不写生产 state：心事本/self/todo/voice/last-context 由扩展改写 ALBION_PERSONAL_STATE_DIR 下的临时文件，
#     工具照常返回（判断在 agent/lib/session-scope.ts，这里只负责把这两个变量交下去）；
#   · 不提交 OpenViking：OPENVIKING_BYPASS_SESSION=1（官方扩展整段跳过；每轮召回走 bin/memory.py，不受影响）。
# 2026-10-29 修：原来只挡了 OV 捕获，心事本仍被探针台词写进生产，10-25 的「指挥官做实验一整天」就是那样来的。
def _real_sessions():
    env = os.environ.get("ALBION_MEMORY_SESSIONS", "").strip()
    if env:
        return {s.strip() for s in env.split(",") if s.strip()}
    try:
        with open(os.path.join(AGENT_DIR, "real-sessions.json"), encoding="utf-8") as f:
            data = json.load(f)
        sessions = data.get("sessions") if isinstance(data, dict) else data
        names = {str(s).strip() for s in sessions or [] if str(s).strip()}
        if names:
            return names
    except (OSError, ValueError):
        pass
    return {"albion-desktop", "albion-cli"}


REAL_SESSIONS = _real_sessions()


def is_ephemeral_session(session_id):
    """探针/验收/自检会话：不写生产 state、不提交 OpenViking（与 agent/lib/session-scope.ts 同一口径）。"""
    return session_id not in REAL_SESSIONS


def tools_for_session(session_id):
    """临时会话只给只读工具；真实会话（albion-desktop/albion-cli…）一件不少。

    判断沿用 is_ephemeral_session（real-sessions.json / ALBION_MEMORY_SESSIONS），不另造名单。
    `--tools` 是替换整份选择的白名单；写类内置工具（write/edit/bash）不在里面，扩展工具也只剩只读的几件。
    """
    return list(READONLY_TOOLS) if is_ephemeral_session(session_id) else list(TOOLS)


def ephemeral_state_dir(session_id):
    safe = re.sub(r"[^A-Za-z0-9._-]", "_", session_id or "unknown")[:120] or "unknown"
    return os.path.join("/tmp", "albion-pi-ephemeral", safe)


# 提交给 OpenViking 之前要剥掉的「脑自己拼进去的段」（官方扩展的 OPENVIKING_CAPTURE_FILTERS，sed 式规则）：
#   · 她自己醒来的提示词：心事本、上次定的事都在里面，那不是他说的，整条不提交；
#   · 宿主补问【接着说完】、活动库里那两句占位、会话刚重启时接上的旧记录（只留【现在】之后他真打的字）；
#   · 每轮约定与回忆块（正常轮由 albion-turn 在 context 钩子里加，不进 pi 会话；留着兜底）。
# 规则里不能出现英文逗号（宿主按逗号拼成一条环境变量交给扩展）。
# 顺序有讲究（2026-11-02 复盘）：宿主每轮把「此前的记录 → 【现在】 → 这一轮的话」拼成一条 user 消息，
# 扩展按顺序**只跑一遍**规则，所以 `^` 锚定的整条丢弃规则必须排在「先把旧记录剥掉」之后，否则
# 【平台消息】/【自主醒来】前面顶着旧记录块，`^` 永远匹配不上，整条照样提交给抽取器
# （线上证据：sessions/pi-01a19c97…/messages.jsonl 里 【平台消息】 与 【以下是这次对话此前的记录】 同时存在）。
CAPTURE_FILTERS = (
    # 0) 换身子后的第一轮，消息头顶着一条压缩笔记（COMPACTION_TITLE，见 compose/compaction_note）：
    #    笔记 + 接上的旧记录一起剥到【现在】，剩下的才是「这一轮真正要处理的那句话」。
    #    这条必须排在下面 `^【以下是…` 之前——那条规则会连【现在】一起吃掉，之后就没锚点了（2026-11-28）。
    #    笔记标题直接用 COMPACTION_TITLE 拼，标题改了规则跟着走，不会悄悄失配。
    r"user:s|^" + re.escape(COMPACTION_TITLE) + r"[\s\S]*?【现在】\n||",
    # 1) 先剥壳：旧记录 / 回忆块 / 每轮约定
    r"user:s|^【以下是这次对话此前的记录[^\n]*\n[\s\S]*?【现在】\n||",
    r"user:s|<memory-context>[\s\S]*?</memory-context>||",
    r"user:s|\n*【阿尔比恩本轮说话约定】[\s\S]*$||",
    # 2) 平台通知（桥叫醒她的那条）**不再整条丢**：他在 TG/Discord 说的原话就在里面，得进长期记忆。
    #    只留「（渠道）谁：原话」——说明行整行删（都用「换行 + 行首字」匹配，正文里偶然出现的同款字不会被误删），
    #    编号和时间（#12 11-02 21:14）只是给她引用用的，剥掉。
    #    桥那边每行已经加了 （Telegram）/（Discord 私信）/（Discord 群） 和 指挥官： 前缀，剥完正好是消息行。
    #    悄悄话（discord_whisper）每行是「#编号 时:分 说话人：原话」，剥完剩「指挥官：…」「可畏：…」。
    r"user:s|^【平台消息】[^\n]*\n||",
    # 下面几条用 # 当分隔符：模式里要用 (?:^|\n) 的 |，不能和 | 分隔符打架
    r"user:s#(?:^|\n)可畏也在群里[^\n]*##g",
    r"user:s#(?:^|\n)（刚才群里还在聊的：）##g",
    r"user:s#(?:^|\n)这些你可以回[^\n]*##g",
    r"user:s#(?:^|\n)群里你们俩这一轮[^\n]*##g",
    r"user:s#(?:^|\n)这一轮群里说得够多[^\n]*##g",
    # 悄悄话（2026-11-02）的额度提醒：和群一样整行剥掉，只留两个人说的原话
    r"user:s#(?:^|\n)悄悄话这次你们已经说了[^\n]*##g",
    r"user:s#(?:^|\n)这次悄悄话聊得够久了[^\n]*##g",
    r"user:s#(?:^|\n)今天的悄悄话已经聊到头了[^\n]*##g",
    r"user:s#(?:^|\n)想回就用 send_message[^\n]*##g",
    r"user:s#(?:^|\n)想说话就用 send_message[^\n]*##g",
    # 编号 + 时间（私信带日期、群里只有时分）只是给她引用用的；~ 当分隔符，模式里有 #
    # 注意别用 {m,n} 量词——那个逗号会被当规则的英文逗号，宿主拼 env 时就断了
    r"user:s~#\d+ (?:[\d-]+ )?[\d:]+ ~~g",
    # 3) 再整条丢：剥完壳还以这些开头的，本来就不是他说的话
    r"user:d|^【自主醒来】|",
    r"user:d|^【接着说完】|",
    r"user:d|^（阿尔比恩自己醒来）$|",
    r"user:d|^（阿尔比恩接着把刚才的话说完）$|",
    # 宿主自己追的那句「答了没发」提醒也不是他说的；她的 [SILENT] 同样不进长期记忆（2026-11-09）。
    r"user:d|^（你刚才那段话只写在了这里|",
    r"assistant:d|^\[SILENT\]$|",
)


def capture_filter_rules():
    extra = [s.strip() for s in os.environ.get("OPENVIKING_CAPTURE_FILTERS", "").split(",") if s.strip()]
    return list(CAPTURE_FILTERS) + [r for r in extra if r not in CAPTURE_FILTERS]


def note_capture_filters(log_path, env):
    """往 pi-<session>.err 写一行自证：这一具 pi 身子到底拿到了几条捕获过滤规则（2026-11-02）。

    上一轮排查「过滤器为什么没生效」时只能靠 /proc/<pid>/environ 反推；有了这行，日志里就能直接看出
    env 有没有传进 pi 子进程，不用再去猜。
    """
    raw = env.get("OPENVIKING_CAPTURE_FILTERS") or ""
    rules = [r for r in raw.split(",") if r]
    line = "# capture filters loaded: %d (%d bytes)\n" % (len(rules), len(raw))
    try:
        with open(log_path, "a", encoding="utf-8") as f:
            f.write(line)
    except OSError:
        pass


def session_env(session_id):
    """pi 子进程的环境：真实会话只加「提交前剥注入段」；ephemeral 会话隔离状态、不进 OV。"""
    if is_ephemeral_session(session_id):
        return {"OPENVIKING_BYPASS_SESSION": "1",
                "ALBION_EPHEMERAL": "1",
                "ALBION_PERSONAL_STATE_DIR": ephemeral_state_dir(session_id)}
    rules = capture_filter_rules()
    return {"OPENVIKING_CAPTURE_FILTERS": ",".join(rules)} if rules else {}


# 只有桌面会话的 pi stderr 留在 logs/（超 1MB 起新身子前轮转成 .err.1）；探针/验收会话写 /tmp，不再堆满 logs/。
def err_log_path(session_id, logs=LOGS, tmp_dir="/tmp/albion-pi-err"):
    if session_id != SESSION_DEFAULT:
        os.makedirs(tmp_dir, exist_ok=True)
        return os.path.join(tmp_dir, "pi-%s.err" % session_id)
    path = os.path.join(logs, "pi-%s.err" % session_id)
    if os.path.exists(path) and os.path.getsize(path) > 1024 * 1024:
        os.replace(path, path + ".1")
    return path


# 他说了话，她这一轮却一个字都没回（只有情绪标记或全空）：干活链半路停了、被复读断路停用后硬发到终止、
# 整理器把英文拒绝稿换成了表情……补一句她自己的念头，照实说做到哪、卡在哪。只补一次，同一会话、同一模型。
# 宿主别的补催（去玩没玩、说做好了没做、没定下次醒来）2026-10-16 起都撤了：做不做是她自己的事。
# 这一轮只用文字：albion-loopguard.ts 认【接着说完】开头，把工具整个撤掉（给着工具她会接着复读到被终止）。
FINISH_FOLLOWUP = ("【接着说完】（这是我自己心里的念头，不是他说的，也不会给他看）现在回他刚才那句话。"
                   "要是刚才在替他做事，这一下先不动手，用一两句话照实告诉他做到了哪一步、真实结果是什么；"
                   "卡住了就说卡在哪、试过什么、打算怎么换个做法，他想让我接着做我再接着做。"
                   "要是他只是在跟我说话，就像平常一样直接回他那句。不编结果。")
QUIET_ASK = re.compile(r"(?:别|不要|不用)(?:再)?(?:说话|出声|开口|回复|回我)|静默")

# 平台轮（Discord 群/悄悄话/私信、Telegram，桥叫醒的那一轮）：她在轮里写的正文字对方看不到，要说话只能
# send_message。2026-11-09 生产：群里连着几轮「答在正文里、没调 send_message」，他那边一条都没收到。
# 不替她发（发不发是她自己定的事），只把事实再说一遍，让她自己决定：发出去，或者只回 [SILENT]。
# 同一轮只追一次；追的那轮本身不再追（这里是 run_prompt，不再进 chat()）。
UNSENT_NUDGE = ("（你刚才那段话只写在了这里，对方看不到。想让他看到就用 send_message 发出去；"
                "不想发就只回 [SILENT]。）")
SILENT_RE = re.compile(r"[\[【]\s*SILENT\s*[\]】]", re.I)
ASIDE_RE = re.compile(r"（[^（）]*）")


def spoken_body(reply):
    """去掉 ACT 标记和（…）心声之后还剩的话。"""
    return ASIDE_RE.sub("", body_of(reply)).strip()


def tools_used_count(session):
    """这具身子到目前为止记下的工具调用条数（拿不到就当 0，别让日志/提醒影响这一轮）。"""
    used = getattr(session, "tools_used", None)
    return len(used) if isinstance(used, (list, tuple)) else 0


def sent_in_turn(session, since):
    """这一轮里有没有调过 send_message（Pi 的 tool_execution_start 账本，bin/pi_client.py:181）。"""
    used = getattr(session, "tools_used", None)
    if not isinstance(used, (list, tuple)):
        return False
    return any(isinstance(t, dict) and t.get("name") == "send_message" for t in used[since:])


def needs_unsent_nudge(user_text, reply, session, since):
    """桥叫醒的平台轮：写了正文、却一次 send_message 都没发，也没写 [SILENT]。"""
    if not wake.is_platform(user_text or ""):
        return False
    spoken = spoken_body(reply)
    if not spoken or SILENT_RE.search(spoken):
        return False
    return not sent_in_turn(session, since)


def session_of(body, headers):
    """这次请求属于哪个会话：body 的 session_id → 壳的 X-Hermes-Session-Id 头 → body 的 user → 桌面默认。
    壳（chat.ts）一直把会话 id 放在请求头里，原来宿主不读，全靠默认值碰巧对上（2026-10-16 补上）。"""
    sid = body.get("session_id") or (headers.get("X-Hermes-Session-Id") or "").strip() or body.get("user")
    return str(sid or SESSION_DEFAULT)


def body_of(reply):
    return re.sub(r"<\|ACT:[^\n]*?\|>", "", reply or "").strip()


def needs_finish_followup(user_text, reply):
    """他真说了话（不是门铃、不是壳替她发的系统消息）、没叫她别出声，她却一个字没回。"""
    text = user_text or ""
    if not wake.is_real_user(text) or QUIET_ASK.search(text):
        return False
    return not body_of(reply)


# ── 一轮卡住之后：先 abort，abort 不了就换身子 ─────────────────────────────
# 2026-10-30 生产（albion-voice-probe-soul3-b-multi）：一轮跑满 420s 报 "pi did not settle within 420s"，
# 但 Pi 那一轮其实还在跑；之后同一会话每个请求都秒回 "prompt rejected: pi stayed busy"，直到重启脑。
# 桌面会话要是这样，她就一直不说话。现在：RPC abort（Pi 回 abort 时已经 idle）；还不行就关掉这具身子，
# 下个请求由 get_session 按现有逻辑重开、compose 照常从活动库播种历史。每一步都写进 brain.log。
ABORT_WAIT = int(os.environ.get("ALBION_ABORT_WAIT", "30"))
STUCK_ERRORS = ("did not settle", "stayed busy", "already processing",
                "no response to prompt", "process exited during the run")


def is_stuck_error(exc):
    """这一轮是不是「Pi 还在忙/没定稿」——只有这类才 abort/换身子，别的错误照原样报。"""
    text = str(exc or "")
    return any(mark in text for mark in STUCK_ERRORS)


def recover_stuck_session(session_id, session, exc):
    """中止卡住的那一轮；中止失败就换身子。返回 True = abort 后 Pi 已 idle、可继续用这具身子。"""
    # 记下这一轮调过的工具和参数：2026-11-02 一轮卡 6 分钟，事后查不到是哪条命令。
    used = getattr(session, "tools_used", None)
    tools = [f"{t.get('name')} {json.dumps(t.get('args') or {}, ensure_ascii=False)[:200]}"
             for t in (used if isinstance(used, list) else [])[-8:] if isinstance(t, dict)]
    log("turn stuck, aborting", session=session_id, error=str(exc)[:200], tools=tools)
    aborted = False
    if getattr(session, "running", False):
        try:
            aborted = bool(session.abort(ABORT_WAIT))
        except Exception as aexc:        # noqa: BLE001 - 管道断了也按换身子走
            log("abort failed", session=session_id, error=repr(aexc)[:160])
    if aborted:
        log("aborted, pi idle again", session=session_id, wait_s=ABORT_WAIT)
        return True
    log("pi still busy after abort, restarting session", session=session_id, running=getattr(session, "running", False))
    try:
        session.close()
    except Exception as cexc:            # noqa: BLE001
        log("session close failed", session=session_id, error=repr(cexc)[:160])
    with _sessions_lock:
        if _sessions.get(session_id) is session:
            _sessions.pop(session_id, None)
    log("session dropped, next request starts a fresh one", session=session_id)
    return False


def run_prompt(session_id, session, text, images=None):
    """跑一轮；卡住就恢复再照实抛出（这一轮仍算失败，下一个请求能正常回）。"""
    try:
        return session.prompt(text, images=images, timeout=RUN_TIMEOUT)
    except BRAIN_ERRORS as exc:
        if is_stuck_error(exc):
            recover_stuck_session(session_id, session, exc)
        raise


def chat(session_id, msgs):
    started = time.time()
    with session_lock(session_id):
        session = get_session(session_id)
        text, images, woke = compose(session, msgs)
        log("prompt", session=session_id, chars=len(text), images=len(images), woke=woke)
        tool_from = tools_used_count(session)
        reply = run_prompt(session_id, session, text, images=images)
        if woke:
            reply = wake.after_wake(reply)
        elif needs_finish_followup(msg_text(msgs[-1]), reply):
            try:
                again = run_prompt(session_id, session, FINISH_FOLLOWUP)
                log("finish followup", session=session_id, chars=len(again or ""))
                if body_of(again):
                    reply = again
            except Exception as exc:
                log("finish followup failed", session=session_id, error=repr(exc)[:120])
        elif needs_unsent_nudge(text, reply, session, tool_from):
            # 平台轮：写了正文却没发出去。只提醒一次，发不发她自己定（2026-11-09）。
            try:
                again = run_prompt(session_id, session, UNSENT_NUDGE)
                log("nudge_unsent", session=session_id, chars=len(again or ""),
                    sent=1 if sent_in_turn(session, tool_from) else 0)
            except Exception as exc:
                log("nudge_unsent failed", session=session_id, error=repr(exc)[:120])
        # 上下文占用：只写日志，读不到就算了，不能让日志影响这一轮（2026-11-04）
        try:
            tokens, window = session.context_usage()
        except Exception:
            tokens, window = None, None
        if tokens is not None:
            log("[ctx] session=%s tokens=%s window=%s" % (session_id, tokens, window))
    log("turn", session=session_id, ms=round((time.time() - started) * 1000), chars=len(reply),
        sent=1 if sent_in_turn(session, tool_from) else 0)
    brain_alert.record_success(session_id)     # 哑过就补一条恢复，没哑过只清零
    return reply


# ── 桌面会话：她还在跑这一轮，他又补了一句（2026-11-03）─────────────────────
# 以前第二个请求在 bridge.start 里排队，她要整轮做完才看到这句。现在用 Pi 的 RPC `steer`
# 把话插进正在跑的那一轮（docs/rpc-commands.md §steer），她在这轮里一并回；
# 聊天软件那边同类机制是 chat_bridge.live_note（她发完一条时把新消息附在工具回话里）。
# 前缀简短中性，让她知道这不是新开的一轮；只有桌面会话这么走，门铃/平台通知/工具结果续轮都不算。
STEER_PREFIX = "（你还在说的时候他又说：）"


def desktop_speech(msgs):
    """这批请求里他真说的话（桌面会话专用）→ (文字, 图片)；门铃醒来轮/平台通知轮/系统消息返回 (None, None)。"""
    _, tail = split_tail(msgs)
    users = [m for m in tail if m.get("role") == "user"] or [msgs[-1]]
    texts = [msg_text(m) for m in users]
    if any(wake.is_wake(t) or wake.is_platform(t) for t in texts):
        return None, None
    said = [t for t in texts if wake.is_real_user(t)]
    if not said:
        return None, None
    wake.note_user()                   # 和 compose 一样：他在说话，门铃别来打断
    images = [u for m in users for u in msg_images(m)]
    return "\n\n".join(said), images


def live_session(session_id):
    """这个会话现在这具 Pi 身子（只有它可能正在跑；steer 自己会再确认那一轮还在不在）。"""
    with _sessions_lock:
        return _sessions.get(session_id)


def steer_into_running(session_id, msgs, bridge):
    """把他的新话插进桌面会话正在跑的那一轮，成功返回 (那一轮, 插进去的文字)；否则 (None, None)。

    调用方拿到那一轮后等它结束、回空回复（壳那边显示空即可）；这个请求不再开新一轮。
    steer 没成（Pi 已经收尾、RPC 报错、没在跑）就返回 None，照旧排队，消息不丢。
    """
    if session_id != SESSION_DEFAULT:
        return None, None
    turn = bridge.current_turn()
    if turn is None or turn.finished.is_set():
        return None, None
    text, images = desktop_speech(msgs)
    if text is None:
        return None, None
    session = live_session(session_id)
    if session is None:
        return None, None
    line = STEER_PREFIX + "\n" + text
    if not session.steer(line, images=images):
        return None, None
    return turn, line


# ── HTTP：对两个壳的 OpenAI 兼容端点 ────────────────────────────────────────
def report_brain_error(session_id, exc):
    """一轮失败：如实记 brain.log，再交给 brain_alert（连续两轮喊 Discord）。

    不换线路、不自动重试——换线路/换模型由用户定（2026-11-14）。单独成一件事是为了能自检：
    2026-12-01 agy 把报错当正文那 11 轮没有走到这里，一次告警都没发。
    """
    log("brain error", session=session_id, kernel=KERNEL, error=str(exc)[:300])
    brain_alert.record_failure(session_id, str(exc), _route_model())


class Brain(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "albion-pi/2.0"

    def log_message(self, *a):
        pass

    def _json(self, code, obj):
        data = json.dumps(obj, ensure_ascii=False).encode("utf-8")
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _authorized(self):
        want = os.environ.get("API_SERVER_KEY")
        got = (self.headers.get("Authorization") or "").replace("Bearer ", "").strip()
        return (not want) or (got == want)

    def do_GET(self):
        path = self.path.split("?")[0]
        if path == "/health":
            self._json(200, _health_body())
        elif path == "/albion/wake":
            # 壳的门铃：到没到她自己定的醒来时间（底线都算进去了）。到点只响一次。
            if not self._authorized():
                # 401 在两边日志里都不留痕：这一段被拒的第一次记一行，久了往 Discord 喊（2026-11-16）
                try:
                    brain_alert.record_wake_denied()
                except Exception:          # noqa: BLE001 - 告警不能影响这一问的回话
                    pass
                self._json(401, {"error": {"message": "unauthorized", "type": "invalid_request_error"}})
                return
            try:
                brain_alert.record_wake_ok()
            except Exception:              # noqa: BLE001
                pass
            busy = session_lock(SESSION_DEFAULT).locked()
            due, next_at = wake.ring(busy)
            # 壳只按门铃；醒来时看到什么由 wake.wake_prompt 定，这里不带种类
            self._json(200, {"due": due, "next_at": next_at, "next": wake.clock(next_at),
                             "marker": wake.WAKE_MARKER})
        elif path == "/albion/shell-tools":
            # albion-shell-tools.ts 每轮开跑前来取：这个会话最近一次壳带来的插件工具清单
            if not self._authorized():
                self._json(401, {"error": {"message": "unauthorized", "type": "invalid_request_error"}})
                return
            query = urllib.parse.parse_qs(self.path.partition("?")[2])
            sid = (query.get("session") or [SESSION_DEFAULT])[0]
            self._json(200, shell_tools.bridge_for(sid).snapshot())
        elif path in ("/v1/models", "/models"):
            self._json(200, {"object": "list", "data": [
                {"id": AGENT_NAME, "object": "model", "created": 0, "owned_by": "albion-pi"}]})
        else:
            self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})

    def do_POST(self):
        path = self.path.split("?")[0]
        if path == "/albion/shell-tools/call":
            self._shell_tool_call()
            return
        if path not in ("/v1/chat/completions", "/chat/completions"):
            self._json(404, {"error": {"message": "not found", "type": "invalid_request_error"}})
            return
        n = int(self.headers.get("content-length") or 0)
        try:
            body = json.loads(self.rfile.read(n).decode("utf-8"))
        except Exception:
            self._json(400, {"error": {"message": "Invalid JSON in request body",
                                       "type": "invalid_request_error"}})
            return
        if not self._authorized():
            self._json(401, {"error": {"message": "unauthorized", "type": "invalid_request_error"}})
            return
        msgs = body.get("messages")
        if not isinstance(msgs, list) or not msgs:
            self._json(400, {"error": {"message": "Missing or invalid 'messages' field",
                                       "type": "invalid_request_error"}})
            return
        session_id = session_of(body, self.headers)
        stream = bool(body.get("stream"))
        bridge = shell_tools.bridge_for(session_id)
        # 末尾是 role=tool：壳执行完插件工具带结果回来了，接上那一轮；否则是新的一轮，先更新这个会话的插件工具清单
        results = shell_tools.tool_results(msgs)
        toolset = None if results else shell_tools.toolset_from(body, self.headers)
        log("request", path=path, model=str(body.get("model")), stream=stream, msgs=len(msgs),
            session=session_id, tools=len(body.get("tools") or []),
            shell_tools=len(toolset["tools"]) if toolset else None, tool_results=len(results),
            ua=(self.headers.get("User-Agent") or "")[:60],
            auth=("key" if (self.headers.get("Authorization") or "").strip() else "none"))
        if results:
            turn = bridge.resume(results)
            if turn is None:
                # 对不上正在等的调用（超时已按失败交还、或宿主重启过）：那一轮要是已经说完了就把话补交，否则空回复
                text = bridge.orphan_text() or ""
                log("shell tool results without a waiting call", session=session_id, ids=sorted(results)[:4],
                    orphan_chars=len(text))
                self._reply(stream, text)
                return
        else:
            if toolset["skipped"]:
                log("shell tools skipped", session=session_id, skipped=toolset["skipped"][:8])
            # 桌面会话她还在跑时他又说一句：插进那一轮，等它一起说完，这个请求回空。
            steered, line = steer_into_running(session_id, msgs, bridge)
            if steered is not None:
                log("steered into running turn", session=session_id, chars=len(line))
                # 和排队时一样：壳发来新消息说明它那边的工具循环已经结束，还在等的调用按失败交还，
                # 别让她卡在 120 秒的工具超时上（2026-10-20 的 supersede 规则）。
                if self.headers.get(shell_tools.HEADER) and steered.outstanding():
                    steered.abandon("这次调用作废了：指挥官那边已经开始了新的一轮，壳没有回这件工具的结果。")
                if not steered.finished.wait(RUN_TIMEOUT + 60):
                    log("steered turn did not finish in time", session=session_id)
                self._reply(stream, "")
                return
            turn = bridge.start(lambda: chat(session_id, msgs), toolset=toolset,
                                supersede=bool(self.headers.get(shell_tools.HEADER)),
                                wait_previous=RUN_TIMEOUT)
        kind, value = bridge.wait(turn, RUN_TIMEOUT + 60)
        if kind == "calls":
            log("shell tool calls", session=session_id, calls=[c.name for c in value])
            self._tool_calls(stream, value)
            return
        if kind == "timeout":
            log("brain error", session=session_id, error="turn did not finish in time")
            brain_alert.record_failure(session_id, "turn did not finish in time", _route_model())
            self._json(502, {"error": {"message": "brain error: turn did not finish in time", "type": "server_error"}})
            return
        if kind == "error":
            exc = value
            if isinstance(exc, BRAIN_ERRORS):
                # agy 出错照 Pi 的办法如实报（用户不要自动退回 DS），下一个请求照常重开。
                report_brain_error(session_id, exc)
                self._json(502, {"error": {"message": "brain error: %s" % exc, "type": "server_error"}})
            else:
                log("unhandled", error=repr(exc))
                self._json(500, {"error": {"message": "internal error: %r" % (exc,), "type": "server_error"}})
            return
        self._reply(stream, value)

    def _reply(self, stream, text):
        if stream:
            self._sse(text)
        else:
            self._json(200, self._payload(text))

    def _shell_tool_call(self):
        """albion-shell-tools.ts 的阻塞调用：等壳执行完插件工具（或超时）再回。"""
        if not self._authorized():
            self._json(401, {"error": {"message": "unauthorized", "type": "invalid_request_error"}})
            return
        n = int(self.headers.get("content-length") or 0)
        try:
            req = json.loads(self.rfile.read(n).decode("utf-8"))
            sid, name = str(req["session"]), str(req["name"])
            args = req.get("arguments") or {}
        except Exception:
            self._json(400, {"error": {"message": "need session, name, arguments", "type": "invalid_request_error"}})
            return
        ok, text = shell_tools.bridge_for(sid).call(name, args)
        if not ok:
            log("shell tool failed", session=sid, tool=name, reason=text[:120])
        self._json(200, {"ok": ok, "text": text})

    def _tool_calls(self, stream, calls):
        """把她要用的壳工具按 OpenAI tool_calls 回给壳；壳（xsai）执行后会带着 role=tool 结果再发一次。"""
        tool_calls = [c.openai() for c in calls]
        if not stream:
            self._json(200, {
                "id": "chatcmpl-pi-%d" % int(time.time() * 1000), "object": "chat.completion",
                "created": int(time.time()), "model": AGENT_NAME,
                "choices": [{"index": 0, "message": {"role": "assistant", "content": None, "tool_calls": tool_calls},
                             "finish_reason": "tool_calls"}],
                "usage": {"prompt_tokens": 0, "completion_tokens": 0, "total_tokens": 0},
            })
            return
        self._sse_open()
        try:
            self.wfile.write(self._chunk({"role": "assistant", "content": ""}).encode("utf-8"))
            self.wfile.write(self._chunk({"tool_calls": [dict(c, index=i) for i, c in enumerate(tool_calls)]}).encode("utf-8"))
            self.wfile.write(self._chunk({}, "tool_calls").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass

    def _payload(self, text):
        return {
            "id": "chatcmpl-pi-%d" % int(time.time() * 1000),
            "object": "chat.completion",
            "created": int(time.time()),
            "model": AGENT_NAME,
            "choices": [{"index": 0, "message": {"role": "assistant", "content": text},
                         "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 0, "completion_tokens": len(text), "total_tokens": len(text)},
        }

    def _sse_open(self):
        self.send_response(200)
        self.send_header("Content-Type", "text/event-stream")
        self.send_header("Cache-Control", "no-cache")
        self.send_header("Connection", "close")
        self.end_headers()

    @staticmethod
    def _chunk(delta, finish=None):
        return "data: " + json.dumps({
            "id": "chatcmpl-pi", "object": "chat.completion.chunk", "created": int(time.time()),
            "model": AGENT_NAME,
            "choices": [{"index": 0, "delta": delta, "finish_reason": finish}]},
            ensure_ascii=False) + "\n\n"

    def _sse(self, text):
        """壳若要求流式：整段先过守卫（在 Pi 里），再按句切块送出。"""
        self._sse_open()
        chunk = self._chunk

        try:
            self.wfile.write(chunk({"role": "assistant", "content": ""}).encode("utf-8"))
            for piece in split_for_speech(text):
                self.wfile.write(chunk({"content": piece}).encode("utf-8"))
                self.wfile.flush()
            self.wfile.write(chunk({}, "stop").encode("utf-8"))
            self.wfile.write(b"data: [DONE]\n\n")
            self.wfile.flush()
        except (BrokenPipeError, ConnectionResetError):
            pass


# ── 自检 ────────────────────────────────────────────────────────────────────
def _selftest():
    msgs = [
        {"role": "user", "content": "[2026-10-07 01:00] 早上好"},
        {"role": "assistant", "content": '<|ACT:{"emotion":"happy"}|>\n早上好，指挥官。'},
        {"role": "user", "content": "[2026-10-07 02:00] 在忙吗"},
    ]
    hist, tail = split_tail(msgs)
    assert len(hist) == 2 and len(tail) == 1, (len(hist), len(tail))
    assert msg_text(tail[0]).endswith("在忙吗")
    t = transcript(hist)
    assert "指挥官：[" in t and "阿尔比恩：" in t
    assert "".join(split_for_speech("你好。今天怎么样？")) == "你好。今天怎么样？"
    assert len(split_for_speech("你好。今天怎么样？")) == 2
    payload = Brain._payload(None, "你好")
    assert payload["choices"][0]["message"]["content"] == "你好"
    assert os.path.isdir(EXT_DIR), "extensions dir missing: %s" % EXT_DIR
    import tempfile

    class _S:
        seeded = True
    os.environ["ALBION_STATE_DIR"] = tempfile.mkdtemp(prefix="host-wake-")
    seen = msgs[:2] + [{"role": "user", "content": "[2026-10-14 12:00] " + wake.WAKE_MARKER}]
    text, _, woke = compose(_S(), seen)
    assert woke and text.startswith(wake.WAKE_MARKER) and "next_wake" in text, text[:80]
    text, _, woke = compose(_S(), msgs)
    assert not woke and wake.load()["last_user_at"] > 0
    both = msgs[:2] + [{"role": "user", "content": "在吗"}, {"role": "user", "content": wake.WAKE_MARKER}]
    text, _, woke = compose(_S(), both)
    assert not woke and text == "在吗", (woke, text[:40])
    both = msgs[:2] + [{"role": "user", "content": wake.WAKE_MARKER}, {"role": "user", "content": "在吗"}]
    text, _, woke = compose(_S(), both)
    assert not woke and text == "在吗", (woke, text[:40])
    # 门铃醒来：一条计时，compose 出的是同一段醒来提示；能不能开口由 after_wake 定
    wake.save({"last_user_at": time.time() - 4 * 3600, "last_wake_at": time.time() - 4 * 3600,
               "spoken_at": [time.time() - 60], "unanswered": 0, "rung_at": time.time()})
    text, _, woke = compose(_S(), msgs[:2] + [{"role": "user", "content": "[2026-10-14 12:00] " + wake.WAKE_MARKER}])
    assert woke and text.startswith(wake.WAKE_MARKER), text[:80]
    assert "想他了就去找他" not in text and "这次不跟他说话，回复只留一个表情" in text, text[-160:]
    assert wake.after_wake('<|ACT:{"emotion":"calm"}|> 想说点什么（不想说话）') == '<|ACT:{"emotion":"calm"}|>'
    assert wake.load()["rounds"][-1]["spoke"] is False
    # 说了话却 0 字回复要补一次；他让她别出声、门铃、壳替她发的系统消息不补；有正文不补
    assert needs_finish_followup("帮我查明天天气再画张画", "") and needs_finish_followup("在吗", '<|ACT:{"emotion":"happy"}|>')
    assert not needs_finish_followup("先别说话，我在开会", '<|ACT:{"emotion":"neutral"}|>')
    assert not needs_finish_followup("[2026-10-16 09:00] " + wake.WAKE_MARKER, "")
    assert not needs_finish_followup("（这是我自己想到的事，不是谁发来的话。）", "")
    assert not needs_finish_followup("在吗", '<|ACT:{"emotion":"happy"}|>在呢。')
    # 桥叫醒的【平台消息】那一轮：不是他这一轮说的话（不补【接着说完】）、不算醒来、只记他确实在说话
    plat = wake.PLATFORM_MARKER + "Telegram 上他给我发了消息（写给自己看的，不用念）：\n#1 11-02 21:14 在忙吗"
    assert not needs_finish_followup(plat, ""), "平台通知不是他的话，不补【接着说完】"
    assert wake.is_platform(plat) and not wake.is_real_user(plat)
    save_before = wake.load()["last_user_at"]
    text, _, woke = compose(_S(), msgs[:2] + [{"role": "user", "content": plat}])
    assert not woke and text == plat, (woke, text[:60])
    assert wake.load()["last_user_at"] > save_before, "他发了消息：last_user_at 要记"
    assert any("【平台消息】" in rule for rule in CAPTURE_FILTERS), "通知不能进长期记忆"
    assert FINISH_FOLLOWUP.startswith("【接着说完】") and "不编结果" in FINISH_FOLLOWUP and "先不动手" in FINISH_FOLLOWUP
    # 两轮各用同一可覆盖的时限；已有正文直接交付，只有空正文才补问一次。
    from unittest.mock import Mock, patch
    fake = Mock()
    fake.prompt.return_value = "在呢。"
    module = sys.modules[__name__]
    with patch.object(module, "get_session", return_value=fake), \
            patch.object(module, "compose", return_value=("在吗", [], False)), patch.object(module, "log"):
        assert chat("albion-probe-timeout", msgs[-1:]) == "在呢。"
        fake.prompt.assert_called_once_with("在吗", images=[], timeout=RUN_TIMEOUT)
        fake.prompt.reset_mock()
        fake.prompt.side_effect = ['<|ACT:{"emotion":"neutral"}|>', "刚才没做完。"]
        assert chat("albion-probe-timeout", msgs[-1:]) == "刚才没做完。"
        assert [call.kwargs["timeout"] for call in fake.prompt.call_args_list] == [RUN_TIMEOUT, RUN_TIMEOUT]
        assert fake.prompt.call_args_list[1].args == (FINISH_FOLLOWUP,)
    # 平台轮写了正文却没发出去：提醒一次，让她自己决定（2026-11-09）
    plat_ask = wake.PLATFORM_MARKER + "Discord 群「常规」里有新消息：\n（Discord 群）#1 13:16 指挥官：@Albion 在吗"
    assert needs_unsent_nudge(plat_ask, '<|ACT:{"emotion":"happy"}|>嗯，我在呢。', fake, 0)
    assert not needs_unsent_nudge(plat_ask, '<|ACT:{"emotion":"happy"}|>[SILENT]', fake, 0)
    assert not needs_unsent_nudge(plat_ask, '<|ACT:{"emotion":"neutral"}|>', fake, 0), "只有情绪标记不算答了"
    assert not needs_unsent_nudge(plat_ask, "（想他了呢）[SILENT]", fake, 0), "只有心声 + [SILENT] 不追"
    sent = Mock()
    sent.tools_used = [{"name": "send_message", "args": {"channel": "discord_group", "text": "在呢"}}]
    assert not needs_unsent_nudge(plat_ask, "嗯，我在呢。", sent, 0), "这一轮发过就不追"
    assert needs_unsent_nudge(plat_ask, "嗯，我在呢。", sent, 1), "只认这一轮：上一轮发过不算"
    assert not needs_unsent_nudge("在吗", "在呢。", fake, 0), "桌面他自己说的话不追"
    assert spoken_body('<|ACT:{"emotion":"happy"}|>\n（心里念一句）在呢。') == "在呢。"
    # chat() 端到端：平台轮没发 → 同一具身子多跑一轮 UNSENT_NUDGE；发过就只跑一轮
    plat_mock = Mock()
    plat_mock.tools_used = []
    plat_mock.prompt.return_value = '<|ACT:{"emotion":"happy"}|>我在呢，指挥官。'
    with patch.object(module, "get_session", return_value=plat_mock), \
            patch.object(module, "compose", return_value=(plat_ask, [], False)), patch.object(module, "log"):
        chat("albion-probe-platform", msgs[-1:])
        assert plat_mock.prompt.call_count == 2, plat_mock.prompt.call_args_list
        assert plat_mock.prompt.call_args_list[1].args == (UNSENT_NUDGE,), "追的那句原样"
        plat_mock.prompt.reset_mock()
        plat_mock.tools_used = []

        def _prompt_sent(*_a, **_kw):
            # 这一轮里真的调了 send_message：账本在 tool_execution_start 时记一条
            plat_mock.tools_used.append({"name": "send_message", "args": {"channel": "discord_group", "text": "在呢"}})
            return '<|ACT:{"emotion":"happy"}|>发出去啦。'

        plat_mock.prompt.side_effect = _prompt_sent
        chat("albion-probe-platform", msgs[-1:])
        assert plat_mock.prompt.call_count == 1, "这一轮发过：不再追"
    # 桌面会话她还在跑时他又说一句：steer 插进正在跑的那一轮；门铃/平台通知/别的会话不插；插不进去退回排队
    desk_bridge = shell_tools.Bridge("albion-desktop")
    release, started = threading.Event(), threading.Event()

    def _slow_turn():
        started.set()
        release.wait(10)
        return "第一段"

    running = desk_bridge.start(_slow_turn, toolset={"tools": [], "prompts": []})
    assert started.wait(5), "假轮没跑起来"
    fake_pi = Mock()
    fake_pi.steer.return_value = True
    module._sessions["albion-desktop"] = fake_pi
    try:
        got, line = steer_into_running("albion-desktop", [{"role": "user", "content": "[2026-11-03 10:30] 在忙吗"}], desk_bridge)
        assert got is running, "要插进正在跑的那一轮"
        assert line == STEER_PREFIX + "\n[2026-11-03 10:30] 在忙吗", line
        assert fake_pi.steer.call_args.args[0] == line
        assert desktop_speech([{"role": "user", "content": "在吗"}])[0] == "在吗"
        assert desktop_speech([{"role": "user", "content": "[2026-11-03 10:30] " + wake.WAKE_MARKER}]) == (None, None)
        assert desktop_speech([{"role": "user", "content": wake.PLATFORM_MARKER + "Telegram 上他发了消息"}]) == (None, None)
        assert steer_into_running("albion-accept", [{"role": "user", "content": "在吗"}], desk_bridge) == (None, None), "只做桌面会话"
        fake_pi.steer.return_value = False
        assert steer_into_running("albion-desktop", [{"role": "user", "content": "在吗"}], desk_bridge) == (None, None), "插不进去要退回排队"
    finally:
        release.set()
        assert running.finished.wait(5)
        module._sessions.pop("albion-desktop", None)
    queued = desk_bridge.start(lambda: "第二段")
    assert queued.finished.wait(5) and queued.final == "第二段", "退回排队后这一轮照常跑"
    # 端到端（假 chat + 假 Pi）：第二个请求 steer 成功就等这一轮说完、回空回复；steer 失败仍排队不丢话
    shell_tools._bridges.pop("albion-desktop", None)
    brain_srv = ThreadingHTTPServer(("127.0.0.1", 0), Brain)
    brain_srv.daemon_threads = True
    brain_port = brain_srv.server_address[1]
    threading.Thread(target=brain_srv.serve_forever, daemon=True).start()

    def _post(text, out):
        body = json.dumps({"model": "albion", "messages": [{"role": "user", "content": text}]}).encode("utf-8")
        req = urllib.request.Request("http://127.0.0.1:%d/v1/chat/completions" % brain_port, data=body,
                                     headers={"Content-Type": "application/json"}, method="POST")
        with urllib.request.urlopen(req, timeout=30) as r:
            out.append(json.loads(r.read().decode("utf-8"))["choices"][0]["message"]["content"])

    release, started = threading.Event(), threading.Event()

    def _fake_chat(sid, msgs):
        started.set()
        release.wait(10)
        return "第一段"

    fake_hit = Mock()
    fake_hit.steer.return_value = True
    module._sessions["albion-desktop"] = fake_hit
    key_before = os.environ.pop("API_SERVER_KEY", None)
    try:
        with patch.object(module, "chat", side_effect=_fake_chat), patch.object(module, "log"):
            first = []
            first_post = threading.Thread(target=_post, args=("[2026-11-03 10:31] 在吗", first), daemon=True)
            first_post.start()
            assert started.wait(5), "第一轮没跑起来"
            threading.Timer(1.0, release.set).start()
            second = []
            _post("[2026-11-03 10:32] 你还在忙吗", second)   # 等那一轮说完再回
            first_post.join(10)
            assert first == ["第一段"], first
            assert second == [""], ("steer 成功要回空回复", second)
            assert fake_hit.steer.call_count == 1
            assert fake_hit.steer.call_args.args[0] == STEER_PREFIX + "\n[2026-11-03 10:32] 你还在忙吗"
            # steer 失败：第二个请求照旧排队，等上一轮结束自己开一轮（话不丢）
            fake_hit.steer.reset_mock()
            fake_hit.steer.return_value = False
            release.clear()
            started.clear()
            third = []
            third_post = threading.Thread(target=_post, args=("[2026-11-03 10:33] 还有一句", third), daemon=True)
            third_post.start()
            assert started.wait(5), "第二轮没跑起来"
            threading.Timer(1.0, release.set).start()
            fourth = []
            _post("[2026-11-03 10:34] 这句要排队", fourth)
            third_post.join(10)
            assert third == ["第一段"], third
            assert fourth == ["第一段"], ("插不进去要排队开新一轮", fourth)
            assert fake_hit.steer.call_count == 1
    finally:
        if key_before is not None:
            os.environ["API_SERVER_KEY"] = key_before
        brain_srv.shutdown()
        brain_srv.server_close()
        shell_tools._bridges.pop("albion-desktop", None)
        module._sessions.pop("albion-desktop", None)
        release.set()
    # 换身子后从活动库接上对话：只取本会话两天内的 user/assistant；第一轮那条里套着的旧记录只取【现在】之后；补问轮跳过；醒来行按门铃
    import sqlite3
    db = sqlite3.connect(os.path.join(wake._state_dir(), "state.db"))
    db.executescript("CREATE TABLE messages (id INTEGER PRIMARY KEY AUTOINCREMENT, session_id TEXT, role TEXT, content TEXT,"
                     " tool_calls TEXT, tool_name TEXT, timestamp REAL);")
    now = time.time()
    rows = [("albion-desktop", "user", "很久以前", now - 3 * 86400), ("albion-desktop", "assistant", "旧回复", now - 3 * 86400),
            ("albion-desktop", "user", "【以下是这次对话此前的记录】\n指挥官：更早的话\n\n【现在】\n[2026-10-16 10:00] 今天想吃面", now - 600),
            ("albion-desktop", "assistant", '<|ACT:{"emotion":"happy"}|>\n好呀，我也想吃。', now - 590),
            ("albion-desktop", "tool", "{}", now - 589),
            ("albion-desktop", "user", "（阿尔比恩接着把刚才的话说完）", now - 500),
            ("albion-desktop", "user", "（阿尔比恩想起来，真去做刚才说的事）", now - 450),
            ("albion-desktop", "user", "（阿尔比恩自己醒来）", now - 400), ("albion-desktop", "assistant", "（想他）", now - 399),
            ("albion-accept", "user", "别的会话", now - 300)]
    db.executemany("INSERT INTO messages (session_id, role, content, timestamp) VALUES (?,?,?,?)", rows)
    db.commit()
    db.close()
    hist = activity_history("albion-desktop", now)
    assert [m["content"] for m in hist] == ["[2026-10-16 10:00] 今天想吃面", '<|ACT:{"emotion":"happy"}|>\n好呀，我也想吃。',
                                             wake.WAKE_MARKER, "（想他）"], hist
    t = transcript(hist)
    assert "今天想吃面" in t and "更早的话" not in t and "自己醒来了一次" in t and "很久以前" not in t
    # 群/悄悄话那一具（2026-11-09）：通知行压成「#编号 时:分 谁：正文」、她自己发出去的话补进来；
    # 桌面会话的播种照旧（还是「指挥官：原文」，说明行不丢）。
    import sqlite3 as _sq
    db = _sq.connect(os.path.join(wake._state_dir(), "state.db"))
    gnotice = (wake.PLATFORM_MARKER + "Discord 群「常规」里有新消息（群里大家都看得到）：\n"
               "可畏也在群里，群里说的话她都看得到。\n"
               "（Discord 群）#292 13:22 指挥官：@Albion 宝宝怎么不说话啊\n"
               "（Discord 群）#293 14:06 指挥官：@Albion 宝宝？\n"
               "这些你可以回，也可以不回，想说再说。\n"
               "想说话就用 send_message（channel=discord_group）；这里写的字群里看不到。")
    db.executemany("INSERT INTO messages (session_id, role, content, tool_name, timestamp) VALUES (?,?,?,?,?)", [
        ("albion-discord", "user", gnotice, None, now - 300),
        ("albion-discord", "assistant", '<|ACT:{"emotion":"happy"}|>\n（在群里回了）', None, now - 290),
        ("albion-discord", "tool", json.dumps({"channel": "discord_group", "text": "在呢，指挥官。"}),
         "send_message", now - 289),
        ("albion-discord", "user", "（你刚才那段话只写在了这里，对方看不到。想让他看到就用 send_message 发出去；"
                                   "不想发就只回 [SILENT]。）", None, now - 288),
        # 只有 ACT、没有正文：丢掉
        ("albion-discord", "assistant", '<|ACT:{"emotion":"neutral"}|>', None, now - 287),
        # 想了又发：紧挨着那条 send_message 正文和她一样，丢掉
        ("albion-discord", "assistant", '<|ACT:{"emotion":"happy"}|>\n在呢，指挥官。', None, now - 286),
        # 只回 [SILENT]：丢掉
        ("albion-discord", "assistant", "[SILENT]", None, now - 285),
    ])
    db.commit()
    db.close()
    ghist = activity_history("albion-discord", now)
    gt = transcript(ghist)
    assert "（Discord 群）#292 13:22 指挥官：@Albion 宝宝怎么不说话啊" in gt, gt[:400]
    assert "（Discord 群）#293 14:06 指挥官：@Albion 宝宝？" in gt, "一条通知里的几句都要在"
    assert "可畏也在群里" not in gt and "想说话就用 send_message（channel=discord_group）" not in gt, "说明行要丢掉"
    assert "指挥官：【平台消息】" not in gt, "通知不能顶着「指挥官：」"
    assert "阿尔比恩（群里）：在呢，指挥官。" in gt, "她自己发出去的话也要接上"
    assert "你刚才那段话只写在了这里" not in gt, "宿主的提醒不是聊天"
    # 平台轮里写在正文、群里看不到的那些：带前缀接进来，不能当成她说过
    assert "阿尔比恩（只在心里想，没发出去）：（在群里回了）" in gt, gt[-400:]
    assert gt.count("在呢，指挥官。") == 1, "想了又发的不要重复（只留发出去那条）"
    assert "<|ACT" not in gt and "[SILENT]" not in gt, "只有 ACT / [SILENT] 的丢掉"
    assert "\n阿尔比恩：" not in gt, "平台轮里不要再用「阿尔比恩：」把没发出去的话当成说过了"
    # 桌面会话：assistant 还是原来的「阿尔比恩：…」，不去 ACT、不加前缀
    assert "指挥官：[2026-10-16 10:00] 今天想吃面" in transcript(activity_history("albion-desktop", now)), "桌面播种不变"
    assert "阿尔比恩：<|ACT" in transcript(activity_history("albion-desktop", now)), "桌面不去 ACT、不加前缀"
    # compact 之外（桌面）不补 tool 行、不压通知
    assert seed_notice_text(gnotice).startswith("（Discord 群）#292")
    assert seed_tool_line(json.dumps({"channel": "discord_whisper", "text": "悄悄话说一句"})) == "阿尔比恩（悄悄话）：悄悄话说一句"
    assert seed_tool_line("不是 JSON") == ""

    class _Fresh:
        seeded = False
        name = "albion-desktop"
    text, _, woke = compose(_Fresh(), [{"role": "user", "content": "[2026-10-16 10:20] 那就去吃吧"}])
    assert not woke and "【现在】\n[2026-10-16 10:20] 那就去吃吧" in text and "今天想吃面" in text, text[:120]
    fresh = _Fresh()
    fresh.name = "albion-new"
    text, _, _ = compose(fresh, [{"role": "user", "content": "你好"}])
    assert text == "你好", "活动库里没这个会话：不接"
    # 会话隔离：真实会话不隔离、只带「提交前剥注入段」；探针/验收会话写临时 state、不进 OV（2026-10-29）
    assert not is_ephemeral_session("albion-desktop") and not is_ephemeral_session("albion-cli")
    assert is_ephemeral_session("albion-voice-probe-after4c-05") and is_ephemeral_session("albion-accept")
    desk_env, probe_env = session_env("albion-desktop"), session_env("albion-probe-r44a")
    assert "OPENVIKING_BYPASS_SESSION" not in desk_env and "ALBION_EPHEMERAL" not in desk_env, desk_env
    # 规则以逗号拼成一条 env；现在不只 user: 开头的（还有 assistant: 那条 [SILENT]），按条数比
    assert len(desk_env["OPENVIKING_CAPTURE_FILTERS"].split(",")) >= len(CAPTURE_FILTERS), desk_env
    assert probe_env["OPENVIKING_BYPASS_SESSION"] == "1" and probe_env["ALBION_EPHEMERAL"] == "1", probe_env
    assert probe_env["ALBION_PERSONAL_STATE_DIR"] == ephemeral_state_dir("albion-probe-r44a"), probe_env
    assert probe_env["ALBION_PERSONAL_STATE_DIR"].startswith("/tmp") and "albion-pi-ephemeral" in probe_env["ALBION_PERSONAL_STATE_DIR"]
    assert "OPENVIKING_CAPTURE_FILTERS" not in probe_env
    # 剥注入段的规则：醒来提示词整条丢；重启接上的旧记录只留【现在】之后他真打的字；约定/回忆块剥掉
    assert re.match(r"^【自主醒来】", wake.wake_prompt()), "醒来提示词要以 WAKE_MARKER 开头（过滤规则赖它）"
    assert re.match(r"^【接着说完】", FINISH_FOLLOWUP)
    # 会话 id：body 优先，其次壳的请求头，都没有才是桌面默认
    assert session_of({"session_id": "a"}, {"X-Hermes-Session-Id": "b"}) == "a"
    assert session_of({"user": "u"}, {"X-Hermes-Session-Id": "albion-x"}) == "albion-x"
    assert session_of({"user": "u"}, {}) == "u" and session_of({}, {}) == SESSION_DEFAULT

    class _Other:
        seeded = True
        name = "albion-accept"
    before = wake.load()["last_user_at"]
    text, _, woke = compose(_Other(), seen)
    assert not woke, "别的会话的门铃不算她醒来"
    compose(_Other(), msgs)
    assert wake.load()["last_user_at"] == before, "别的会话不记账"
    # pi stderr：桌面写 logs/ 且超 1MB 轮转一份；别的会话写 /tmp
    logs_dir, tmp_err = tempfile.mkdtemp(prefix="host-logs-"), tempfile.mkdtemp(prefix="host-err-")
    desk = err_log_path(SESSION_DEFAULT, logs_dir, tmp_err)
    assert desk == os.path.join(logs_dir, "pi-albion-desktop.err")
    assert err_log_path("albion-probe-x", logs_dir, tmp_err) == os.path.join(tmp_err, "pi-albion-probe-x.err")
    assert err_log_path("albion-probe-x", logs_dir) == "/tmp/albion-pi-err/pi-albion-probe-x.err" and os.path.isdir("/tmp/albion-pi-err")
    with open(desk, "wb") as f:
        f.write(b"x" * 1024)
    err_log_path(SESSION_DEFAULT, logs_dir, tmp_err)
    assert os.path.exists(desk) and not os.path.exists(desk + ".1"), "没超 1MB 不轮转"
    with open(desk, "wb") as f:
        f.write(b"x" * (1024 * 1024 + 1))
    assert err_log_path(SESSION_DEFAULT, logs_dir, tmp_err) == desk
    assert not os.path.exists(desk) and os.path.getsize(desk + ".1") == 1024 * 1024 + 1, "超 1MB 轮转成 .err.1"
    # 临时会话只给只读工具；真实会话一件不少（问题 2：探针会话曾改写生产 bin/self_ring.py）
    assert tools_for_session("albion-desktop") == TOOLS and "*" in tools_for_session("albion-desktop")
    assert tools_for_session("albion-cli") == TOOLS
    probe_tools = tools_for_session("albion-voice-probe-after4c-05")
    for banned in ("write", "edit", "bash", "powershell", "delegate", "next_wake", "notebook",
                   "draw", "todo", "skill", "adventure", "browser", "look"):
        assert banned not in probe_tools, (banned, probe_tools)
    for kept in ("read", "grep", "find", "ls", "openviking_search", "openviking_read", "chat_search", "web_search"):
        assert kept in probe_tools, (kept, probe_tools)
    probe_argv = PiSession("probe", model="p/m", tools=probe_tools).args()
    assert "--tools" in probe_argv and "--no-tools" not in probe_argv
    assert probe_argv[probe_argv.index("--tools") + 1] == ",".join(probe_tools), probe_argv
    assert PiSession("desk", model="p/m", tools=TOOLS).args()[probe_argv.index("--tools") + 1] == "*"
    # 超时/busy 只有这类错误才 abort/换身子；别的错误照原样报
    assert is_stuck_error(PiError("pi did not settle within 420s"))
    assert is_stuck_error(PiError("prompt rejected: pi stayed busy"))
    assert is_stuck_error(PiError("no response to prompt command"))
    assert not is_stuck_error(PiError("prompt rejected: unauthorized"))
    # abort 的回应没有 id，只有 command：按命令名等得到
    _ps = PiSession("probe", model="p/m", tools=[])
    _ps._dispatch({"type": "response", "command": "abort", "success": True})
    assert _ps._wait_response(("cmd", "abort"), 1)["success"] is True
    # 问题 1：超时后先 abort，Pi 回 idle 就继续用这具身子；这一轮照实报错
    sid = "albion-probe-stuck"
    stuck = Mock()
    stuck.running = True
    stuck.prompt.side_effect = PiError("pi did not settle within 420s")
    stuck.abort.return_value = True
    with patch.object(module, "get_session", return_value=stuck), \
            patch.object(module, "compose", return_value=("在吗", [], False)), \
            patch.object(module, "log") as logmock:
        try:
            chat(sid, msgs[-1:])
        except PiError as exc:
            assert "did not settle" in str(exc)
        else:
            raise AssertionError("卡住那一轮仍应回报失败")
        stuck.abort.assert_called_once()
        stuck.close.assert_not_called()
        assert any("aborted, pi idle again" in c.args[0] for c in logmock.call_args_list), logmock.call_args_list
    # abort 不成功（还忙/管道断了）：关掉这具身子、从会话表摘掉，下个请求重开并播种
    busy = Mock()
    busy.running = True
    busy.prompt.side_effect = PiError("prompt rejected: pi stayed busy")
    busy.abort.return_value = False
    module._sessions[sid] = busy
    with patch.object(module, "get_session", return_value=busy), \
            patch.object(module, "compose", return_value=("在吗", [], False)), \
            patch.object(module, "log") as logmock:
        try:
            chat(sid, msgs[-1:])
        except PiError:
            pass
        else:
            raise AssertionError("busy 应回报失败")
        busy.close.assert_called_once()
        assert sid not in module._sessions, "换了身子：下个请求要重开"
        assert any("restarting session" in c.args[0] for c in logmock.call_args_list)
    fresh = Mock()
    fresh.running = True
    fresh.prompt.return_value = "好了。"
    with patch.object(module, "get_session", return_value=fresh), \
            patch.object(module, "compose", return_value=("在吗", [], False)), \
            patch.object(module, "log"):
        assert chat(sid, msgs[-1:]) == "好了。", "下一个请求要能正常回复"
    _selftest_kernel()
    print("HOST SELFTEST OK")


def _selftest_kernel():
    """ALBION_KERNEL=pi|agy 的接线：健康字段、会话工厂、读只口径、报错照实抛。"""
    import agy_client
    from unittest.mock import patch

    module = sys.modules[__name__]
    assert module.KERNEL in ("pi", "agy"), module.KERNEL
    assert module.BRAIN_ERRORS == (PiError, agy_client.AgyError)
    assert module.AGY_MODEL, "agy 模型名不能空"
    # 默认是 pi：认不出来的值一律按 pi，不能悄悄换内核
    assert module._kernel_setting() in ("pi", "agy")
    with patch.object(module.os, "environ", {k: v for k, v in os.environ.items() if k != "ALBION_KERNEL"}), \
            patch.object(module, "ENV_FILE", "/nonexistent/.env"):
        assert module._kernel_setting() == "pi"
    for bogus in ("", "PI", "antigravity", "agy2"):
        # ENV_FILE 也要一起挡掉：生产的 agent/.env 里写着 ALBION_KERNEL=agy，不挡的话
        # _kernel_setting() 的回落会读到它，空值/乱值就被「救」成 agy，这几条在部署机上必挂。
        with patch.object(module.os, "environ", dict(os.environ, ALBION_KERNEL=bogus)), \
                patch.object(module, "ENV_FILE", "/nonexistent/.env"):
            expected = "agy" if bogus.lower() == "agy" else "pi"
            assert module._kernel_setting() == expected, bogus
    # 健康检查：两种内核都带 kernel；agy 还要带自己的模型名
    for kernel in ("pi", "agy"):
        with patch.object(module, "KERNEL", kernel):
            health = module._health_body()
            assert health["kernel"] == kernel and health["status"] == "ok", health
            assert ("agy_model" in health) is (kernel == "agy"), health
            if kernel == "agy":
                assert health["agy_model"] == module.AGY_MODEL
    # 会话工厂：agy 下起 AgySession（模型用 agy 的名字、人设目录给她），pi 下照旧是 PiSession
    made = []

    class _FakeSession:
        def __init__(self, name, **kw):
            made.append((name, kw))
            self.running = False
            self.seeded = True

        def start(self):
            self.running = True
            return self

        def close(self):
            self.running = False

        def args(self):
            return ["fake"]

    with patch.object(module, "KERNEL", "agy"), \
            patch.object(module, "AgySession", _FakeSession), \
            patch.object(module, "PiSession", _FakeSession), \
            patch.object(module, "refresh_route", return_value={"provider": "magpie", "model": "m", "source": "x"}), \
            patch.object(module, "ext_signature", return_value=()), \
            patch.object(module, "usable_extension_files", return_value=[]), \
            patch.object(module, "log"):
        module._sessions.clear()
        module.get_session("albion-probe-kernel")
        name, kw = made[-1]
        assert name == "albion-probe-kernel" and kw["model"] == module.AGY_MODEL, kw
        assert kw["agent_dir"] == module.AGENT_DIR and kw["tools"] == module.READONLY_TOOLS, kw
        assert "PI_CODING_AGENT_DIR" in kw["sandbox_env"] and kw["sandbox_env"]["ALBION_SESSION_ID"] == name
        assert "COMMANDCODE_API_KEY" not in kw["sandbox_env"], "agy 用不到 DS 的 key"
        # 真实会话一律 all tools（她现在不受限）
        module._sessions.clear()
        module.get_session("albion-desktop")
        assert made[-1][1]["tools"] == module.TOOLS, made[-1][1]
        module._sessions.clear()
    # 健康检查报实际匹配上的 modelId；还没开会话时回配置值，用 agy_model_source 区分（2026-12-01）
    live = _FakeSession("albion-desktop", model=module.AGY_MODEL)
    live.model_actual = "gemini-4-hydrogen-medium"
    module._sessions["albion-desktop"] = live
    with patch.object(module, "KERNEL", "agy"):
        health = module._health_body()
        assert health["agy_model"] == "gemini-4-hydrogen-medium", health
        assert health["agy_model_source"] == "session", health
        assert health["agy_model_configured"] == module.AGY_MODEL, health
    module._sessions.clear()
    with patch.object(module, "KERNEL", "agy"):
        health = module._health_body()
        assert health["agy_model"] == module.AGY_MODEL, health
        assert health["agy_model_source"] == "configured", health
    # agy 把报错当正文发回来（2026-12-01）：那一轮走失败路径——不当成她的回复，告警照发
    from unittest.mock import Mock
    bad = Mock()
    bad.running = True
    bad.prompt.side_effect = AgyError(
        "agy 报错：⚠ failed to construct executor: unknown model key MODEL_PLACEHOLDER_M319: model not found")
    module._sessions["albion-desktop"] = bad
    with patch.object(module, "get_session", return_value=bad), \
            patch.object(module, "compose", return_value=("在吗", [], False)), \
            patch.object(module, "log"):
        try:
            module.chat("albion-desktop", [{"role": "user", "content": "在吗"}])
        except AgyError as exc:
            assert isinstance(exc, module.BRAIN_ERRORS), exc
        else:
            raise AssertionError("agy 报错那一轮必须回报失败，不能当她的回复")
    module._sessions.clear()
    with patch.object(module, "log") as logmock, patch.object(module, "brain_alert") as alert:
        module.report_brain_error("albion-desktop", AgyError("agy 报错：⚠ unknown model key M319"))
        alert.record_failure.assert_called_once()
        assert any("brain error" in c.args[0] for c in logmock.call_args_list), logmock.call_args_list
    with patch.object(module, "KERNEL", "pi"), \
            patch.object(module, "AgySession", _FakeSession), \
            patch.object(module, "PiSession", _FakeSession), \
            patch.object(module, "refresh_route", return_value={"provider": "magpie", "model": "m", "source": "x"}), \
            patch.object(module, "ext_signature", return_value=()), \
            patch.object(module, "usable_extension_files", return_value=[]), \
            patch.object(module, "log"):
        module._sessions.clear()
        module.get_session("albion-probe-kernel")
        assert made[-1][1]["model"] == "magpie/m", made[-1][1]
        module._sessions.clear()
    # agy 出错照 Pi 的办法如实抛（不自动退回 DS）
    assert module.is_stuck_error(agy_client.AgyError("agy process is not running")) is False
    assert module.is_stuck_error(agy_client.AgyError("agy turn failed")) is False


def main():
    load_env()
    os.makedirs(LOGS, exist_ok=True)
    make_system_prompt()
    route = refresh_route()          # 开局先按 magpie 的设置定模型（顺带合并 provider、回写 settings）
    # 模型通路：commandcode 由 albion-relay.ts 在 Pi 里自托管；别的 provider 不走它，探也白探。
    def relay_probe():
        if current_route()["provider"] != "commandcode":
            log("note: relay only serves commandcode; current provider is %s"
                % current_route()["provider"])
            return
        try:
            urllib.request.urlopen("http://127.0.0.1:%d/v1/models" % RELAY_PORT, timeout=5)
        except Exception as exc:
            log("note: relay not reachable yet (it starts with Pi)", port=RELAY_PORT, error=str(exc)[:80])
    brain = ThreadingHTTPServer(("127.0.0.1", PORT), Brain)
    brain.daemon_threads = True
    log("albion host up (thin)", brain=PORT, extensions=[os.path.basename(p) for p in extension_files()],
        model=route_arg(route), source=route["source"])
    threading.Thread(target=relay_probe, daemon=True).start()
    threading.Thread(target=widget_snapshot.loop, args=(log,), daemon=True).start()   # 桌面摆件只读 state/widget.json
    try:
        brain.serve_forever()
    finally:
        for s in list(_sessions.values()):
            s.close()


def print_session_env(session_id):
    """把这一会话的 session_env() 按 JSON 打到 stdout（2026-11-28）。

    谁在用：agy 内核下扩展跑在 bin/agy_host.ts 里，那个进程是 start.sh 起的、拿不到这里给
    pi 子进程的 env。宿主每开一个会话就问一次，把 `OPENVIKING_CAPTURE_FILTERS`（ephemeral 会话
    是 bypass + 临时 state）原样铺进自己的 process.env —— 规则仍然只在上面维护一份，不会漂移。
    """
    print(json.dumps(session_env(session_id or SESSION_DEFAULT), ensure_ascii=False))


if __name__ == "__main__":
    if "--selftest" in sys.argv:
        _selftest()
    elif "--print-session-env" in sys.argv:
        i = sys.argv.index("--print-session-env")
        print_session_env(sys.argv[i + 1] if len(sys.argv) > i + 1 else SESSION_DEFAULT)
    else:
        main()
