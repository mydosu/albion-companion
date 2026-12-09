#!/usr/bin/env python3
"""grok 号池（:8000）探活告警 —— 一次性脚本，给 WSL 的定时任务每 2 分钟跑一次（2026-11-17；2026-12-08 补出口与令牌巡检）。

11-12 到 11-16 号池断了 5 天没人发现；12-06 到 12-08 出口断了两天、62 个号令牌全过期，只探 /models 没发现。
每次跑只做三项本地/管理口只读检查（不调任何模型接口、不占号池额度）：
  1. 本地服务：GET <base>/models → HTTP 200；
  2. 出口健康：GET /api/admin/v1/egress-nodes → 所有启用出口节点 probeStatus == healthy；
  3. 账号令牌：GET /api/admin/v1/accounts?provider=grok_build → 启用且 active 且未过期的令牌数 >= MIN_VALID_BUILD_TOKENS。
任一不过即算断，按需要同步发一条 Discord（写明 本地服务 / 出口 / 账号令牌）→ 写一次 state/pool_probe.json，然后退出。
**不碰宿主的 server.py**：这一份自己管自己。

规则和 bin/brain_alert.py 里门铃那一段一致：
  · 连续断满 ALERT_AFTER_S（600 秒）发一次，之后还断着就每隔 brain_alert.REPEAT_AFTER_S（3 小时）再发；
  · 告警过的，通了发一条恢复，然后清掉 since / alerted_at；没告警过的，通了只清零、不发；
  · 没有 webhook 就不记 alerted_at（不算发过），日志写 brain alert skipped reason=no_webhook；
  · 只在状态变化时写日志：第一次断、恢复。每 2 分钟通一次不写——是不是还活着看 state 里的 checked_at。
client key 与管理凭据/token 只在运行时现读现用，绝不写进日志、state 文件或输出。

用法（生产）：python3 /root/albion-pi/bin/pool_probe.py
             python3 /root/albion-pi/bin/pool_probe.py --print-state   # 只看状态，不探、不发
"""
from __future__ import annotations

from datetime import datetime, timezone
from http.cookies import SimpleCookie
import functools
import json
import os
import re
import socket
import sys
import time
import urllib.error
import urllib.request
from pathlib import Path

import brain_alert          # 同目录：webhook 读法、post_webhook、proxy、log 都复用它这一份

BRAIN_DIR = Path(__file__).resolve().parent.parent       # bin/ 的上一级就是脑目录
STATE_NAME = "pool_probe.json"
DEFAULT_BASE = "http://127.0.0.1:8000/v1"                # 和 agent/extensions/albion-draw.ts 的 pool() 一致
DEFAULT_ADMIN_CONFIG = Path("/root/grok-pool/grok2api/config.yaml")
DEFAULT_ADMIN_ENV = Path("/root/grok-pool/.env")
ALERT_AFTER_S = 600                                      # 连续断满 10 分钟发第一次
MIN_VALID_BUILD_TOKENS = 1                               # grok_build 有效（未过期）令牌数低于此阈值算断
ADMIN_REFRESH_COOKIE = "grok2api_admin_refresh"          # 与 grok2api adminsession.RefreshCookieName 一致
PROBE_TIMEOUT = 10
USER_AGENT = "albion-pool-probe/1.0"
DISCORD_USERNAME = "grok号池运维"                        # 告警署名；脑自己的告警仍是「阿尔比恩的脑」

_ISO_RE = re.compile(
    r"^(\d{4}-\d{2}-\d{2})[T ](\d{2}:\d{2}:\d{2})(?:\.(\d+))?(Z|[+-]\d{2}:\d{2})?$"
)


# ── 读号池配置（每次现读：key / 管理口凭据换了不用重启）────────────────────
def pool_target(root=None):
    """agent/models.json 的 providers.grokpool → (base, key)；缺了就用默认地址、空 key。"""
    base, key = DEFAULT_BASE, ""
    try:
        with open(Path(root or BRAIN_DIR) / "agent" / "models.json", encoding="utf-8") as f:
            cfg = json.load(f)
        p = ((cfg or {}).get("providers") or {}).get("grokpool") or {}
        base = str(p.get("baseUrl") or base)
        key = str(p.get("apiKey") or "")
    except (OSError, ValueError, AttributeError, TypeError):
        pass                                                  # 读不到就用默认地址继续探
    return base.rstrip("/"), key


def _admin_origin(base):
    """http://127.0.0.1:8000/v1 → http://127.0.0.1:8000。"""
    b = str(base or DEFAULT_BASE).rstrip("/")
    return b[:-3] if b.endswith("/v1") else b


def _unquote(val):
    s = val.strip()
    if len(s) >= 2 and s[0] == s[-1] and s[0] in ("'", '"'):
        return s[1:-1]
    return s


def _parse_bootstrap_admin(text):
    """纯标准库解析 grok2api/config.yaml 里的 bootstrapAdmin.username/password。"""
    user, pw = "", ""
    in_section = False
    section_indent = 0
    for raw in text.splitlines():
        stripped = raw.strip()
        if not stripped or stripped.startswith("#"):
            continue
        indent = len(raw) - len(raw.lstrip(" "))
        if not in_section:
            if stripped == "bootstrapAdmin:":
                in_section = True
                section_indent = indent
            continue
        if indent <= section_indent:
            break
        if ":" not in stripped:
            continue
        k, v = stripped.split(":", 1)
        k = k.strip()
        v = _unquote(v.split("#", 1)[0])
        if k == "username":
            user = v
        elif k == "password":
            pw = v
    return user, pw


def _parse_env_admin(text):
    """兜底读 /root/grok-pool/.env 的 GROK2API_ADMIN_USER / GROK2API_ADMIN_PASSWORD。"""
    user, pw = "", ""
    for raw in text.splitlines():
        line = raw.strip()
        if not line or line.startswith("#") or "=" not in line:
            continue
        k, v = line.split("=", 1)
        k = k.strip()
        v = _unquote(v)
        if k == "GROK2API_ADMIN_USER":
            user = v
        elif k == "GROK2API_ADMIN_PASSWORD":
            pw = v
    return user, pw


def admin_credentials(config_path=None, env_path=None):
    """运行时现读 grok2api 管理口账号密码（不缓存、不落盘、不写日志）。"""
    cfg_p = Path(config_path) if config_path is not None else Path(
        os.environ.get("GROK2API_CONFIG", str(DEFAULT_ADMIN_CONFIG))
    )
    try:
        user, pw = _parse_bootstrap_admin(cfg_p.read_text(encoding="utf-8"))
        if user and pw:
            return user, pw
    except OSError:
        pass
    env_p = Path(env_path) if env_path is not None else Path(
        os.environ.get("GROK_POOL_ENV", str(DEFAULT_ADMIN_ENV))
    )
    try:
        user, pw = _parse_env_admin(env_p.read_text(encoding="utf-8"))
        if user and pw:
            return user, pw
    except OSError:
        pass
    return "", ""


def _parse_iso_ts(value):
    """解析 Go RFC3339Nano / ISO8601 时间串为 UTC 时间戳（截断到微秒，兼容各 Python 版本）。"""
    if not value or not isinstance(value, str):
        return None
    m = _ISO_RE.match(value.strip())
    if not m:
        return None
    date_part, time_part, frac, tz_part = m.groups()
    frac_s = ("." + (frac[:6]).ljust(6, "0")) if frac else ""
    tz_s = "+00:00" if (not tz_part or tz_part == "Z") else tz_part
    try:
        dt = datetime.fromisoformat(f"{date_part}T{time_part}{frac_s}{tz_s}")
    except ValueError:
        return None
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=timezone.utc)
    return dt.timestamp()


# ── 探一次 ──────────────────────────────────────────────────────────────────
def _reason(exc):
    """把一次失败压成短词：status=401 / ConnectionRefusedError / timeout。不带 URL、不带 key。"""
    if isinstance(exc, urllib.error.HTTPError):
        return "status=%d" % exc.code
    inner = getattr(exc, "reason", None)
    if inner is not None:
        if isinstance(inner, (TimeoutError, socket.timeout)):
            return "timeout"
        if isinstance(inner, str):
            return "timeout" if "timed out" in inner.lower() else inner[:60]
        return type(inner).__name__
    if isinstance(exc, (TimeoutError, socket.timeout)):
        return "timeout"
    if "timed out" in str(exc).lower():
        return "timeout"
    return type(exc).__name__


def _build_opener(opener=None):
    # 号池在本机：不走代理（WSL 的 http_proxy 会把它转去 7897）
    return opener or urllib.request.build_opener(urllib.request.ProxyHandler({}))


def _extract_refresh_cookie(headers):
    """从 login 响应的 Set-Cookie 中取出 grok2api_admin_refresh（只留在内存，用于注销会话）。"""
    if headers is None:
        return ""
    raw_list = headers.get_all("Set-Cookie") if hasattr(headers, "get_all") else None
    for raw in raw_list or []:
        jar = SimpleCookie()
        try:
            jar.load(raw)
        except Exception:                                     # noqa: BLE001
            continue
        morsel = jar.get(ADMIN_REFRESH_COOKIE)
        if morsel is not None and morsel.value:
            return morsel.value
    return ""


def _json_request(url, *, method="GET", payload=None, token="", opener=None, timeout=PROBE_TIMEOUT, with_headers=False):
    """调用本地 grok2api JSON 接口。返回 (data, err_reason) 或 (data, headers, err_reason)。绝不把凭据写入错误串。"""
    headers = {"User-Agent": USER_AGENT}
    body = None
    if payload is not None:
        headers["Content-Type"] = "application/json"
        body = json.dumps(payload).encode("utf-8")
    if token:
        headers["Authorization"] = "Bearer " + token
    req = urllib.request.Request(url, data=body, headers=headers, method=method)
    try:
        with _build_opener(opener).open(req, timeout=timeout) as resp:
            if resp.status != 200:
                err = "status=%d" % resp.status
                return (None, None, err) if with_headers else (None, err)
            raw = resp.read().decode("utf-8", errors="replace")
            parsed = json.loads(raw or "{}")
            return (parsed, resp.headers, None) if with_headers else (parsed, None)
    except ValueError:
        return (None, None, "invalid_json") if with_headers else (None, "invalid_json")
    except Exception as exc:                                  # noqa: BLE001
        err = _reason(exc)
        return (None, None, err) if with_headers else (None, err)


def probe(base, key="", *, opener=None, timeout=PROBE_TIMEOUT):
    """GET <base>/models：只有 200 算通。返回 (ok, reason)，reason 只在断的时候有。"""
    request = urllib.request.Request(base.rstrip("/") + "/models", headers={"User-Agent": USER_AGENT})
    if key:
        request.add_header("Authorization", "Bearer " + key)
    try:
        with _build_opener(opener).open(request, timeout=timeout) as response:
            if response.status == 200:
                return True, None
            return False, "status=%d" % response.status
    except Exception as exc:                                  # noqa: BLE001 - 连不上/超时/401 都算断
        return False, _reason(exc)


def admin_login(origin, username, password, *, opener=None, timeout=PROBE_TIMEOUT):
    """换取临时管理 accessToken 与 refreshToken（均只留在内存）。返回 (access_token, refresh_token, err_reason)。"""
    data, resp_headers, err = _json_request(
        origin.rstrip("/") + "/api/admin/v1/auth/login",
        method="POST",
        payload={"username": username, "password": password},
        opener=opener,
        timeout=timeout,
        with_headers=True,
    )
    if err:
        return "", "", err
    inner = data.get("data") if isinstance(data, dict) else None
    if not isinstance(inner, dict):
        inner = data if isinstance(data, dict) else {}
    tokens = inner.get("tokens") if isinstance(inner.get("tokens"), dict) else {}
    tok = str(tokens.get("accessToken") or tokens.get("access_token")
              or inner.get("accessToken") or inner.get("access_token") or "")
    if not tok:
        return "", "", "missing_token"
    refresh_tok = str(
        tokens.get("refreshToken")
        or tokens.get("refresh_token")
        or inner.get("refreshToken")
        or inner.get("refresh_token")
        or _extract_refresh_cookie(resp_headers)
        or ""
    )
    return tok, refresh_tok, None


def admin_logout(origin, refresh_token, *, opener=None, timeout=PROBE_TIMEOUT):
    """注销本次临时管理会话（POST /api/admin/v1/auth/logout，带 refreshToken）。返回 err_reason 或 None。"""
    _, err = _json_request(
        origin.rstrip("/") + "/api/admin/v1/auth/logout",
        method="POST",
        payload={"refreshToken": refresh_token},
        opener=opener,
        timeout=timeout,
    )
    return err


def check_egress(origin, token, *, opener=None, timeout=PROBE_TIMEOUT):
    """读 grok2api 出口节点列表：所有已启用节点均须 probeStatus == healthy。"""
    data, err = _json_request(
        origin.rstrip("/") + "/api/admin/v1/egress-nodes",
        token=token,
        opener=opener,
        timeout=timeout,
    )
    if err:
        return {"ok": False, "healthy": 0, "total": 0, "unhealthy": [], "reason": err}
    inner = data.get("data") if isinstance(data, dict) else None
    items = inner.get("items") if isinstance(inner, dict) else inner
    if not isinstance(items, list):
        return {"ok": False, "healthy": 0, "total": 0, "unhealthy": [], "reason": "invalid_payload"}

    enabled = [n for n in items if isinstance(n, dict) and n.get("enabled") is True]
    if not enabled:
        return {"ok": False, "healthy": 0, "total": 0, "unhealthy": [], "reason": "no_enabled_nodes"}

    unhealthy = []
    healthy = 0
    for node in enabled:
        status = str(node.get("probeStatus") or "").strip().lower()
        if status == "healthy":
            healthy += 1
        else:
            name = str(node.get("name") or node.get("id") or "unknown")
            unhealthy.append(name)

    if unhealthy:
        return {
            "ok": False,
            "healthy": healthy,
            "total": len(enabled),
            "unhealthy": unhealthy,
            "reason": "unhealthy=" + ",".join(unhealthy),
        }
    return {"ok": True, "healthy": healthy, "total": len(enabled), "unhealthy": [], "reason": None}


def check_tokens(origin, token, *, now_ts, min_valid=MIN_VALID_BUILD_TOKENS, opener=None, timeout=PROBE_TIMEOUT):
    """读 grok_build 账号列表：启用且 active 且令牌未过期的数量 >= min_valid 算通。"""
    page = 1
    page_size = 500
    all_items = []
    while True:
        url = f"{origin.rstrip('/')}/api/admin/v1/accounts?provider=grok_build&page={page}&pageSize={page_size}"
        data, err = _json_request(url, token=token, opener=opener, timeout=timeout)
        if err:
            return {
                "ok": False, "valid": 0, "active": 0, "total": 0,
                "min_valid": min_valid, "reason": err,
            }
        inner = data.get("data") if isinstance(data, dict) else None
        items = inner.get("items") if isinstance(inner, dict) else inner
        if not isinstance(items, list):
            return {
                "ok": False, "valid": 0, "active": 0, "total": 0,
                "min_valid": min_valid, "reason": "invalid_payload",
            }
        all_items.extend(x for x in items if isinstance(x, dict))
        total_reported = inner.get("total") if isinstance(inner, dict) else len(all_items)
        if not items or len(items) < page_size or (isinstance(total_reported, int) and len(all_items) >= total_reported):
            break
        page += 1

    total = len(all_items)
    active = 0
    valid = 0
    for acc in all_items:
        if acc.get("enabled") is not True or str(acc.get("authStatus") or "").lower() != "active":
            continue
        active += 1
        auth_type = str(acc.get("authType") or "oauth").lower()
        exp_ts = _parse_iso_ts(acc.get("expiresAt"))
        if auth_type == "oauth":
            if exp_ts is not None and exp_ts > now_ts:
                valid += 1
        else:
            if exp_ts is None or exp_ts > now_ts:
                valid += 1

    ok = valid >= min_valid
    reason = None if ok else ("valid=%d/%d (min=%d)" % (valid, total, min_valid))
    return {
        "ok": ok,
        "valid": valid,
        "active": active,
        "total": total,
        "min_valid": min_valid,
        "reason": reason,
    }


def probe_all(
    base,
    key="",
    *,
    now_ts=None,
    admin_config=None,
    admin_env=None,
    min_valid=MIN_VALID_BUILD_TOKENS,
    opener=None,
    timeout=PROBE_TIMEOUT,
):
    """串起三项检查：本地服务 + 出口 + 账号令牌。返回 (ok, reason, checks)。"""
    now_ts = float(time.time() if now_ts is None else now_ts)
    svc_ok, svc_reason = probe(base, key, opener=opener, timeout=timeout)
    checks = {
        "service": {"ok": svc_ok, "reason": svc_reason},
        "egress": {"ok": None, "reason": "skipped"},
        "tokens": {"ok": None, "reason": "skipped"},
    }
    if not svc_ok:
        return False, "本地服务: %s" % (svc_reason or "unknown"), checks

    origin = _admin_origin(base)
    user, pw = admin_credentials(config_path=admin_config, env_path=admin_env)
    if not user or not pw:
        checks["egress"] = {"ok": False, "healthy": 0, "total": 0, "unhealthy": [], "reason": "admin_config_missing"}
        checks["tokens"] = {"ok": False, "valid": 0, "active": 0, "total": 0, "min_valid": min_valid, "reason": "admin_config_missing"}
        return False, "出口: admin_config_missing; 账号令牌: admin_config_missing", checks

    token, refresh_token, login_err = admin_login(origin, user, pw, opener=opener, timeout=timeout)
    if login_err:
        err_tag = "admin_auth_" + login_err
        checks["egress"] = {"ok": False, "healthy": 0, "total": 0, "unhealthy": [], "reason": err_tag}
        checks["tokens"] = {"ok": False, "valid": 0, "active": 0, "total": 0, "min_valid": min_valid, "reason": err_tag}
        return False, "出口: %s; 账号令牌: %s" % (err_tag, err_tag), checks

    try:
        egress = check_egress(origin, token, opener=opener, timeout=timeout)
        tokens = check_tokens(origin, token, now_ts=now_ts, min_valid=min_valid, opener=opener, timeout=timeout)
    finally:
        if refresh_token:
            logout_err = admin_logout(origin, refresh_token, opener=opener, timeout=timeout)
            if logout_err:
                brain_alert.log("grok pool admin logout failed reason=%s" % logout_err)
        else:
            brain_alert.log("grok pool admin logout skipped reason=missing_refresh_token")
    checks["egress"] = egress
    checks["tokens"] = tokens

    parts = []
    if not egress["ok"]:
        parts.append("出口: %s" % (egress["reason"] or "unknown"))
    if not tokens["ok"]:
        parts.append("账号令牌: %s" % (tokens["reason"] or "unknown"))
    if parts:
        return False, "; ".join(parts), checks
    return True, None, checks


# ── state/pool_probe.json ───────────────────────────────────────────────────
def state_path(root=None):
    return Path(root or BRAIN_DIR) / "state" / STATE_NAME


def _blank_state():
    return {
        "ok": None,
        "checked_at": None,
        "since": None,
        "alerted_at": None,
        "reason": None,
        "checks": None,
    }


def load_state(path=None):
    """读上一次的状态；文件缺失、坏了都当「还没探过」。"""
    st = _blank_state()
    try:
        with open(path or state_path(), encoding="utf-8") as f:
            got = json.load(f)
        if isinstance(got, dict):
            for k in st:
                if k in got:
                    st[k] = got[k]
    except (OSError, ValueError):
        pass
    return st


def save_state(st, path=None):
    """先写临时文件再 rename：定时任务和手工查看撞上也不会读到半个 JSON。"""
    path = Path(path or state_path())
    try:
        path.parent.mkdir(parents=True, exist_ok=True)
        tmp = path.with_name(path.name + ".tmp")
        with open(tmp, "w", encoding="utf-8") as f:
            json.dump(st, f, ensure_ascii=False, indent=1)
        os.replace(tmp, path)
    except OSError as exc:
        brain_alert.log("grok pool state write failed error=%s" % type(exc).__name__)


# ── 文案（写清具体异常项：本地服务 / 出口 / 账号令牌）────────────────────────
def alert_text(minutes, reason):
    return ("grok 号池（:8000）异常 %d 分钟（%s）：她画图、看图转述、联网搜都用不了。"
            "先在 WSL 里检查出口/刷新令牌，或 cd /root/grok-pool && docker compose up -d --force-recreate，别只 restart。"
            % (minutes, reason))


def recover_text(minutes):
    return "grok 号池恢复了：断了 %d 分钟。" % minutes


def _minutes(since, now):
    return max(0, int((now - (since or now)) / 60))


def _clock(now):
    """now 可以是个取时间的函数（默认 time.time），也接受直接给的时间戳。"""
    return float(now() if callable(now) else now)


def _post_now(text, url, post):
    """同步发完再返回 —— 不用 brain_alert._send：它起后台线程，脚本一退出消息可能还在路上。"""
    try:
        brain_alert.log("brain alert sent status=%s" % post(url, text))
        return True
    except urllib.error.HTTPError as exc:
        brain_alert.log("brain alert failed status=%s" % exc.code)
    except Exception as exc:                                  # noqa: BLE001
        brain_alert.log("brain alert failed status=0 error=%s" % type(exc).__name__)
    return False


# ── 一次探活 + 按规则告警 ───────────────────────────────────────────────────
def run_once(
    *,
    now=time.time,
    post=None,
    root=None,
    opener=None,
    admin_config=None,
    admin_env=None,
    min_valid=MIN_VALID_BUILD_TOKENS,
):
    """探一次、该发就发、落一次 state。返回这次写下的 state（测试直接看它）。"""
    root = Path(root) if root is not None else BRAIN_DIR
    path = state_path(root)
    post = post or functools.partial(brain_alert.post_webhook, username=DISCORD_USERNAME)
    stamp = _clock(now)
    base, key = pool_target(root)
    ok, reason, checks = probe_all(
        base,
        key,
        now_ts=stamp,
        admin_config=admin_config,
        admin_env=admin_env,
        min_valid=min_valid,
        opener=opener,
    )

    st = load_state(path)
    st["ok"] = ok
    st["checked_at"] = stamp
    st["checks"] = checks

    if ok:
        st["reason"] = None
        started = st.get("since")
        alerted = st.get("alerted_at") is not None
        st["since"] = None
        st["alerted_at"] = None
        if not alerted:
            # 没告警过：只清零，不读 webhook、不发东西（也不写日志）
            save_state(st, path)
            return st
        minutes = _minutes(started, stamp)
        save_state(st, path)
        brain_alert.log("grok pool recovered minutes=%d" % minutes)
        url = brain_alert.webhook_url()
        if not url:
            brain_alert.log("brain alert skipped reason=no_webhook")
        else:
            _post_now(recover_text(minutes), url, post)
        return st

    st["reason"] = reason
    if st.get("since") is None:
        st["since"] = stamp
        # 每 2 分钟探一次，只在开头记一行：断了至少日志里有痕迹
        brain_alert.log("grok pool down reason=%s" % (reason or "unknown"))
    due = (stamp - float(st["since"]) >= ALERT_AFTER_S and
           (st.get("alerted_at") is None or stamp - float(st["alerted_at"]) >= brain_alert.REPEAT_AFTER_S))
    if not due:
        save_state(st, path)
        return st
    url = brain_alert.webhook_url()
    if not url:
        # 没 webhook 就不算发过：不记 alerted_at，下一次探不通还会再试
        brain_alert.log("brain alert skipped reason=no_webhook")
        save_state(st, path)
        return st
    st["alerted_at"] = stamp
    save_state(st, path)          # 先落盘再发：发到一半被杀掉也不会每 2 分钟重发一遍
    _post_now(alert_text(_minutes(st["since"], stamp), reason or "unknown"), url, post)
    return st


def main(argv=None, *, now=time.time, post=None, root=None, opener=None, admin_config=None, admin_env=None):
    """命令行入口：默认探一次就走；--print-state 只读 state 文件（不探、不发、不写）。"""
    argv = list(sys.argv[1:] if argv is None else argv)
    root = Path(root) if root is not None else BRAIN_DIR
    if "--print-state" in argv:
        print(json.dumps(load_state(state_path(root)), ensure_ascii=False))
        return 0
    try:
        run_once(now=now, post=post, root=root, opener=opener, admin_config=admin_config, admin_env=admin_env)
    except Exception as exc:                                  # noqa: BLE001 - 定时任务不能因为探针自己出错就炸
        brain_alert.log("grok pool probe failed error=%s" % type(exc).__name__)
    return 0


if __name__ == "__main__":
    sys.exit(main())
