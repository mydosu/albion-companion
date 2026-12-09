#!/usr/bin/env python3
"""grok 号池探活告警 —— bin/pool_probe.py 的自检（2026-11-17；2026-12-08 补出口与令牌用例）。

不联网、不真发：假时钟 + 假 post + 临时 state/配置目录，本地起一个假号池（覆盖 /v1/models、
/api/admin/v1/auth/login、/api/admin/v1/egress-nodes、/api/admin/v1/accounts），
再拿一个没人监听的端口当「连不上」。
验的规则：
  1) 第一次断只记日志、不发，state 里记下 since；后续每 2 分钟探一次不再重复记日志
  2) 断不满 600 秒不发
  3) 满 600 秒发一次告警（分钟数、具体异常项 本地服务/出口/账号令牌、修复命令都对）
  4) 3 小时内不重发，满 3 小时再发一次
  5) 告警过的通了发恢复（分钟数从 since 算），然后 since/alerted_at 清零
  6) 没告警过的通了什么都不发，只清零
  7) 没有 webhook：满 600 秒也不算发过（alerted_at 还是 None），补上 webhook 后照发
  8) reason：401 → 本地服务: status=401；没人监听 → 本地服务: ConnectionRefusedError；不回包 → timeout
  9) client key / 管理密码 / 管理 accessToken 绝不进 state 文件、日志、--print-state、告警正文
 10) 出口不通 → 断（告警写明「出口」），恢复后发恢复消息
 11) 账号令牌全过期（含 RFC3339Nano 9 位小数）→ 断（告警写明「账号令牌」），恢复后发恢复消息
 12) 全部正常 → ok，state.checks 记下三项明细且 .env 兜底凭据可用；双项异常同时写出
 13) 检查结束必调 logout（成功/异常路径均触发），logout 失败只记一次日志且不改变 ok 结论
 14) 不传 post 时默认发送的署名是「grok号池运维」

跑：python3 tests/pi-brain/check_pool_probe.py
"""
from __future__ import annotations

import contextlib
import io
import json
import os
import shutil
import socket
import sys
import tempfile
import threading
import time
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

ROOT = os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
sys.path.insert(0, os.path.join(ROOT, "brain", "bin"))

import brain_alert  # noqa: E402
import pool_probe   # noqa: E402

API_KEY = "test-key-not-real"
ADMIN_USER = "admin-test"
ADMIN_PASS = "admin-pass-not-real"
ADMIN_TOKEN = "admin-jwt-not-real"
ADMIN_REFRESH = "admin-refresh-not-real"

# Clock 默认 1_700_000_000 (2023-11-14T22:13:20Z)
FUTURE_EXP = "2023-11-15T04:13:20.563777719Z"
PAST_EXP = "2023-11-14T20:00:00.123456789Z"


class Clock:
    def __init__(self, now=1_700_000_000.0):
        self.now = now

    def __call__(self):
        return self.now


class Post:
    """同步的假发送：pool_probe 是当场发完才退出，所以不需要等后台线程。"""

    def __init__(self, exc=None):
        self.calls = []
        self.exc = exc

    def __call__(self, url, message):
        self.calls.append((url, message))
        if self.exc:
            raise self.exc
        return 204


def _default_nodes():
    return [
        {"id": "1", "name": "privado-dfw-build", "enabled": True, "probeStatus": "healthy"},
        {"id": "2", "name": "privado-dfw-web", "enabled": True, "probeStatus": "healthy"},
    ]


def _default_accounts(expires_at=FUTURE_EXP):
    return [
        {"id": "1", "provider": "grok_build", "authType": "oauth", "enabled": True, "authStatus": "active", "expiresAt": expires_at},
        {"id": "2", "provider": "grok_build", "authType": "oauth", "enabled": True, "authStatus": "active", "expiresAt": expires_at},
    ]


class StubPool:
    """本地假号池：覆盖 /v1/models 及 grok2api 管理口（login / egress-nodes / accounts）。"""

    def __init__(self, key=API_KEY):
        self.key = key
        self.mode = "ok"
        self.logout_mode = "ok"
        self.egress_nodes = _default_nodes()
        self.accounts = _default_accounts()
        self.seen = []
        self.logouts = []
        outer = self

        class Handler(BaseHTTPRequestHandler):
            def _send_json(self, code, obj, extra_headers=None):
                body = json.dumps(obj).encode("utf-8")
                self.send_response(code)
                self.send_header("Content-Type", "application/json")
                self.send_header("Content-Length", str(len(body)))
                for hk, hv in (extra_headers or []):
                    self.send_header(hk, hv)
                self.end_headers()
                try:
                    self.wfile.write(body)
                except OSError:
                    pass

            def do_POST(self):  # noqa: N802
                length = int(self.headers.get("Content-Length") or 0)
                raw = self.rfile.read(length) if length else b"{}"
                outer.seen.append((self.path, self.headers.get("Authorization")))
                if self.path == "/api/admin/v1/auth/login":
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        body = {}
                    if body.get("username") == ADMIN_USER and body.get("password") == ADMIN_PASS:
                        cookies = [
                            ("Set-Cookie", f"grok2api_admin_access={ADMIN_TOKEN}; Path=/api/admin/v1; HttpOnly"),
                            ("Set-Cookie", f"grok2api_admin_refresh={ADMIN_REFRESH}; Path=/api/admin/v1/auth; HttpOnly"),
                        ]
                        self._send_json(200, {"data": {"tokens": {"accessToken": ADMIN_TOKEN}}}, extra_headers=cookies)
                    else:
                        self._send_json(401, {"error": "invalid credentials"})
                    return
                if self.path == "/api/admin/v1/auth/logout":
                    try:
                        body = json.loads(raw.decode("utf-8"))
                    except ValueError:
                        body = {}
                    outer.logouts.append(body.get("refreshToken"))
                    if outer.logout_mode == "fail":
                        self._send_json(503, {"error": "authRuntimeUnavailable"})
                    else:
                        self._send_json(200, {"data": {"loggedOut": True}})
                    return
                self._send_json(404, {"error": "not found"})

            def do_GET(self):  # noqa: N802
                outer.seen.append((self.path, self.headers.get("Authorization")))
                if outer.mode == "slow":
                    time.sleep(2.5)
                if self.path == "/v1/models":
                    good = (outer.mode == "ok" and self.headers.get("Authorization") == "Bearer " + outer.key)
                    self._send_json(200 if good else 401, {"data": []} if good else {"error": "unauthorized"})
                    return
                if self.headers.get("Authorization") != "Bearer " + ADMIN_TOKEN:
                    self._send_json(401, {"error": "unauthorized"})
                    return
                if self.path == "/api/admin/v1/egress-nodes":
                    self._send_json(200, {"data": {"items": outer.egress_nodes, "total": len(outer.egress_nodes)}})
                    return
                if self.path.startswith("/api/admin/v1/accounts"):
                    self._send_json(200, {"data": {"items": outer.accounts, "total": len(outer.accounts)}})
                    return
                self._send_json(404, {"error": "not found"})

            def log_message(self, *a):
                pass

        self.server = ThreadingHTTPServer(("127.0.0.1", 0), Handler)
        self.server.daemon_threads = True
        self.port = self.server.server_address[1]
        threading.Thread(target=self.server.serve_forever, daemon=True).start()

    @property
    def base(self):
        return "http://127.0.0.1:%d/v1" % self.port

    def reset_healthy(self):
        self.mode = "ok"
        self.logout_mode = "ok"
        self.egress_nodes = _default_nodes()
        self.accounts = _default_accounts()

    def close(self):
        self.server.shutdown()
        self.server.server_close()


def dead_base():
    """没人监听的端口（绑一下拿到号就关掉，再去连它）。"""
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    return "http://127.0.0.1:%d/v1" % port


def setup(tmp, base, *, webhook=True, key=API_KEY, use_env_fallback=False):
    """每个用例一份干净的脑目录与临时管理配置（绝不读生产文件）。"""
    brain_alert.LOGS = Path(tmp) / "logs"
    shutil.rmtree(brain_alert.LOGS, ignore_errors=True)
    # 两个 webhook 候选都指到临时目录，别读到真的
    brain_alert.WEBHOOK = Path(tmp) / "webhook"
    brain_alert.LOCAL_WEBHOOK = Path(tmp) / "local-webhook"
    if webhook:
        brain_alert.WEBHOOK.write_text("https://discord.test/api/webhooks/1/x\n", encoding="utf-8")
    else:
        brain_alert.WEBHOOK.unlink(missing_ok=True)
        brain_alert.LOCAL_WEBHOOK.unlink(missing_ok=True)
    root = Path(tmp) / "brain"
    (root / "agent").mkdir(parents=True, exist_ok=True)
    (root / "agent" / "models.json").write_text(json.dumps(
        {"providers": {"grokpool": {"baseUrl": base, "apiKey": key}}}), encoding="utf-8")
    shutil.rmtree(root / "state", ignore_errors=True)

    admin_cfg = Path(tmp) / "grok2api-config.yaml"
    admin_env = Path(tmp) / "grok-pool.env"
    admin_cfg.unlink(missing_ok=True)
    admin_env.unlink(missing_ok=True)
    if use_env_fallback:
        admin_env.write_text(
            f"GROK2API_ADMIN_USER={ADMIN_USER}\nGROK2API_ADMIN_PASSWORD={ADMIN_PASS}\n",
            encoding="utf-8",
        )
    else:
        admin_cfg.write_text(
            f'bootstrapAdmin:\n  username: "{ADMIN_USER}"\n  password: "{ADMIN_PASS}"\n',
            encoding="utf-8",
        )
    return root, admin_cfg, admin_env


def state(root):
    return json.loads((Path(root) / "state" / "pool_probe.json").read_text(encoding="utf-8"))


def logs(tmp):
    path = Path(tmp) / "logs" / "brain.log"
    return path.read_text(encoding="utf-8").splitlines() if path.exists() else []


def down_logs(tmp):
    return [line for line in logs(tmp) if "grok pool down" in line]


# ── 1)–5) 断与恢复主流程（本地服务 401）─────────────────────────────────────
def check_down_flow(tmp, stub):
    stub.reset_healthy()
    stub.mode = "401"
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)

    # 1) 第一次断：只记一行日志，不发；已有 since
    pool_probe.main(**kw)
    st = state(root)
    assert st["ok"] is False and st["since"] == clock.now and st["alerted_at"] is None, st
    assert st["reason"] == "本地服务: status=401" and st["checked_at"] == clock.now, st
    assert st["checks"]["service"]["ok"] is False and st["checks"]["egress"]["reason"] == "skipped", st
    assert post.calls == [], post.calls
    lines = down_logs(tmp)
    assert len(lines) == 1 and "本地服务: status=401" in lines[0], lines
    # 每 2 分钟再探一次（还断着）：不再重复记日志
    for _ in range(3):
        clock.now += 120
        pool_probe.main(**kw)
    assert len(down_logs(tmp)) == 1, down_logs(tmp)
    assert state(root)["since"] == 1_700_000_000.0, state(root)
    print("1) 第一次断只记一行日志、不发；后面每 2 分钟探一次不再重复记 OK：%s" % lines[0])

    # 2) 不满 600 秒不发
    clock.now = 1_700_000_000.0 + pool_probe.ALERT_AFTER_S - 1
    pool_probe.main(**kw)
    assert post.calls == [] and state(root)["alerted_at"] is None, (post.calls, state(root))
    print("2) 断不满 %d 秒不发 OK" % pool_probe.ALERT_AFTER_S)

    # 3) 满 600 秒发一次
    clock.now += 1
    pool_probe.main(**kw)
    assert len(post.calls) == 1, post.calls
    url, text = post.calls[0]
    assert url.startswith("https://discord.test/"), url
    assert "grok 号池（:8000）异常 10 分钟（本地服务: status=401）" in text, text
    assert "画图、看图转述、联网搜都用不了" in text, text
    assert "cd /root/grok-pool && docker compose up -d --force-recreate" in text and "别只 restart" in text, text
    assert state(root)["alerted_at"] == clock.now, state(root)
    sent = [line for line in logs(tmp) if "brain alert sent status=204" in line]
    assert len(sent) == 1, logs(tmp)
    print("3) 满 600 秒发一次、文案与分钟数都对 OK：%s" % text)

    # 4) 3 小时内不重发，满 3 小时再发
    clock.now += brain_alert.REPEAT_AFTER_S - 1
    pool_probe.main(**kw)
    assert len(post.calls) == 1, post.calls
    clock.now += 1
    pool_probe.main(**kw)
    assert len(post.calls) == 2, post.calls
    assert "本地服务" in post.calls[1][1], post.calls[1][1]
    print("4) 3 小时内不重发、满 3 小时再发 OK")

    # 5) 告警过的通了：发恢复（分钟数从 since 算），然后清零
    stub.reset_healthy()
    clock.now = 1_700_000_000.0 + 15 * 60      # 从断的那一刻起 15 分钟
    pool_probe.main(**kw)
    assert len(post.calls) == 3, post.calls
    recover = post.calls[2][1]
    assert recover == "grok 号池恢复了：断了 15 分钟。", recover
    st = state(root)
    assert st["ok"] is True and st["since"] is None and st["alerted_at"] is None and st["reason"] is None, st
    assert st["checks"]["service"]["ok"] is True and st["checks"]["egress"]["ok"] is True and st["checks"]["tokens"]["ok"] is True, st
    # 恢复之后再通：什么都不发
    clock.now += 120
    pool_probe.main(**kw)
    assert len(post.calls) == 3, post.calls
    assert any("grok pool recovered minutes=15" in line for line in logs(tmp)), logs(tmp)
    print("5) 告警过的通了发恢复（%s）并清零 OK" % recover)


# ── 6) 没告警过的通了不发 ───────────────────────────────────────────────────
def check_ok_without_alert(tmp, stub):
    stub.reset_healthy()
    stub.mode = "401"
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)
    pool_probe.main(**kw)                      # 断 120 秒，还没到 10 分钟
    clock.now += 120
    pool_probe.main(**kw)
    assert post.calls == [] and state(root)["alerted_at"] is None, state(root)
    stub.reset_healthy()
    clock.now += 20
    pool_probe.main(**kw)
    assert post.calls == [], post.calls
    st = state(root)
    assert st["ok"] is True and st["since"] is None and st["alerted_at"] is None, st
    print("6) 没告警过的通了不发、只清零 OK")


# ── 7) 没有 webhook ────────────────────────────────────────────────────────
def check_no_webhook(tmp, stub):
    stub.reset_healthy()
    stub.mode = "401"
    root, admin_cfg, admin_env = setup(tmp, stub.base, webhook=False)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)
    pool_probe.main(**kw)
    clock.now += pool_probe.ALERT_AFTER_S
    pool_probe.main(**kw)
    assert post.calls == [], "没 webhook 就不该发"
    assert state(root)["alerted_at"] is None, "没发出去就不算发过：%s" % state(root)
    assert any("brain alert skipped reason=no_webhook" in line for line in logs(tmp)), logs(tmp)
    # 补上 webhook：下一次探不通照发（skipped 不算发过）
    brain_alert.WEBHOOK.write_text("https://discord.test/api/webhooks/1/x", encoding="utf-8")
    clock.now += 120
    pool_probe.main(**kw)
    assert len(post.calls) == 1, post.calls
    assert state(root)["alerted_at"] == clock.now, state(root)
    print("7) 没有 webhook 只记 skipped、不记 alerted_at；补上之后照发 OK")


# ── 8) reason ──────────────────────────────────────────────────────────────
def check_reasons(tmp, stub):
    stub.reset_healthy()
    # 401
    stub.mode = "401"
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    pool_probe.run_once(now=Clock(1_700_000_000.0), post=Post(), root=root, admin_config=admin_cfg, admin_env=admin_env)
    assert state(root)["reason"] == "本地服务: status=401", state(root)
    assert stub.seen[-1] == ("/v1/models", "Bearer " + API_KEY), stub.seen[-1]
    # 端口没人监听
    root, admin_cfg, admin_env = setup(tmp, dead_base())
    pool_probe.run_once(now=Clock(1_700_000_000.0), post=Post(), root=root, admin_config=admin_cfg, admin_env=admin_env)
    assert state(root)["reason"] == "本地服务: ConnectionRefusedError", state(root)
    # 不回包（超时）
    stub.mode = "slow"
    ok, reason = pool_probe.probe(stub.base, API_KEY, timeout=1)
    assert ok is False and reason == "timeout", (ok, reason)
    # 通了就是 ok=True, reason=None
    stub.reset_healthy()
    ok, reason = pool_probe.probe(stub.base, API_KEY)
    assert ok is True and reason is None, (ok, reason)
    assert stub.seen[-1] == ("/v1/models", "Bearer " + API_KEY), stub.seen[-1]
    print("8) reason 判定 OK：status=401 / ConnectionRefusedError / timeout；且不调任何模型推理接口")


# ── 9) 凭据不外泄（client key / 管理密码 / 管理 token）─────────────────────
def check_no_key_leak(tmp, stub):
    stub.reset_healthy()
    stub.egress_nodes = [
        {"id": "1", "name": "privado-dfw-build", "enabled": True, "probeStatus": "unhealthy"},
    ]
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)
    pool_probe.main(**kw)
    clock.now += pool_probe.ALERT_AFTER_S
    pool_probe.main(**kw)
    stub.reset_healthy()
    clock.now += 60
    pool_probe.main(**kw)
    raw = (Path(root) / "state" / "pool_probe.json").read_text(encoding="utf-8")
    out = io.StringIO()
    with contextlib.redirect_stdout(out):
        pool_probe.main(["--print-state"], **kw)
    printed = out.getvalue().strip()
    everything = raw + "\n" + printed + "\n" + "\n".join(logs(tmp)) + "\n".join(t for _, t in post.calls)
    for secret in (API_KEY, ADMIN_PASS, ADMIN_TOKEN, ADMIN_REFRESH):
        assert secret not in everything, "凭据漏出去了：%s" % secret
    assert json.loads(raw) and json.loads(printed)  # 还是合法 JSON
    print("9) client key / 管理密码 / accessToken / refreshToken 均不进 state / 日志 / --print-state / 告警正文 OK")


# ── 10) 出口不通 → 断，恢复发恢复消息 ───────────────────────────────────────
def check_egress_down_and_recover(tmp, stub):
    stub.reset_healthy()
    stub.egress_nodes = [
        {"id": "1", "name": "privado-dfw-build", "enabled": True, "probeStatus": "unhealthy"},
        {"id": "2", "name": "privado-dfw-web", "enabled": True, "probeStatus": "unhealthy"},
    ]
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)

    pool_probe.main(**kw)
    st = state(root)
    assert st["ok"] is False, st
    assert st["checks"]["service"]["ok"] is True, st
    assert st["checks"]["egress"]["ok"] is False and st["checks"]["egress"]["healthy"] == 0, st
    assert st["checks"]["egress"]["unhealthy"] == ["privado-dfw-build", "privado-dfw-web"], st
    assert st["checks"]["tokens"]["ok"] is True and st["checks"]["tokens"]["valid"] == 2, st
    assert "出口: unhealthy=privado-dfw-build,privado-dfw-web" == st["reason"], st

    clock.now += pool_probe.ALERT_AFTER_S
    pool_probe.main(**kw)
    assert len(post.calls) == 1, post.calls
    assert "出口: unhealthy=privado-dfw-build,privado-dfw-web" in post.calls[0][1], post.calls[0][1]

    # 出口恢复 → 发恢复消息并清零
    stub.reset_healthy()
    clock.now += 180
    pool_probe.main(**kw)
    assert len(post.calls) == 2, post.calls
    assert post.calls[1][1] == "grok 号池恢复了：断了 13 分钟。", post.calls[1][1]
    st = state(root)
    assert st["ok"] is True and st["checks"]["egress"]["healthy"] == 2 and st["reason"] is None, st
    print("10) 出口不通 → 断（告警标明「出口」），恢复发恢复消息 OK")


# ── 11) 账号令牌全过期 → 断，恢复发恢复消息 ─────────────────────────────────
def check_tokens_expired_and_recover(tmp, stub):
    stub.reset_healthy()
    stub.accounts = _default_accounts(expires_at=PAST_EXP)
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)

    pool_probe.main(**kw)
    st = state(root)
    assert st["ok"] is False, st
    assert st["checks"]["service"]["ok"] is True and st["checks"]["egress"]["ok"] is True, st
    assert st["checks"]["tokens"]["ok"] is False and st["checks"]["tokens"]["valid"] == 0, st
    assert st["checks"]["tokens"]["total"] == 2 and st["checks"]["tokens"]["min_valid"] == pool_probe.MIN_VALID_BUILD_TOKENS, st
    assert "账号令牌: valid=0/2" in st["reason"], st

    clock.now += pool_probe.ALERT_AFTER_S
    pool_probe.main(**kw)
    assert len(post.calls) == 1, post.calls
    assert "账号令牌: valid=0/2" in post.calls[0][1], post.calls[0][1]

    # 刷新恢复有效令牌 → 发恢复消息
    stub.accounts = _default_accounts(expires_at=FUTURE_EXP)
    clock.now += 120
    pool_probe.main(**kw)
    assert len(post.calls) == 2, post.calls
    assert post.calls[1][1] == "grok 号池恢复了：断了 12 分钟。", post.calls[1][1]
    st = state(root)
    assert st["ok"] is True and st["checks"]["tokens"]["valid"] == 2 and st["reason"] is None, st
    print("11) 账号令牌全过期 → 断（告警标明「账号令牌」），恢复发恢复消息 OK")


# ── 12) 全部正常 → ok（含 .env 兜底凭据 & 双项同时异常）──────────────────────
def check_all_ok_and_combined_failure(tmp, stub):
    stub.reset_healthy()
    root, admin_cfg, admin_env = setup(tmp, stub.base, use_env_fallback=True)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)

    pool_probe.main(**kw)
    st = state(root)
    assert st["ok"] is True and st["reason"] is None and post.calls == [], (st, post.calls)
    assert st["checks"] == {
        "service": {"ok": True, "reason": None},
        "egress": {"ok": True, "healthy": 2, "total": 2, "unhealthy": [], "reason": None},
        "tokens": {"ok": True, "valid": 2, "active": 2, "total": 2, "min_valid": pool_probe.MIN_VALID_BUILD_TOKENS, "reason": None},
    }, st

    # 同时模拟出口断 + 令牌全过期：两条原因都写入 reason 与告警
    stub.egress_nodes = [{"id": "1", "name": "privado-dfw-build", "enabled": True, "probeStatus": "unhealthy"}]
    stub.accounts = _default_accounts(expires_at=PAST_EXP)
    clock.now += 120
    pool_probe.main(**kw)
    clock.now += pool_probe.ALERT_AFTER_S
    pool_probe.main(**kw)
    assert len(post.calls) == 1, post.calls
    msg = post.calls[0][1]
    assert "出口: unhealthy=privado-dfw-build" in msg and "账号令牌: valid=0/2" in msg, msg
    print("12) 全部正常 → ok（.env 兜底凭据可用）且出口+令牌双项异常同时写出 OK")


# ── 13) 管理会话结束注销 & logout 失败不影响结论 ────────────────────────────
def check_admin_logout(tmp, stub):
    stub.reset_healthy()
    stub.logouts.clear()
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)

    # a) 正常检查结束后调用 logout 且带对 refreshToken
    pool_probe.main(**kw)
    assert state(root)["ok"] is True, state(root)
    assert stub.logouts == [ADMIN_REFRESH], stub.logouts

    # b) 检查判异常时，finally 里仍然会调用 logout
    stub.egress_nodes = [{"id": "1", "name": "privado-dfw-build", "enabled": True, "probeStatus": "unhealthy"}]
    clock.now += 60
    pool_probe.main(**kw)
    assert state(root)["ok"] is False, state(root)
    assert stub.logouts == [ADMIN_REFRESH, ADMIN_REFRESH], stub.logouts

    # c) logout 返回 503 失败：不改变 ok 结论、不发告警、记一次失败日志且不泄露 token
    stub.reset_healthy()
    stub.logout_mode = "fail"
    stub.logouts.clear()
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    post = Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)
    pool_probe.main(**kw)
    st = state(root)
    assert st["ok"] is True and st["reason"] is None and post.calls == [], (st, post.calls)
    assert stub.logouts == [ADMIN_REFRESH], stub.logouts
    logout_lines = [line for line in logs(tmp) if "grok pool admin logout failed" in line]
    assert len(logout_lines) == 1 and "reason=status=503" in logout_lines[0], logout_lines
    assert ADMIN_REFRESH not in logout_lines[0], logout_lines[0]
    print("13) 检查结束必调 logout（成功/异常路径均触发），logout 失败只记一次日志且不改变 ok 结论 OK")


# ── 14) 不传 post 时默认署名「grok号池运维」──────────────────────────────────
def check_default_username(tmp, stub):
    """默认 post 走 brain_alert.post_webhook，但署名换成 grok号池运维；脑自己那份不受影响。"""
    stub.reset_healthy()
    stub.mode = "401"
    root, admin_cfg, admin_env = setup(tmp, stub.base)
    clock, post = Clock(), Post()
    kw = dict(now=clock, post=post, root=root, admin_config=admin_cfg, admin_env=admin_env)
    pool_probe.main(**kw)                        # 第一次断：记 since，不发
    assert post.calls == [], post.calls

    sent = []

    def fake_post(url, message, username=None):
        sent.append({"url": url, "message": message, "username": username})
        return 204

    orig = brain_alert.post_webhook
    brain_alert.post_webhook = fake_post
    try:
        clock.now += pool_probe.ALERT_AFTER_S
        pool_probe.run_once(now=clock, root=root, admin_config=admin_cfg, admin_env=admin_env)
    finally:
        brain_alert.post_webhook = orig
    assert len(sent) == 1, sent
    assert sent[0]["username"] == "grok号池运维", sent[0]
    assert sent[0]["username"] == pool_probe.DISCORD_USERNAME, sent[0]
    assert "grok 号池（:8000）异常 10 分钟" in sent[0]["message"], sent[0]
    print("14) 不传 post 时默认署名「grok号池运维」OK")


def main():
    tests = [
        check_down_flow,
        check_ok_without_alert,
        check_no_webhook,
        check_reasons,
        check_no_key_leak,
        check_egress_down_and_recover,
        check_tokens_expired_and_recover,
        check_all_ok_and_combined_failure,
        check_admin_logout,
        check_default_username,
    ]
    passed = 0
    failed = 0
    with tempfile.TemporaryDirectory(prefix="pool-probe-") as tmp:
        stub = StubPool()
        try:
            for fn in tests:
                try:
                    fn(tmp, stub)
                    passed += 1
                except Exception as exc:
                    failed += 1
                    print("FAIL %s: %r" % (fn.__name__, exc))
                    raise
        finally:
            stub.close()
    print("POOL PROBE SELFTEST OK (%d passed, %d failed)" % (passed, failed))


if __name__ == "__main__":
    main()
