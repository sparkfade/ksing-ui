#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ksing-ui server - AnyTLS 入站 + Shadowsocks 分流出站 中控面板后端

仅使用 Python 标准库。数据层复用 sbtool.py (同目录)。
功能:
  - 管理员/普通用户登录 (HMAC 签名令牌, 用户仅可见自己的节点与订阅链接)
  - REST API: 出站(SS) / 用户(AnyTLS) / 分流规则(可按节点/用户) / 服务器节点 / 流量 / 设置 / 核心控制
  - 订阅: GET /sub/<token> (浏览器访问为落地页, 客户端拉取为 base64 订阅, 每节点一条链接)
  - 节点下发: 独立 HTTPS agent 通道 (自签证书 + 节点 token), 裸核 sing-box 拉取配置/上报流量
  - 静态托管 web/dist 前端 (SPA 回退到 index.html)

运行: python3 server.py [--dir <数据目录>] [--port <面板端口>]
"""

import base64
from collections import deque
import functools
import hashlib
import html
import http.client
import json
import hmac
import ipaddress
import mimetypes
import os
import re
import secrets
import shlex
import shutil
import signal
import socket
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
import urllib.parse
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer

# C/POSIX locale 的主机 stdout 是 latin-1, 中文输出会崩; 强制 UTF-8
for _f in (sys.stdout, sys.stderr):
    try:
        _f.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import access_logs  # noqa: E402
import sbtool  # noqa: E402
import subscription_templates  # noqa: E402
import telegram_node_alerts  # noqa: E402
import telegram_reports  # noqa: E402
import telegram_setup  # noqa: E402

# sbtool 为 CLI 管道把 SIGPIPE 恢复成了默认处置(终止进程); 面板是服务进程,
# 必须重新忽略: 客户端提前断开时写 socket 只应抛 BrokenPipeError (已被捕获),
# 否则一个提前关闭的连接就能让 SIGPIPE 杀掉整个面板 (未认证远程 DoS)
signal.signal(signal.SIGPIPE, signal.SIG_IGN)

ROOT = os.path.dirname(os.path.abspath(__file__))
WEB_DIST = os.path.join(ROOT, "web", "dist")
PANEL_NAME = "KSING-UI"
PANEL_VERSION = sbtool.VERSION
TOKEN_TTL = 7 * 86400

BASE = os.environ.get("SBTOOL_DIR") or os.path.join(ROOT, "sbdata")

PROC_LOCK = threading.RLock()  # 可重入: handler 持锁内还会调 sync_user_states
RULESET_IO_LOCK = threading.Lock()  # 只串行化规则集联网/写目录, 绝不阻塞节点心跳锁


# ------------------------------------------------------------------ helpers

class ApiError(Exception):
    def __init__(self, msg, code=400):
        super().__init__(msg)
        self.code = code


def b64url(data):
    return base64.urlsafe_b64encode(data).rstrip(b"=").decode("ascii")


def b64url_decode(text):
    return base64.urlsafe_b64decode(text + "=" * (-len(text) % 4))


def get_secret():
    """面板会话签名密钥: 首次使用时生成并持久化到 settings.json"""
    s = sbtool.get_settings(BASE)
    if s.get("panel_secret"):
        return s["panel_secret"]
    with PROC_LOCK:
        path = sbtool.paths(BASE)["settings"]
        raw = sbtool.load_json_strict(path, {})
        if not raw.get("panel_secret"):
            raw["panel_secret"] = b64url(os.urandom(32))
            sbtool.save_json(path, raw)
        return raw["panel_secret"]


def make_token(role, name, ver=""):
    payload = {"role": role, "name": name, "ver": ver, "exp": int(time.time()) + TOKEN_TTL}
    body = b64url(json.dumps(payload, separators=(",", ":")).encode())
    sig = b64url(hmac.new(get_secret().encode(), body.encode(), "sha256").digest())
    return "%s.%s" % (body, sig)


def parse_token(token):
    try:
        body, sig = token.split(".", 1)
        want = b64url(hmac.new(get_secret().encode(), body.encode(), "sha256").digest())
        if not hmac.compare_digest(sig, want):
            return None
        payload = json.loads(b64url_decode(body))
        if payload.get("exp", 0) < time.time():
            return None
        return payload
    except Exception:
        return None


def admin_ver(s):
    """管理员凭据版本: 用户名或密码变更后旧会话全部失效"""
    h = s.get("admin_pass_hash", "")
    credential = h + "\0" + s.get("admin_user", "admin")
    return hashlib.sha256(credential.encode()).hexdigest()[:16] if h else ""


def user_ver(u):
    """绑定到密码哈希及会话版本；删除后同名新账号不会继承旧会话。"""
    return hashlib.sha256(("%s\0%s" % (u.get("sv", 0), u.get("panel_password_hash", ""))).encode()).hexdigest()


def check_session(user, role):
    """校验令牌角色与凭据版本(密码修改/用户禁用后旧令牌立即失效)"""
    if user.get("role") != role:
        raise ApiError("无权访问", 403)
    if role == "admin":
        s = sbtool.get_settings(BASE)
        if not s["admin_pass_hash"] or user.get("name") != s["admin_user"] or user.get("ver") != admin_ver(s):
            raise ApiError("凭据已变更, 请重新登录", 401)
    else:
        u = sbtool.load_users(BASE).get(user.get("name", ""))
        if not u or not u.get("enable", True) or not u.get("panel_password_hash") \
                or user_ver(u) != user.get("ver"):
            raise ApiError("账号不可用或凭据已变更, 请重新登录", 401)


LOGIN_FAILS = {}  # ip -> [失败时间戳...], 登录/初始化限流
LOGIN_WINDOW = 300
LOGIN_MAX_FAILS = 10
LOGIN_MAX_TRACKED = 10000  # 最多跟踪的 IP 数 (防海量源 IP 如 IPv6 把内存撑爆)


def _prune_login_fails(now):
    """条目超限时清理过期/最旧记录 (迭代前快照, 防并发修改)"""
    if len(LOGIN_FAILS) <= LOGIN_MAX_TRACKED:
        return
    for ip, ts in list(LOGIN_FAILS.items()):
        if not ts or now - ts[-1] > LOGIN_WINDOW:
            LOGIN_FAILS.pop(ip, None)
    if len(LOGIN_FAILS) > LOGIN_MAX_TRACKED:
        oldest = sorted(LOGIN_FAILS.items(), key=lambda kv: kv[1][-1] if kv[1] else 0)
        for ip, _ in oldest[: len(oldest) // 2]:
            LOGIN_FAILS.pop(ip, None)


def rate_limit_check(ip):
    now = time.time()
    _prune_login_fails(now)
    fails = [t for t in LOGIN_FAILS.get(ip, []) if now - t < LOGIN_WINDOW]
    LOGIN_FAILS[ip] = fails
    if len(fails) >= LOGIN_MAX_FAILS:
        raise ApiError("尝试过于频繁, 请 %d 分钟后再试" % (LOGIN_WINDOW // 60), 429)


def rate_limit_fail(ip):
    _prune_login_fails(time.time())
    LOGIN_FAILS.setdefault(ip, []).append(time.time())


def sub_base_url(s):
    """订阅链接的对外基础地址: 优先 host 设置, 否则取请求 Host"""
    host = s.get("host") or ""
    return host


# ------------------------------------------------------------------ agent 通道 (节点下发)

def agent_cert_paths():
    d = os.path.join(BASE, "agent")
    return d, os.path.join(d, "cert.pem"), os.path.join(d, "key.pem")


def ensure_agent_cert():
    """agent 通道自签证书: 同时作为 agent 的信任锚 (CA 固定, 等效证书指纹锁定)"""
    d, cert, key = agent_cert_paths()
    if os.path.exists(cert) and os.path.exists(key):
        return cert, key
    os.makedirs(d, exist_ok=True)
    r = subprocess.run(["openssl", "req", "-x509", "-newkey", "rsa:2048", "-nodes",
                        "-days", "3650", "-subj", "/CN=ksing-panel-agent",
                        "-addext", "basicConstraints=critical,CA:TRUE",
                        "-addext", "subjectAltName=DNS:ksing-panel-agent",
                        "-keyout", key, "-out", cert],
                       capture_output=True, text=True)
    if r.returncode != 0:
        raise ApiError("生成 agent 证书失败(需要 openssl): %s" % r.stderr.strip(), 500)
    os.chmod(key, 0o600)
    os.chmod(cert, 0o644)
    return cert, key


def agent_cert_pem():
    _, cert, _ = agent_cert_paths()
    with open(cert, "r", encoding="ascii") as f:
        return f.read().strip()


def agent_cert_fingerprint():
    ensure_agent_cert()
    _, cert, _ = agent_cert_paths()
    r = subprocess.run(["openssl", "x509", "-in", cert, "-outform", "DER"],
                       capture_output=True)
    return hashlib.sha256(r.stdout).hexdigest()


def auth_agent(headers):
    """agent 通道认证: Bearer <节点token>, 常量时间比对 sha256; 返回 (sid, srv)"""
    auth = headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise ApiError("未认证", 401)
    token = auth[7:].strip()
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ApiError("令牌非法", 401)
    th = sbtool.hash_server_token(token)
    servers = sbtool.load_servers(BASE)
    for sid, srv in servers.items():
        if srv.get("token_hash") and hmac.compare_digest(th, srv["token_hash"]):
            if not srv.get("enabled", True):
                raise ApiError("节点已禁用", 403)
            return sid, srv, token
    raise ApiError("令牌无效", 401)


def auth_agent_install(headers):
    """安装令牌认证: 一次性, 仅供 /agent/activate 兑换永久节点令牌"""
    auth = headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise ApiError("未认证", 401)
    token = auth[7:].strip()
    if not re.fullmatch(r"[0-9a-f]{64}", token):
        raise ApiError("令牌非法", 401)
    ih = sbtool.hash_server_token(token)
    servers = sbtool.load_servers(BASE)
    for sid, srv in servers.items():
        if srv.get("install_hash") and hmac.compare_digest(ih, srv["install_hash"]):
            return sid, srv, token
    raise ApiError("安装令牌无效或已使用", 401)


def touch_server(sid, **fields):
    """更新节点运行状态字段 (last_seen / applied_hash / reported_ip 等)"""
    for key in ("reported_ip", "reported_ipv4", "reported_ipv6"):
        ip = fields.get(key)
        if ip and ip.startswith("::ffff:"):
            fields[key] = ip[7:]  # IPv4-mapped IPv6 归一化
    P = sbtool.paths(BASE)
    with PROC_LOCK:
        servers = sbtool.load_servers(BASE)
        if sid not in servers:
            return
        srv = servers[sid]
        if fields.get("online_users"):
            allowed = set()
            if srv["enabled"] and srv["token_hash"] and srv["users_mode"] != "none":
                allowed = set(sbtool.load_users(BASE))
                if srv["users_mode"] == "selected":
                    allowed.intersection_update(srv["users"])
            fields["online_users"] = sorted(allowed.intersection(fields["online_users"]))
        srv.update(fields)
        sbtool.save_servers(BASE, servers)
        return srv


def note_config_users(sid, cfg):
    """记录面板实际下发过的用户(90 天), 允许节点补报取消分配前产生的历史流量"""
    try:
        users = cfg["inbounds"][0]["users"]
        names = [str(u["name"]) for u in users]
    except (KeyError, IndexError, TypeError):
        return
    now = int(time.time())
    with PROC_LOCK:
        servers = sbtool.load_servers(BASE)
        srv = servers.get(sid)
        if not srv:
            return
        history = srv.get("config_users") or {}
        for name in names:
            history[name] = now
        srv["config_users"] = {n: int(ts) for n, ts in history.items()
                               if now - int(ts) < 90 * 86400}
        sbtool.save_servers(BASE, servers)


def install_script_hash():
    with open(os.path.join(ROOT, "install_node.sh"), "rb") as f:
        return hashlib.sha256(f.read()).hexdigest()


def install_command(sid, token, hostport, scheme="http"):
    """一键部署命令: 脚本哈希 + CA 指纹双校验, 闭合 TOFU 引导链。
    面板与 agent 同端口; hostport 含对外端口 (反代友好)。"""
    url = "%s://%s" % (scheme, hostport)
    args = " ".join(shlex.quote(v) for v in (url, sid, token, agent_cert_fingerprint()))
    return ("(tmp=$(mktemp -d) && trap 'rm -f -- \"$tmp/install.sh\"; rmdir -- \"$tmp\"' EXIT"
            " && curl -q -fsk --max-time 60 %s -o \"$tmp/install.sh\""
            " && (cd -- \"$tmp\" && printf '%%s  install.sh\\n' %s | sha256sum -c)"
            " && bash \"$tmp/install.sh\" %s)"
            % (shlex.quote(url + "/agent/install.sh"), shlex.quote(install_script_hash()), args))


_BUNDLE_CACHE = {}  # sid -> (cache_key, bundle_hash); 输入文件 mtime 不变则复用
_KEY_CACHE = {"at": 0.0, "key": None}  # 全局输入指纹, 5 秒内复用, 长轮询每秒 tick 只花几次 stat
_CONFPULL = {}  # sid -> 进行中的长轮询数
_CONFPULL_LOCK = threading.Lock()
REPORTED_IP_GRACE = 600  # 单族上报为空时保留旧值的宽限期 (防解析器抖动/agent 重启导致订阅闪断)


def _input_key(sid, srv):
    if time.time() - _KEY_CACHE["at"] < 5 and _KEY_CACHE["key"] is not None:
        g = _KEY_CACHE["key"]
    else:
        P = sbtool.paths(BASE)
        g = []
        # traffic 也纳入: 流量耗尽即刻失效缓存重算下发, 不必等 janitor 翻 exceeded 标志
        for k in ("routes", "users", "nodes", "settings", "catalog", "traffic"):
            try:
                g.append(os.path.getmtime(P[k]))
            except OSError:
                g.append(0)
        # 规则集内容变化必经 update 重写 catalog.json, 用其 mtime 代理数千个文件的 stat
        _KEY_CACHE.update(at=time.time(), key=tuple(g))
    return tuple(map(str, g)) + (str(srv.get("port")), srv.get("token_hash", ""),
                                 str(srv.get("users_mode") or ""),
                                 str(tuple(srv.get("users") or [])),
                                 str(bool(srv.get("enabled", True))),
                                 str(srv.get("domain")), str(srv.get("domain6")),
                                 str(srv.get("ip_mode")), str(srv.get("cert_mode")),
                                 str(srv.get("acme_email")), sbtool.family_status_key(srv))


def desired_hash(sid):
    """节点当前期望配置 hash (两级缓存, 长轮询每秒 tick 几乎零成本)"""
    servers = sbtool.load_servers(BASE)
    srv = servers.get(sid)
    if not srv:
        return ""
    key = _input_key(sid, srv)
    hit = _BUNDLE_CACHE.get(sid)
    if hit and hit[0] == key:
        return hit[1]
    try:
        h = sbtool.server_bundle(BASE, sid)["hash"]
    except Exception:
        h = ""
    _BUNDLE_CACHE[sid] = (key, h)
    return h


def server_view(sid, srv, traffic=None):
    t = (traffic or {}).get("servers", {}).get(sid, {})
    applied = srv.get("applied_hash", "")
    want = desired_hash(sid) if srv.get("enabled", True) else ""
    ip_status = sbtool.server_family_status(srv)
    return {
        "sid": sid,
        "name": srv.get("name", sid),
        "port": srv.get("port"),
        "domain": srv.get("domain", ""),
        "domain6": srv.get("domain6", ""),
        "dns_managed": bool(srv.get("dns_managed")),
        "dns_sync": srv.get("dns_sync") or {},
        "ip_mode": srv.get("ip_mode") or "dual",
        "cert_mode": srv.get("cert_mode") or "",
        "self_cert_domain": srv.get("self_cert_domain", ""),
        "self_cert_status": srv.get("self_cert_status", ""),
        "self_cert_error": srv.get("self_cert_error", ""),
        "self_cert_dns": srv.get("self_cert_dns", []),
        "self_cert_fetched_serial": srv.get("self_cert_fetched_serial", ""),
        "self_cert_fetched_sans": srv.get("self_cert_fetched_sans", []),
        "self_cert_pin": srv.get("self_cert_pin", ""),
        "self_cert_at": srv.get("self_cert_at", 0),
        "acme_email": srv.get("acme_email", ""),
        "cert_not_after": srv.get("cert_not_after", 0),
        "cert_issuer": srv.get("cert_issuer", ""),
        "reported_ip": srv.get("reported_ip") or "",
        "reported_ipv4": srv.get("reported_ipv4") or "",
        "reported_ipv6": srv.get("reported_ipv6") or "",
        "ip_status": ip_status,
        "users": srv.get("users", []),
        "users_mode": srv.get("users_mode") or ("selected" if srv.get("users") else "all"),
        "note": srv.get("note", ""),
        "enabled": bool(srv.get("enabled", True)),
        "created_at": srv.get("created_at", 0),
        "last_seen": srv.get("last_seen", 0),
        "online": bool(srv.get("last_seen")) and time.time() - srv["last_seen"] < sbtool.NODE_HEARTBEAT_TTL,
        "applied_hash": applied,
        "desired_hash": want,
        "synced": bool(applied and want and applied == want),
        "agent_version": srv.get("agent_version", ""),
        "agent_target_version": agent_release()[0],
        "agent_auto_update": srv.get("agent_auto_update", True),
        "agent_update_https": srv.get("agent_update_https"),
        "agent_update_error": srv.get("agent_update_error", ""),
        "sb_running": srv.get("sb_running"),
        "last_error": srv.get("last_error", ""),
        "traffic": {"up": t.get("up", 0), "down": t.get("down", 0)},
        "traffic_multiplier": srv["traffic_multiplier_pct"] / 100,
    }


def user_server_links(name, u):
    """用户可见节点列表: [(节点名, anytls链接)], 只含已启用且分配了该用户的节点"""
    return [(n["name"], n["link"]) for n in user_nodes(name, u)]


def fmt_sub_size(n):
    """订阅信息节点的流量文本: 512 M / 1.5 G / 100 G"""
    if not n or n <= 0:
        return "0 B"
    units = ["B", "KB", "M", "G", "T"]
    v = float(n)
    i = 0
    while v >= 1024 and i < len(units) - 1:
        v /= 1024
        i += 1
    s = ("%.1f" % v).rstrip("0").rstrip(".")
    return "%s %s" % (s, units[i])


INFO_SOCKS_ADDR = "127.0.0.1"   # 信息节点地址: 客户端本机回环, 连不上 = 不可用
INFO_SOCKS_PORT = 65535         # port 0 会被部分客户端当无效节点过滤掉, 用 65535
INFO_SOCKS_USERINFO = base64.b64encode(b":").decode().rstrip("=")  # "Og": socks:// 分享链接的空用户信息 (base64("user:pass") 去补位)


def sub_info_nodes(v):
    """订阅信息节点: 两个不可用的 socks (127.0.0.1:65535), 名称即流量/到期状态,
    常驻显示在客户端节点列表里, 每次拉订阅随流量/时间更新;
    过期/耗尽后订阅只剩这两个节点, 客户端一眼可见原因"""
    nodes = []
    used = v["traffic"]["up"] + v["traffic"]["down"]
    limit = v["traffic_limit"]
    if limit:
        remain = max(0, limit - used)
        prefix = "流量已耗尽 | " if remain <= 0 else ""
        nodes.append({"name": "%s已使用 %s/剩余 %s | 总流量 %s"
                      % (prefix, fmt_sub_size(used), fmt_sub_size(remain),
                         fmt_sub_size(limit)),
                      "server": INFO_SOCKS_ADDR, "port": INFO_SOCKS_PORT, "socks": True})
    else:
        nodes.append({"name": "已使用 %s | 总流量 不限" % fmt_sub_size(used),
                      "server": INFO_SOCKS_ADDR, "port": INFO_SOCKS_PORT, "socks": True})
    exp = v["expire_at"]
    if exp:
        d = time.strftime("%Y年%m月%d日", time.localtime(exp))
        if exp < time.time():
            name = "订阅已过期 | %s已到期" % d
        else:
            days = max(0, int(-((time.time() - exp) // 86400)))
            name = "订阅剩余 %d 天 | %s到期" % (days, d)
    else:
        name = "订阅永久有效 | 不过期"
    nodes.append({"name": name, "server": INFO_SOCKS_ADDR, "port": INFO_SOCKS_PORT, "socks": True})
    return nodes


def user_nodes(name, u):
    """用户可见节点详情; 双栈节点拆成 IPv4/IPv6 两条订阅, 流量仍计入同一节点"""
    if not sbtool.user_active(BASE, name, u):
        return []
    s = sbtool.get_settings(BASE)
    servers = sbtool.load_servers(BASE)
    out = []
    for sid, srv in servers.items():
        if not srv.get("enabled", True):
            continue
        mode = srv.get("users_mode") or ("selected" if srv.get("users") else "all")
        if mode == "none" or (mode == "selected" and name not in (srv.get("users") or [])):
            continue
        status = sbtool.server_family_status(srv)
        active = [family for family in ("ipv4", "ipv6")
                  if status[family]["enabled"] and status[family]["active"] and status[family]["address"]]
        for family in active:
            addr = status[family]["address"]
            sni = sbtool.server_sni(s, srv, family)
            insecure = sbtool.server_insecure(srv)
            q = "security=tls&type=tcp&headerType=none"
            if sni:
                q = "security=tls&sni=%s&type=tcp&headerType=none" % urllib.parse.quote(sni, safe="")
            if insecure:
                q += "&allowInsecure=1&insecure=1"
            link_addr = "[%s]" % addr if ":" in addr and not addr.startswith("[") else addr
            display_name = srv.get("name", sid)
            if len(active) > 1:
                display_name += " | " + ("IPv4" if family == "ipv4" else "IPv6")
            if srv["traffic_multiplier_pct"] != 100:
                display_name += " | %sx" % (srv["traffic_multiplier_pct"] / 100)
            link = "anytls://%s@%s:%d?%s#%s" % (
                urllib.parse.quote(u["password"], safe=""), link_addr, srv["port"], q,
                urllib.parse.quote(display_name, safe=""))
            out.append({"sid": sid if len(active) == 1 else "%s-%s" % (sid, family),
                        "server_sid": sid, "ip_version": family, "name": display_name,
                        "server": addr, "port": srv["port"],
                        "password": u["password"], "sni": sni, "insecure": insecure,
                        "link": link})
    return out



def call_sbtool(fn, *args, **kwargs):
    """调用 sbtool 的函数, 把 die() 的 SystemExit + stderr 消息转成 ApiError 透传到前端"""
    import contextlib
    import io
    buf = io.StringIO()
    try:
        with contextlib.redirect_stderr(buf):
            return fn(*args, **kwargs)
    except SystemExit:
        msg = buf.getvalue().strip() or "操作失败"
        raise ApiError(msg)


def split_host_port(h):
    """拆 host[:port], 支持 [v6]:port; 返回 (host, port或None)"""
    h = (h or "").strip()
    if h.startswith("["):
        m = re.fullmatch(r"(\[[0-9a-fA-F:]+\])(?::([0-9]{1,5}))?", h)
        if m:
            try:
                ipaddress.IPv6Address(m[1][1:-1])
            except ValueError:
                return "", None
    else:
        m = re.fullmatch(r"([A-Za-z0-9.\-]+)(?::([0-9]{1,5}))?", h)
    if not m:
        return "", None
    port = int(m[2]) if m[2] else None
    return (m[1], port) if port is None or 1 <= port <= 65535 else ("", None)


def request_host_port(headers):
    """请求的 Host 整串 (含端口), 校验后返回; 非法返回空"""
    h = (headers.get("Host", "") or "").strip()
    host, _ = split_host_port(h)
    return h if host else ""


def request_host(ctx_headers):
    """取请求的 Host 主机名 (校验白名单, 防 Host 头注入); 非法时回退 settings.host"""
    host, _ = split_host_port(ctx_headers.get("Host", "") or "")
    if host:
        return host
    s = sbtool.get_settings(BASE)
    h, _ = split_host_port(s.get("host") or "")
    return h or "127.0.0.1"


def sub_base(s, req_hostport="", scheme="http"):
    """订阅地址的对外 base。
    优先自定义 sub_host[:port]; 其次 host 设置; 默认跟随请求 Host (含反代后的对外端口)。
    sub_port 非 0 时强制覆盖端口。"""
    panel_port = int(s.get("panel_port") or 8080)
    sub_port = int(s.get("sub_port") or 0)
    if s.get("sub_host") or s.get("host"):
        raw = s.get("sub_host") or s.get("host")
        host, port = split_host_port(raw)
        port = sub_port or port or panel_port
    else:
        host, port = split_host_port(req_hostport)
        if not host:
            host, port = "127.0.0.1", panel_port
        port = sub_port or port  # 跟随请求 Host 的端口 (反代友好); Host 无端口则省略
    if port and not ((scheme == "http" and port == 80) or (scheme == "https" and port == 443)):
        return "%s://%s:%d" % (scheme, host, port)
    return "%s://%s" % (scheme, host)


def sub_url_for(s, token, req_host="", scheme="http"):
    return "%s/%s/%s" % (sub_base(s, req_host, scheme), s.get("sub_path") or "sub", token)


def user_view(name, u, s, req_host="", scheme="http"):
    links = user_server_links(name, u) if u.get("enable") else []
    sub_url = sub_url_for(s, u["token"], req_host, scheme)
    tr = sbtool.effective_usage(BASE, name)
    servers = sbtool.load_servers(BASE)

    def assigned(srv):
        mode = srv.get("users_mode") or ("selected" if srv.get("users") else "all")
        return mode == "all" or (mode == "selected" and name in (srv.get("users") or []))

    member = [sid for sid, srv in servers.items() if srv.get("enabled", True) and assigned(srv)]
    assigned_servers = [sid for sid, srv in servers.items() if assigned(srv)]
    active = sbtool.user_active(BASE, name, u)
    return {
        "name": name,
        "enable": bool(u.get("enable", True)),
        "email": u.get("email", ""),
        "active": active,
        "password": u["password"],
        "token": u["token"],
        "note": u.get("note", ""),
        "created_at": u.get("created_at", 0),
        "has_panel_password": bool(u.get("panel_password_hash")),
        "link": links[0][1] if links else "",
        "links": [l for _, l in links],
        "servers": member,
        "assigned_servers": assigned_servers,
        "sub_url": sub_url,
        "sub_urls": {"singbox": sub_url + "?type=singbox", "clash": sub_url + "?type=clash",
                     "v2ray": sub_url} if sub_url else {},
        "traffic": {"up": tr.get("up", 0), "down": tr.get("down", 0)},
        "traffic_limit": int(u.get("traffic_limit") or 0),
        "expire_at": int(u.get("expire_at") or 0),
        "reset_day": int(u.get("reset_day") or 0),
    }


# ------------------------------------------------------------------ API handlers
# 每个 handler: fn(ctx) -> (status_code, obj) ; ctx 含 .body .query .user .match

def h_meta(ctx):
    s = sbtool.get_settings(BASE)
    return 200, {
        "name": PANEL_NAME, "version": PANEL_VERSION,
        "setup_needed": not s.get("admin_pass_hash"),
    }


def h_setup(ctx):
    rate_limit_check(ctx.client_ip)
    s = sbtool.get_settings(BASE)
    if s.get("admin_pass_hash"):
        raise ApiError("管理员已初始化", 403)
    username = (ctx.body.get("username") or "").strip() or "admin"
    password = ctx.body.get("password") or ""
    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", username):
        raise ApiError("用户名仅限字母/数字/_/-, 1-32 位")
    if len(password) < 6:
        raise ApiError("密码至少 6 位")
    with PROC_LOCK:  # 防并发重复初始化
        raw = sbtool.load_json_strict(sbtool.paths(BASE)["settings"], {})
        if raw.get("admin_pass_hash"):
            raise ApiError("管理员已初始化", 403)
        raw["admin_user"] = username
        raw["admin_pass_hash"] = sbtool.hash_password(password)
        sbtool.save_json(sbtool.paths(BASE)["settings"], raw)
        token = make_token("admin", username, admin_ver(raw))
    return 200, {"token": token, "role": "admin", "name": username}


def h_login(ctx):
    rate_limit_check(ctx.client_ip)
    identifier = ctx.body.get("username", "")
    username = identifier.strip() if isinstance(identifier, str) else ""
    password = ctx.body.get("password") or ""
    s = sbtool.get_settings(BASE)
    if not s.get("admin_pass_hash"):
        raise ApiError("面板未初始化, 请先设置管理员密码", 403)
    if username == s.get("admin_user", "admin"):
        if sbtool.verify_password(password, s["admin_pass_hash"]):
            LOGIN_FAILS.pop(ctx.client_ip, None)
            return 200, {"token": make_token("admin", username, admin_ver(s)),
                         "role": "admin", "name": username}
        rate_limit_fail(ctx.client_ip)
        time.sleep(0.5)
        raise ApiError("账号或密码错误", 401)
    users = sbtool.load_users(BASE)
    if "@" in username:
        try:
            email = sbtool.normalize_user_email(username)
        except ValueError:
            email = ""
        owners = sbtool.email_owners(users, email) if email else []
        # 始终用稳定的用户名签发会话；如存储数据含重复别名则拒绝邮箱登录。
        username = owners[0] if len(owners) == 1 else None
    u = users.get(username)
    if u and u.get("panel_password_hash") and u.get("enable", True):
        if sbtool.verify_password(password, u["panel_password_hash"]):
            LOGIN_FAILS.pop(ctx.client_ip, None)
            return 200, {"token": make_token("user", username, user_ver(u)),
                         "role": "user", "name": username}
    rate_limit_fail(ctx.client_ip)
    time.sleep(0.5)
    raise ApiError("账号或密码错误", 401)


def h_status(ctx):
    s = sbtool.get_settings(BASE)
    users = sbtool.load_users(BASE)
    nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
    servers = sbtool.load_servers(BASE)
    online = sum(1 for sv in servers.values()
                 if sv.get("last_seen") and time.time() - sv["last_seen"] < sbtool.NODE_HEARTBEAT_TTL)
    rc = sbtool.load_json_strict(sbtool.paths(BASE)["routes"], {"rules": []})
    cat = sbtool.load_json_strict(sbtool.paths(BASE)["catalog"], {})
    return 200, {
        "counts": {"users": len(users), "nodes": len(nodes),
                   "servers": len(servers), "servers_online": online,
                   "rules": len(rc.get("rules", [])), "rulesets": len(cat)},
        "server": {"host": s.get("host") or "", "sni": s.get("sni") or "",
                   "panel_port": s.get("panel_port", 8080)},
    }


# ---- nodes

def h_nodes_list(ctx):
    return 200, sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})


def h_nodes_parse(ctx):
    """解析单条 ss:// 或 anytls:// 分享链接, 返回表单字段 (添加页一键填充用)"""
    link = (ctx.body.get("link") or "").strip()
    if not link:
        raise ApiError("需要 link")
    low = link.lower()
    if low.startswith("anytls://"):
        info = call_sbtool(sbtool.parse_anytls_link, link)
        return 200, {
            "type": "anytls",
            "tag": info["tag"], "server": info["server"], "server_port": info["port"],
            "password": info["password"], "sni": info["sni"], "insecure": info["insecure"],
        }
    if low.startswith("ss://"):
        info = call_sbtool(sbtool.parse_ss_link, link)
        return 200, {
            "type": "ss",
            "tag": info["tag"], "server": info["server"], "server_port": info["port"],
            "method": info["method"], "password": info["password"],
            "plugin": info["plugin"] or "", "plugin_opts": info["plugin_opts"] or "",
        }
    raise ApiError("仅支持 ss:// 或 anytls:// 链接")


def h_nodes_add(ctx):
    b = ctx.body
    tag = (b.get("tag") or "").strip()
    if not tag:
        raise ApiError("需要 tag")
    if b.get("type") == "anytls":
        node = {"type": "anytls",
                "server": (b.get("server") or "").strip(),
                "server_port": int(b.get("server_port") or 0),
                "password": b.get("password") or "",
                "sni": (b.get("sni") or "").strip(),
                "insecure": bool(b.get("insecure"))}
    else:
        node = {
            "server": (b.get("server") or "").strip(),
            "server_port": int(b.get("server_port") or 0),
            "method": (b.get("method") or "").strip(),
            "password": b.get("password") or "",
        }
        if not node["server"]:
            raise ApiError("需要 server")
        if b.get("udp_over_tcp"):
            node["udp_over_tcp"] = True
        if b.get("plugin"):
            node["plugin"] = b["plugin"]
            node["plugin_opts"] = b.get("plugin_opts", "")
    with PROC_LOCK:
        nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
        call_sbtool(sbtool.add_node, nodes, tag, node, force=bool(b.get("force")))
        sbtool.save_json(sbtool.paths(BASE)["nodes"], nodes)
    return 200, {"ok": True}


def h_nodes_update(ctx):
    tag = ctx.match.group(1)
    with PROC_LOCK:
        nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
        if tag not in nodes:
            raise ApiError("节点不存在", 404)
        b = ctx.body
        node = nodes[tag]
        if node.get("type") == "anytls":
            for k in ("server", "sni"):
                if k in b:
                    node[k] = (b[k] or "").strip()
            if "password" in b:
                node["password"] = b["password"] or ""
            if "server_port" in b:
                node["server_port"] = int(b["server_port"])
            if "insecure" in b:
                node["insecure"] = bool(b["insecure"])
            call_sbtool(sbtool.validate_anytls_node, node)
        else:
            for k in ("server", "method", "password", "plugin", "plugin_opts"):
                if k in b:
                    node[k] = b[k]
            if "server_port" in b:
                node["server_port"] = int(b["server_port"])
            if "udp_over_tcp" in b:
                if b["udp_over_tcp"]:
                    node["udp_over_tcp"] = True
                else:
                    node.pop("udp_over_tcp", None)
            call_sbtool(sbtool.validate_node, node["method"], node["password"],
                        node["server_port"], node.get("plugin", ""))
        new_tag = (b.get("new_tag") or "").strip()
        if new_tag and new_tag != tag:
            call_sbtool(sbtool.validate_node_tag, new_tag)
            if new_tag in nodes:
                raise ApiError("新 tag 不可用")
            del nodes[tag]
            nodes[new_tag] = node
            # 同步引用该 tag 的分流规则和全局默认出站
            rc = sbtool.load_json_strict(sbtool.paths(BASE)["routes"], {"rules": [], "final": None, "user_final": {}})
            changed = False
            for r in rc.get("rules", []):
                if r.get("outbound") == tag:
                    r["outbound"] = new_tag
                    changed = True
            if rc.get("final") == tag:
                rc["final"] = new_tag
                changed = True
            for u, t in rc.get("user_final", {}).items():
                if t == tag:
                    rc["user_final"][u] = new_tag
                    changed = True
            if changed:
                sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
            settings = sbtool.load_json_strict(sbtool.paths(BASE)["settings"], {})
            if settings.get("final") == tag:
                settings["final"] = new_tag
                sbtool.save_json(sbtool.paths(BASE)["settings"], settings)
        sbtool.save_json(sbtool.paths(BASE)["nodes"], nodes)
    return 200, {"ok": True}


def h_nodes_del(ctx):
    tag = ctx.match.group(1)
    with PROC_LOCK:
        nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
        if tag not in nodes:
            raise ApiError("节点不存在", 404)
        # 检查分流规则、用户默认出口和全局默认出站引用
        rc = sbtool.load_json_strict(sbtool.paths(BASE)["routes"], {"rules": [], "final": None, "user_final": {}})
        settings = sbtool.load_json_strict(sbtool.paths(BASE)["settings"], {})
        refs = [i for i, r in enumerate(rc.get("rules", [])) if r.get("outbound") == tag]
        if (rc.get("final") == tag or settings.get("final") == tag
                or tag in rc.get("user_final", {}).values() or refs):
            raise ApiError("节点仍被分流规则/默认出口引用, 请先调整相关规则")
        del nodes[tag]
        sbtool.save_json(sbtool.paths(BASE)["nodes"], nodes)
    return 200, {"ok": True}


# ---- 出站测活

SB_BIN_CANDIDATES = ("sing-box", "/usr/local/bin/sing-box", "/usr/bin/sing-box",
                      "/opt/sing-box/sing-box")
PROBE_URL = "http://www.msftconnecttest.com/connecttest.txt"
PROBE_TEXT = b"Microsoft Connect Test"
PROBE_SLOTS = threading.BoundedSemaphore(2)


def find_singbox():
    """优先使用面板安装时打包、与本机架构匹配的核心。"""
    arch = {"x86_64": "amd64", "aarch64": "arm64", "amd64": "amd64", "arm64": "arm64"}.get(os.uname().machine)
    candidates = SB_BIN_CANDIDATES
    if arch:
        candidates = (os.path.abspath(os.path.join(BASE, "bin", f"sing-box-linux-{arch}")),) + candidates
    for c in candidates:
        try:
            p = shutil.which(c) if "/" not in c else (c if os.path.isfile(c) and os.access(c, os.X_OK) else None)
        except OSError:
            p = None
        if p:
            return p
    return ""


def _probe_through_local(port, password):
    target = urllib.parse.urlsplit(PROBE_URL)
    auth = base64.b64encode(("test-ksing:" + password).encode()).decode("ascii")
    client = http.client.HTTPConnection("127.0.0.1", port, timeout=12)
    try:
        start = time.monotonic()
        client.set_tunnel(target.hostname, target.port or 80, headers={"Proxy-Authorization": "Basic " + auth})
        client.request("GET", target.path, headers={"Host": target.netloc, "Connection": "close"})
        with client.getresponse() as resp:
            if resp.status != 200:
                return {"ok": False, "mode": "proxy", "error": "探测站点返回非预期 HTTP 状态码 %d" % resp.status}
            if resp.read(len(PROBE_TEXT) + 1) != PROBE_TEXT:
                return {"ok": False, "mode": "proxy", "error": "探测站点正文与 Microsoft Connect Test 不一致"}
        latency = int((time.monotonic() - start) * 1000)
        return {"ok": True, "mode": "proxy", "latency_ms": latency, "detail": "经 test-ksing 收到 Microsoft Connect Test"}
    finally:
        client.close()


def _test_via_singbox(sb_bin, node):
    """通过隔离的 test-ksing 建立真实代理连接，不读取系统代理环境，也不直连兜底。"""
    with socket.socket() as reservation:
        reservation.bind(("127.0.0.1", 0))
        port = reservation.getsockname()[1]
    password = secrets.token_urlsafe(24)
    cfg = {
        "log": {"level": "error"},
        "dns": {"servers": [{"type": "local", "tag": "system"}], "final": "system"},
        "inbounds": [{"type": "mixed", "tag": "test-ksing-in", "listen": "127.0.0.1", "listen_port": port,
                      "users": [{"username": "test-ksing", "password": password}]}],
        "outbounds": [sbtool.node_outbound("test-ksing", node)],
        "route": {"final": "test-ksing", "default_domain_resolver": "system"},
    }
    with tempfile.TemporaryDirectory(prefix="test-ksing-") as td:
        cfgp = os.path.join(td, "cfg.json")
        with os.fdopen(os.open(cfgp, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600), "w") as f:
            json.dump(cfg, f)
        try:
            proc = subprocess.Popen([sb_bin, "run", "-c", cfgp, "-D", td],
                                    stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        except OSError:
            return {"ok": False, "mode": "proxy", "error": "无法启动中控的 test-ksing 核心"}
        try:
            deadline = time.monotonic() + 5
            while time.monotonic() < deadline:
                if proc.poll() is not None:
                    return {"ok": False, "mode": "proxy", "error": "test-ksing 启动失败，请检查核心和出站配置"}
                try:
                    with socket.create_connection(("127.0.0.1", port), timeout=0.5):
                        pass
                    break
                except OSError:
                    time.sleep(0.1)
            else:
                return {"ok": False, "mode": "proxy", "error": "test-ksing 启动超时"}
            return _probe_through_local(port, password)
        except TimeoutError:
            return {"ok": False, "mode": "proxy", "error": "经该出站访问探测站点超时"}
        except (OSError, http.client.HTTPException):
            return {"ok": False, "mode": "proxy", "error": "代理连接失败，请检查节点可达性、认证、证书及出站网络"}
        finally:
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    proc.wait()


def h_nodes_test(ctx):
    tag = ctx.match.group(1)
    nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
    if tag not in nodes:
        raise ApiError("节点不存在", 404)
    sb_bin = find_singbox()
    if not sb_bin:
        return 200, {"ok": False, "mode": "proxy", "error": "中控缺少 sing-box 核心，无法验证真实连接"}
    if not PROBE_SLOTS.acquire(blocking=False):
        raise ApiError("测试任务已满，请稍后重试", 429)
    try:
        return 200, _test_via_singbox(sb_bin, nodes[tag])
    finally:
        PROBE_SLOTS.release()


def h_nodes_import(ctx):
    text = ctx.body.get("text") or ""
    links = [l.strip() for l in text.splitlines()
             if l.strip().lower().startswith(("ss://", "anytls://"))]
    if not links:
        raise ApiError("未找到 ss:// 或 anytls:// 链接")
    results = []
    with PROC_LOCK:
        nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
        for link in links:
            try:
                if link.lower().startswith("anytls://"):
                    info = call_sbtool(sbtool.parse_anytls_link, link)
                    tag = info["tag"]
                    if not tag:
                        i = 1
                        while "anytls%d" % i in nodes:
                            i += 1
                        tag = "anytls%d" % i
                    node = {"type": "anytls",
                            "server": info["server"], "server_port": info["port"],
                            "password": info["password"],
                            "sni": info["sni"], "insecure": info["insecure"]}
                else:
                    info = call_sbtool(sbtool.parse_ss_link, link)
                    tag = info["tag"]
                    if not tag:
                        i = 1
                        while "ss%d" % i in nodes:
                            i += 1
                        tag = "ss%d" % i
                    node = {"server": info["server"], "server_port": info["port"],
                            "method": info["method"], "password": info["password"]}
                    if ctx.body.get("uot"):
                        node["udp_over_tcp"] = True
                    if info["plugin"]:
                        node["plugin"] = info["plugin"]
                        node["plugin_opts"] = info["plugin_opts"]
                if tag in nodes:
                    results.append({"tag": tag, "ok": False, "error": "tag 已存在"})
                    continue
                call_sbtool(sbtool.add_node, nodes, tag, node)
                results.append({"tag": tag, "ok": True,
                                "server": "%s:%d" % (node["server"], node["server_port"])})
            except ApiError as e:
                results.append({"tag": "", "ok": False, "error": str(e)})
            except Exception as e:
                results.append({"tag": "", "ok": False, "error": str(e)})
        sbtool.save_json(sbtool.paths(BASE)["nodes"], nodes)
    return 200, {"results": results}


# ---- users

def checked_user_email(users, name, value):
    try:
        return sbtool.validate_user_email(users, name, value)
    except sbtool.EmailInUse as e:
        raise ApiError(str(e), 409) from e
    except ValueError as e:
        raise ApiError(str(e)) from e


def checked_proxy_password(users, name, value):
    try:
        return sbtool.validate_proxy_password(users, name, value)
    except ValueError as e:
        raise ApiError(str(e)) from e


_LIVE_USERS = {}  # {sid: (presence_at, {name: {rate, client_ips}})}，由 PROC_LOCK 保护，仅存内存
_CONNECTION_JOBS = {}  # {sid: {request_id: job}}，短期保留在内存，由 PROC_LOCK 保护
MAX_CLIENT_IPS = 16
MAX_REPORT_CLIENT_IPS = 16000
MAX_LIVE_CONNECTIONS = 2048
MAX_USER_CONNECTIONS = 256
MAX_CLOSE_BATCH = 4
MAX_CONNECTION_JOBS = 32
CONNECTION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")


def presence_ttl(settings):
    return max(30, 2 * settings["node_heartbeat_interval"] + 10)


def live_rate(pair):
    if isinstance(pair, list) and len(pair) == 2 and all(
            type(v) in (int, float) and 0 <= v <= MAX_TRAFFIC_BYTES for v in pair):
        return {"up": pair[0], "down": pair[1]}
    return None


def live_source_ip(value):
    if not isinstance(value, str) or len(value) > 45 or "%" in value:
        return ""
    try:
        ip = ipaddress.ip_address(value)
    except ValueError:
        return ""
    return str(getattr(ip, "ipv4_mapped", None) or ip)


def sanitize_live_connections(snapshot, names, users):
    if not isinstance(snapshot, dict):
        return None
    entries, omitted = snapshot.get("rows"), snapshot.get("truncated")
    if not isinstance(entries, list) or len(entries) > MAX_LIVE_CONNECTIONS \
            or not isinstance(omitted, list) or len(omitted) > 10000:
        return None
    allowed = set(names) & users.keys()
    truncated = {name for name in omitted if isinstance(name, str) and name in allowed}
    connections, seen = {}, set()
    for entry in entries:
        if not isinstance(entry, dict):
            continue
        name, ident, at = entry.get("user"), entry.get("id"), entry.get("created_at")
        if not isinstance(name, str) or name not in allowed or not isinstance(ident, str) \
                or not CONNECTION_ID.fullmatch(ident) or ident in seen or type(at) is not int or not 0 < at < 10**14:
            continue
        account = users[name]
        if at < (account.get("access_log_created_ms") or (account.get("created_at") or 0) * 1000):
            continue
        rows = connections.setdefault(name, [])
        if len(rows) >= MAX_USER_CONNECTIONS:
            truncated.add(name)
            continue
        destination = entry.get("site")
        site = access_logs.site_name(destination) if isinstance(destination, str) else None
        port, network = entry.get("port"), entry.get("network")
        rows.append({
            "id": ident, "created_at": at, "client_ip": live_source_ip(entry.get("client_ip")),
            "site": site or "", "port": port if type(port) is int and 1 <= port <= 65535 else 0,
            "network": network if network in ("tcp", "udp") else "", "rate": live_rate(entry.get("rate")),
        })
        seen.add(ident)
    return connections, truncated


def record_user_live(sid, at, names, rates, ips, details=None):
    """只保留本次已获授权的连接快照。无测速样本不是 0 B/s。"""
    rates = rates if isinstance(rates, dict) and len(rates) <= 10000 else {}
    ips = ips if isinstance(ips, dict) and len(ips) <= 10000 else {}
    rows = {}
    ip_count = 0
    for name in names:
        row = {}
        rate = live_rate(rates.get(name))
        if rate is not None:
            row["rate"] = rate
        addresses = ips.get(name)
        if isinstance(addresses, list):
            valid = set()
            for address in addresses[:MAX_CLIENT_IPS]:
                if ip_count >= MAX_REPORT_CLIENT_IPS:
                    break
                ip = live_source_ip(address)
                if ip and ip not in valid:
                    valid.add(ip)
                    ip_count += 1
            if valid:
                row["client_ips"] = sorted(valid)
        if details is not None:
            connections, truncated = details
            row.update(connections=connections.get(name, []), connections_truncated=name in truncated)
        if row:
            rows[name] = row
    if rows:
        _LIVE_USERS[sid] = (at, rows)
    else:
        _LIVE_USERS.pop(sid, None)


def clear_user_presence(sid, srv, name=None):
    if name is None:
        srv.pop("online_users", None)
        srv.pop("presence_at", None)
        _LIVE_USERS.pop(sid, None)
        _CONNECTION_JOBS.pop(sid, None)
        return
    if sid in _CONNECTION_JOBS:
        _CONNECTION_JOBS[sid] = {rid: job for rid, job in _CONNECTION_JOBS[sid].items() if job["user"] != name}
    if sid in _LIVE_USERS:
        _LIVE_USERS[sid][1].pop(name, None)
    if name in srv.get("online_users", ()):
        srv["online_users"] = [n for n in srv["online_users"] if n != name]


def connected_nodes(servers, settings, now, only_user=None):
    online = {}
    ttl = presence_ttl(settings)
    with PROC_LOCK:
        for sid, srv in servers.items():
            if not srv["enabled"] or not srv["token_hash"] or srv.get("sb_running") is False or srv["users_mode"] == "none":
                continue
            at = srv.get("presence_at", 0)
            if not 0 <= now - at < ttl:
                continue
            snapshot = srv.get("online_users", [])
            if srv["users_mode"] == "selected":
                snapshot = set(srv["users"]).intersection(snapshot)
            if only_user is not None:
                snapshot = (only_user,) if only_user in snapshot else ()
            live_at, live = _LIVE_USERS.get(sid, (0, {}))
            for name in snapshot:
                row = live.get(name, {}) if live_at == at else {}
                online.setdefault(name, []).append({
                    "sid": sid, "name": srv["name"], "at": at, "rate": row.get("rate"),
                    "client_ips": row.get("client_ips", []),
                })
    return online


def user_live_rate(nodes):
    rates = [node["rate"] for node in nodes if node["rate"] is not None]
    return {"rate": {k: round(sum(r[k] for r in rates), 1) for k in ("up", "down")} if rates else None,
            "rate_partial": bool(rates and len(rates) < len(nodes))}


def user_list_status(name, u, usage, online, now):
    if not u.get("enable", True):
        return "disabled"
    if u.get("expire_at") and u["expire_at"] <= now:
        return "expired"
    if u.get("traffic_limit") and usage["up"] + usage["down"] >= u["traffic_limit"]:
        return "exhausted"
    return "online" if name in online else "offline"


def h_users_status(ctx):
    """列表轮询只取状态、速率及本周期用量，不返回 IP 或凭据。"""
    now = time.time()
    online = connected_nodes(sbtool.load_servers(BASE), sbtool.get_settings(BASE), now)
    traffic = sbtool.load_traffic(BASE)
    result = {}
    for name, u in sbtool.load_users(BASE).items():
        usage = sbtool.effective_usage(BASE, name, traffic)
        result[name] = {"status": user_list_status(name, u, usage, online, now), "traffic": usage,
                        **user_live_rate(online.get(name, []))}
    return 200, result


def h_users_list(ctx):
    s = sbtool.get_settings(BASE)
    users = sbtool.load_users(BASE)
    now = time.time()
    online = connected_nodes(sbtool.load_servers(BASE), s, now)
    host = request_host_port(ctx.headers)
    scheme = "https" if ctx.headers.get("X-Forwarded-Proto") == "https" else "http"
    rows = []
    for n, u in users.items():
        row = user_view(n, u, s, host, scheme)
        row["status"] = user_list_status(n, u, row["traffic"], online, now)
        row.update(user_live_rate(online.get(n, [])))
        rows.append(row)
    return 200, rows


def h_user_usage(ctx):
    name = ctx.match.group(1)
    u = sbtool.load_users(BASE).get(name)
    if u is None:
        raise ApiError("用户不存在", 404)
    now = time.time()
    servers = sbtool.load_servers(BASE)
    online = connected_nodes(servers, sbtool.get_settings(BASE), now, only_user=name)
    t = sbtool.load_traffic(BASE)
    usage = sbtool.effective_usage(BASE, name, t)
    lifetime = t["users"].get(name, {"up": 0, "down": 0})
    rows = []
    for sid, counters in t["servers"].items():
        stat = counters.get("users", {}).get(name)
        if stat is None:
            continue
        srv = servers.get(sid)
        billed = stat.get("billed", {})
        billing_partial = any(billed.get(f"tracked_{k}", 0) != stat[k] for k in ("up", "down"))
        rows.append({"sid": sid, "name": srv["name"] if srv else "已删除节点",
                     "up": stat["up"], "down": stat["down"], "billing_partial": billing_partial,
                     "billed": ({"up": billed.get("up", 0), "down": billed.get("down", 0)}
                                if billed or not billing_partial else None)})
    rows.sort(key=lambda r: (-(r["up"] + r["down"]), r["sid"]))
    actual_total = {k: sum(r[k] for r in rows) for k in ("up", "down")}
    # 老账本有用户历史计费总额，却没有按节点的计费记录，差额不分摊、不按现倍率重算。
    unattributed = {k: max(0, lifetime.get(k, 0) - sum((r["billed"] or {}).get(k, 0) for r in rows))
                    for k in ("up", "down")}
    offset = t["offsets"].get(name)
    # 旧版重置只保存计费基线；倍率可随时间变化，不能据此反推实际用量。
    actual = None
    if offset is None:
        actual = actual_total
    elif "actual" in offset:
        actual = {k: max(0, total - offset["actual"][k]) for k, total in actual_total.items()}
    return 200, {
        "name": name, "status": user_list_status(name, u, usage, online, now), "as_of": int(now),
        "traffic": usage, "lifetime": lifetime, "unattributed_billing": unattributed,
        "actual": actual, "actual_lifetime": actual_total,
        "traffic_limit": u["traffic_limit"], "reset_day": u["reset_day"], "expire_at": u["expire_at"],
        "since": t["offsets"].get(name, {}).get("since", 0),
        "connected": online.get(name, []),
        "nodes": rows,
    }


def _connection_jobs(sid, now):
    jobs = _CONNECTION_JOBS.get(sid, {})
    for request, job in list(jobs.items()):
        if now >= job["deadline"] + 120:
            del jobs[request]
        elif now >= job["deadline"] and job["status"] in ("queued", "sent"):
            job["status"] = "expired" if job["status"] == "queued" else "unknown"
    if not jobs:
        _CONNECTION_JOBS.pop(sid, None)
    return jobs


def _connection_job_view(sid, srv, job):
    return {**{k: job[k] for k in ("request", "connection", "status", "at")},
            "sid": sid, "node_name": srv["name"]}


def _connection_source_rates(rows, truncated):
    groups = {}
    for row in rows:
        group = groups.setdefault(row["client_ip"], {"count": 0, "samples": 0, "up": 0, "down": 0})
        group["count"] += 1
        rate = row["rate"]
        if rate is not None:
            group["samples"] += 1
            group["up"] += rate["up"]
            group["down"] += rate["down"]
    return [{
        "ip": ip, "count": g["count"], "partial": g["samples"] < g["count"] or truncated,
        "rate": {"up": round(g["up"], 1), "down": round(g["down"], 1)} if g["samples"] else None,
    } for ip, g in sorted(groups.items())]


def _stored_live_row(sid, name, at):
    live_at, rows = _LIVE_USERS.get(sid, (0, {}))
    return rows.get(name, {}) if live_at == at else {}


def h_user_connections(ctx):
    name = ctx.match.group(1)
    with PROC_LOCK:
        if name not in sbtool.load_users(BASE):
            raise ApiError("用户不存在", 404)
        now = time.time()
        servers = sbtool.load_servers(BASE)
        connected = connected_nodes(servers, sbtool.get_settings(BASE), now, only_user=name)
        nodes = []
        for node in connected.get(name, []):
            sid = node["sid"]
            live = _stored_live_row(sid, name, node["at"]) if servers[sid].get("agent_update_https") is True else {}
            rows = live.get("connections")
            truncated = live.get("connections_truncated", False)
            nodes.append({
                "sid": node["sid"], "name": node["name"], "at": node["at"], "truncated": truncated,
                "sources": _connection_source_rates(rows or [], truncated),
                "connections": sorted(rows, key=lambda r: (-r["created_at"], r["id"])) if rows is not None else None,
            })
        jobs = [_connection_job_view(sid, servers[sid], j)
                for sid in list(_CONNECTION_JOBS) if sid in servers
                for j in _connection_jobs(sid, now).values() if j["user"] == name]
        jobs.sort(key=lambda j: j["at"], reverse=True)
    active = [j for j in jobs if j["status"] in ("queued", "sent")]
    finished = [j for j in jobs if j["status"] not in ("queued", "sent")]
    return 200, {"nodes": nodes, "actions": active + finished[:16]}


def h_user_disconnect(ctx):
    name = ctx.match.group(1)
    sid, ident = ctx.body.get("sid"), ctx.body.get("connection")
    if not isinstance(sid, str) or not re.fullmatch(r"[0-9a-f]{8}", sid) \
            or not isinstance(ident, str) or not CONNECTION_ID.fullmatch(ident):
        raise ApiError("节点或连接 ID 非法")
    with PROC_LOCK:
        check_session(ctx.user, "admin")
        if name not in sbtool.load_users(BASE):
            raise ApiError("用户不存在", 404)
        srv = sbtool.load_servers(BASE).get(sid)
        if srv is None:
            raise ApiError("节点不存在", 404)
        if srv.get("agent_update_https") is not True:
            raise ApiError("断开连接需要 HTTPS Agent 上报的当前快照", 409)
        now, settings = time.time(), sbtool.get_settings(BASE)
        nodes = connected_nodes({sid: srv}, settings, now, only_user=name).get(name, [])
        live = _stored_live_row(sid, name, nodes[0]["at"]) if nodes else {}
        if not any(row["id"] == ident for row in live.get("connections", [])):
            raise ApiError("连接已结束、快照已过期或不属于该用户，请刷新后重试", 409)
        jobs = _connection_jobs(sid, now)
        for job in jobs.values():
            if job["user"] == name and job["connection"] == ident and job["status"] in ("queued", "sent"):
                return 202, _connection_job_view(sid, srv, job)
        if len(jobs) >= MAX_CONNECTION_JOBS:
            raise ApiError("此节点的断开请求过多，请稍候再试", 429)
        request = secrets.token_hex(16)
        job = {"request": request, "user": name, "connection": ident,
               "status": "queued", "at": now, "deadline": now + presence_ttl(settings)}
        _CONNECTION_JOBS.setdefault(sid, jobs)[request] = job
        return 202, _connection_job_view(sid, srv, job)


def _take_connection_actions(sid, srv, users, now):
    actions = []
    mode = srv["users_mode"]
    assigned = users.keys() if mode == "all" else (set(srv["users"]) & users.keys() if mode == "selected" else ())
    for job in _connection_jobs(sid, now).values():
        if job["status"] != "queued":
            continue
        if job["user"] not in assigned:
            job["status"] = "cancelled"
            continue
        job["status"] = "sent"
        job["deadline"] = max(job["deadline"], now + 20)  # 批量断开和独立回执需要执行时间
        actions.append({k: job[k] for k in ("request", "connection", "user")})
        if len(actions) == MAX_CLOSE_BATCH:
            break
    return actions


def access_log_cutoff(settings, now_ms):
    return now_ms - settings["access_log_retention_days"] * access_logs.DAY_MS


def h_user_access(ctx):
    name = ctx.match.group(1)
    user = sbtool.load_users(BASE).get(name)
    if user is None:
        raise ApiError("用户不存在", 404)
    view = ctx.body.get("view", "sites")
    node = ctx.body.get("node", "")
    site = ctx.body.get("site", "")
    page = ctx.body.get("page", 1)
    if view not in ("sites", "events") or type(page) is not int or not 1 <= page <= 10000:
        raise ApiError("日志视图或页码非法")
    if not isinstance(node, str) or (node and not re.fullmatch(r"[A-Za-z0-9_-]{1,64}", node)):
        raise ApiError("节点标识非法")
    if site != "":
        site = access_logs.site_name(site)
        if not site:
            raise ApiError("请输入域名或 IP，不包含协议、路径或端口")
    settings = sbtool.get_settings(BASE)
    cutoff = access_log_cutoff(settings, int(time.time() * 1000))
    try:
        rows, log_nodes, more = access_logs.query(BASE, access_logs.account_key(name, user),
                                                  cutoff, node, site, view, page)
    except (OSError, sqlite3.Error):
        raise ApiError("暂时无法读取访问日志", 503) from None
    servers = sbtool.load_servers(BASE)
    return 200, {"enabled": settings["access_log_enabled"], "retention_days": settings["access_log_retention_days"],
                 "nodes": [{"sid": sid, "name": servers.get(sid, {}).get("name", "已删除节点 · " + sid)}
                           for sid in log_nodes], "rows": rows, "has_more": more}


def h_users_add(ctx):
    b = ctx.body
    name = (b.get("name") or "").strip()
    if not name or not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", name):
        raise ApiError("用户名仅限字母/数字/_/-, 1-32 位")
    if name == sbtool.get_settings(BASE).get("admin_user", "admin"):
        raise ApiError("用户名与管理员冲突")
    try:
        traffic_limit = max(0, int(b.get("traffic_limit") or 0))
        expire_at = max(0, int(b.get("expire_at") or 0))
        reset_day = min(31, max(0, int(b.get("reset_day") or 0)))
    except (TypeError, ValueError):
        raise ApiError("流量限制/到期时间/重置日 必须是数字")
    pw = b.get("password") or sbtool.gen_password()
    with PROC_LOCK:
        users = sbtool.load_users(BASE)
        if name in users:
            raise ApiError("用户已存在")
        users[name] = {
            "password": checked_proxy_password(users, name, pw),
            "email": checked_user_email(users, name, b.get("email", "")),
            "enable": True,
            "token": sbtool.gen_token(),
            "panel_password_hash": sbtool.hash_password(b["panel_password"]) if b.get("panel_password") else "",
            "note": b.get("note") or "",
            "traffic_limit": traffic_limit,
            "expire_at": expire_at,
            "reset_day": reset_day,
            "created_at": int(time.time()),
            "access_log_id": secrets.token_hex(16),
            "access_log_created_ms": int(time.time() * 1000),
        }
        sbtool.save_users(BASE, users)
    return 200, {"ok": True, "password": pw}


def h_users_update(ctx):
    name = ctx.match.group(1)
    b = ctx.body
    with PROC_LOCK:
        return _users_update_locked(name, b)


def _users_update_locked(name, b):
    users = sbtool.load_users(BASE)
    if name not in users:
        raise ApiError("用户不存在", 404)
    u = users[name]
    if "email" in b:
        u["email"] = checked_user_email(users, name, b["email"])
    if "enable" in b:
        new_enable = bool(b["enable"])
        if new_enable != u.get("enable", True):
            u["sv"] = u.get("sv", 0) + 1  # 禁用/启用后旧会话失效
        u["enable"] = new_enable
    if b.get("password"):
        u["password"] = checked_proxy_password(users, name, b["password"])
    if "panel_password" in b:
        u["panel_password_hash"] = sbtool.hash_password(b["panel_password"]) if b["panel_password"] else ""
        u["sv"] = u.get("sv", 0) + 1  # 面板密码变更后旧会话失效
    if "note" in b:
        u["note"] = b["note"]
    try:
        if "traffic_limit" in b:
            u["traffic_limit"] = max(0, int(b["traffic_limit"] or 0))
        if "expire_at" in b:
            u["expire_at"] = max(0, int(b["expire_at"] or 0))
        if "reset_day" in b:
            rd = int(b["reset_day"] or 0)
            if not (0 <= rd <= 31):
                raise ApiError("每月重置日需在 0-31 (0=不重置)")
            u["reset_day"] = rd
        if "renew_days" in b:  # 一键续期: 从 max(现在, 当前到期) 顺延 N 天
            days = int(b["renew_days"] or 0)
            if days <= 0 or days > 3650:
                raise ApiError("续期天数非法")
            u["expire_at"] = int(max(time.time(), u.get("expire_at") or 0)) + days * 86400
    except (TypeError, ValueError):
        raise ApiError("流量限制/到期时间/重置日 必须是数字")
    if b.get("refresh_token"):
        u["token"] = sbtool.gen_token()
    sbtool.save_users(BASE, users)
    sbtool.sync_user_states(BASE, users_lock=PROC_LOCK)  # 立即重算超额/到期标志
    return 200, {"ok": True, "token": u["token"], "password": u["password"],
                 "expire_at": u.get("expire_at", 0), "traffic_limit": u.get("traffic_limit", 0)}


def h_users_servers(ctx):
    """从用户视角分配节点: body {servers: [sid...]} 为该用户可见的节点集合。
    节点分配为 all/selected/none 三态, 取消最后一个指定用户会进入 none, 不会误开放给全部。"""
    name = ctx.match.group(1)
    with PROC_LOCK:
        users = sbtool.load_users(BASE)
        if name not in users:
            raise ApiError("用户不存在", 404)
        want = set(str(x).strip() for x in (ctx.body.get("servers") or []) if str(x).strip())
        servers = sbtool.load_servers(BASE)
        unknown = want - set(servers)
        if unknown:
            raise ApiError("节点不存在: %s" % ", ".join(sorted(unknown)))
        allnames = set(users.keys())
        for sid, srv in servers.items():
            mode = srv.get("users_mode") or ("selected" if srv.get("users") else "all")
            cur = srv.get("users") or []
            has_user = mode == "all" or (mode == "selected" and name in cur)
            if sid in want and not has_user:
                srv["users"] = cur + [name] if mode == "selected" else [name]
                srv["users_mode"] = "selected"
            elif sid not in want and has_user:
                remaining = sorted(allnames - {name}) if mode == "all" else [u for u in cur if u != name]
                srv["users"] = remaining
                srv["users_mode"] = "selected" if remaining else "none"
            if has_user != (sid in want):
                clear_user_presence(sid, srv, name)
        sbtool.save_servers(BASE, servers)
    return 200, {"ok": True}


def h_users_reset_usage(ctx):
    """一键重置用户流量 (当前周期清零, 自动解除超额状态)"""
    name = ctx.match.group(1)
    with PROC_LOCK:
        users = sbtool.load_users(BASE)
        if name not in users:
            raise ApiError("用户不存在", 404)
        sbtool.reset_user_usage(BASE, name)
        sbtool.sync_user_states(BASE, users_lock=PROC_LOCK)
    return 200, {"ok": True}


def h_users_del(ctx):
    name = ctx.match.group(1)
    with PROC_LOCK:
        return _users_del_locked(name)


def _users_del_locked(name):
    users = sbtool.load_users(BASE)
    if name not in users:
        raise ApiError("用户不存在", 404)
    rc = sbtool.load_json_strict(sbtool.paths(BASE)["routes"], {"rules": [], "user_final": {}})
    refs = [i for i, r in enumerate(rc.get("rules", [])) if name in (r.get("users") or [])]
    if refs or name in rc.get("user_final", {}):
        raise ApiError("用户仍被分流规则/专属出口引用, 请先调整相关规则")
    del users[name]
    sbtool.save_users(BASE, users)
    # 从所有节点的指定分配中移除; 移除后为空必须变成 none, 不能回到 all
    servers = sbtool.load_servers(BASE)
    changed = False
    for sid, srv in servers.items():
        if name in srv.get("online_users", ()):
            changed = True
        clear_user_presence(sid, srv, name)
        if srv.get("users_mode") == "selected" and name in (srv.get("users") or []):
            remaining = [u for u in srv["users"] if u != name]
            srv["users"] = remaining
            if not remaining:
                srv["users_mode"] = "none"
            changed = True
    if changed:
        sbtool.save_servers(BASE, servers)
    return 200, {"ok": True}


# ---- routes

def routes_data():
    rc = sbtool.load_json_strict(sbtool.paths(BASE)["routes"],
                          {"rules": [], "final": None, "user_final": {}})
    rc.setdefault("rules", [])
    rc.setdefault("user_final", {})
    return rc


def h_routes_list(ctx):
    rc = routes_data()
    s = sbtool.get_settings(BASE)
    rc["effective_final"] = rc.get("final") or s.get("final", "direct")
    rc["rule_versions"] = [route_version(rule) for rule in rc["rules"]]
    rc["order_version"] = route_version(rc["rules"])
    custom = {sid for r in rc["rules"] for sid in r.get("_node_rank", {})}
    rc["node_orders"] = {sid: sbtool.node_rule_indices(rc["rules"], sid) for sid in custom}
    rc["rules"] = [{k: v for k, v in r.items() if k != "_node_rank"} for r in rc["rules"]]
    return 200, rc


def route_version(rule):
    encoded = json.dumps(rule, sort_keys=True, separators=(",", ":")).encode()
    return hashlib.sha256(encoded).hexdigest()


def route_strings(b, key):
    values = b.get(key, [])
    if not isinstance(values, list) or any(not isinstance(v, str) for v in values):
        raise ApiError("%s 必须为文本列表" % key)
    return [v.strip() for v in values if v.strip()]


def validate_route_rule(b):
    allowed = {"rule_set", "domain", "domain_suffix", "domain_keyword", "domain_regex", "ip_cidr",
               "port", "nodes", "users", "action", "outbound", "dns", "version"}
    if b.keys() - allowed:
        raise ApiError("未知分流字段: %s" % ", ".join(sorted(b.keys() - allowed)))
    entry = {}
    sets = route_strings(b, "rule_set")
    if sets:
        cat = sbtool.load_json_strict(sbtool.paths(BASE)["catalog"], {})
        missing = [t for t in sets if t not in cat]
        if missing:
            raise ApiError("规则集不存在: %s" % ", ".join(missing))
        entry["rule_set"] = sets
    for key in ("domain", "domain_suffix", "domain_keyword", "domain_regex", "ip_cidr"):
        vals = route_strings(b, key)
        if vals:
            entry[key] = vals
    ports = b.get("port", [])
    if not isinstance(ports, list):
        raise ApiError("端口必须为列表")
    if ports:
        parsed_ports = []
        for port in ports:
            if isinstance(port, str) and re.fullmatch(r"[0-9]{1,5}", port.strip()):
                port = int(port)
            if type(port) is not int or not 1 <= port <= 65535:
                raise ApiError("端口必须为 1–65535 的整数")
            parsed_ports.append(port)
        entry["port"] = parsed_ports
    users = route_strings(b, "users")
    if users:
        all_users = sbtool.load_users(BASE)
        unknown = [u for u in users if u not in all_users]
        if unknown:
            raise ApiError("用户不存在: %s" % ", ".join(unknown))
        entry["users"] = users
    nodes_scope = route_strings(b, "nodes")
    if nodes_scope:
        servers = sbtool.load_servers(BASE)
        unknown = [n for n in nodes_scope if n not in servers]
        if unknown:
            raise ApiError("节点不存在: %s" % ", ".join(unknown))
        entry["nodes"] = nodes_scope
    action = b.get("action", "route")
    if action not in ("route", "reject"):
        raise ApiError("分流动作非法")
    entry["action"] = action
    if action == "route":
        outbound = b.get("outbound", "")
        if not isinstance(outbound, str):
            raise ApiError("出站必须为文本")
        outbound = outbound.strip()
        nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
        if outbound != "direct" and outbound not in nodes:
            raise ApiError("出站不存在: %s" % outbound)
        entry["outbound"] = outbound
    dns = b.get("dns")
    if dns in ("remote", "remote-us"):
        entry["dns"] = dns
    elif dns not in ("", None):
        raise ApiError("DNS 出站非法")
    return entry


def h_routes_add(ctx):
    with PROC_LOCK:
        rc = routes_data()
        rc["rules"].append(validate_route_rule(ctx.body))
        sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
    return 200, {"ok": True, "index": len(rc["rules"]) - 1}


def h_routes_update(ctx):
    idx = int(ctx.match.group(1))
    with PROC_LOCK:
        rc = routes_data()
        rules = rc["rules"]
        if not (0 <= idx < len(rules)):
            raise ApiError("规则不存在，请刷新列表", 404)
        # 面板提交打开编辑器时的版本，避免列表移动或其他操作后覆盖错误的规则。
        if "version" in ctx.body and ctx.body["version"] != route_version(rules[idx]):
            raise ApiError("规则已被修改或移动，请重新打开编辑", 409)
        updated = validate_route_rule(ctx.body)
        ranks = {sid: rank for sid, rank in rules[idx].get("_node_rank", {}).items()
                 if not updated.get("nodes") or sid in updated["nodes"]}
        if ranks:
            updated["_node_rank"] = ranks
        rules[idx] = updated
        sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
    return 200, {"ok": True, "index": idx}


def h_routes_del(ctx):
    idx = int(ctx.match.group(1))
    with PROC_LOCK:
        rc = routes_data()
        if not (0 <= idx < len(rc["rules"])):
            raise ApiError("序号越界", 404)
        if "version" in ctx.body and ctx.body["version"] != route_version(rc["rules"][idx]):
            raise ApiError("规则已变更，请刷新列表", 409)
        del rc["rules"][idx]
        sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
    return 200, {"ok": True}


def h_routes_move(ctx):
    b = ctx.body
    with PROC_LOCK:
        rc = routes_data()
        rules = rc["rules"]
        if "order_version" in b and b["order_version"] != route_version(rules):
            raise ApiError("规则顺序已变更，请刷新后重试", 409)
        sid = b.get("node", "")
        if not isinstance(sid, str) or (sid and sid not in sbtool.load_servers(BASE)):
            raise ApiError("节点不存在", 404)
        indices = sbtool.node_rule_indices(rules, sid) if sid else list(range(len(rules)))
        if sid and b.get("reset") is True:
            for rule in rules:
                ranks = rule.get("_node_rank", {})
                ranks.pop(sid, None)
                if not ranks:
                    rule.pop("_node_rank", None)
        else:
            idx, d = b.get("index"), b.get("dir")
            if type(idx) is not int or idx not in indices or type(d) is not int or d not in (-1, 1):
                raise ApiError("无法移动")
            i = indices.index(idx)
            j = i + d
            if not 0 <= j < len(indices):
                raise ApiError("已到列表边界")
            if sid:
                indices[i], indices[j] = indices[j], indices[i]
                for rank, index in enumerate(indices):
                    rules[index].setdefault("_node_rank", {})[sid] = rank
            else:
                rules[i], rules[j] = rules[j], rules[i]
        sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
    return 200, {"ok": True}


def h_routes_final(ctx):
    b = ctx.body
    outbound = (b.get("outbound") or "").strip()
    user = (b.get("user") or "").strip()
    nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
    if outbound not in ("direct", "reject") and outbound not in nodes:
        raise ApiError("出站不存在: %s" % outbound)
    if user:
        all_users = sbtool.load_users(BASE)
        if user not in all_users:
            raise ApiError("用户不存在: %s" % user)
    with PROC_LOCK:
        rc = routes_data()
        if user:
            rc["user_final"][user] = outbound
        else:
            rc["final"] = outbound
        sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
    return 200, {"ok": True}


def h_routes_final_del(ctx):
    user = (ctx.body.get("user") or "").strip()
    with PROC_LOCK:
        rc = routes_data()
        if user:
            rc.get("user_final", {}).pop(user, None)
        else:
            rc["final"] = None
        sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
    return 200, {"ok": True}


# ---- rulesets

def h_rulesets(ctx):
    q = (ctx.query.get("q") or "").lower()
    source = ctx.query.get("source") or ""
    cat = sbtool.load_json_strict(sbtool.paths(BASE)["catalog"], {})
    idx = sbtool.load_json_strict(os.path.join(BASE, "ruleset_index.json"), {})
    # 合并: 已下载 (catalog) + 上游清单 (index, 含未下载), 标记 downloaded
    merged = {}
    for tag, ent in cat.items():
        merged[tag] = {"source": ent["source"], "url": ent["url"],
                       "path": os.path.join(BASE, ent["file"]), "downloaded": True}
    for tag, ent in idx.items():
        if tag not in merged:
            merged[tag] = {"source": ent["source"], "url": ent["url"],
                           "path": "", "downloaded": False}
    kws = [k for k in q.split() if k]
    out = []
    for tag in sorted(merged):
        ent = merged[tag]
        if source and ent["source"] != source:
            continue
        tl = tag.lower()
        if kws and not all(k in tl for k in kws):
            continue
        out.append({"tag": tag, "source": ent["source"], "url": ent["url"],
                    "path": ent["path"], "downloaded": ent["downloaded"]})
        if len(out) >= 200:
            break
    return 200, {"total": len(merged), "results": out, "indexed": bool(idx)}


def h_ruleset_index(ctx):
    """手动构建/刷新上游规则集清单 (网络枚举 GitHub); 网络 I/O 不持全局锁"""
    with RULESET_IO_LOCK:
        idx = call_sbtool(sbtool.build_ruleset_index, BASE, "", True)
    if not idx:
        raise ApiError("清单刷新失败: 所有来源均不可达, 已保留旧清单", 502)
    return 200, {"ok": True, "total": len(idx)}


def h_rulesets_download(ctx):
    tags = [str(t).strip() for t in (ctx.body.get("tags") or []) if str(t).strip()]
    if not tags:
        raise ApiError("需要 tags")
    if len(tags) > 100:
        raise ApiError("单次最多下载 100 个规则集")
    with RULESET_IO_LOCK:
        ok, fail = call_sbtool(sbtool.download_rulesets, BASE, tags)
    return 200, {"ok": ok, "fail": fail}


def h_ruleset_sources(ctx):
    return 200, [{"key": k, "desc": v["desc"], "optional": bool(v.get("optional"))}
                 for k, v in sbtool.SOURCES.items()]


# ---- settings

SETTINGS_EDITABLE = ("final", "host", "sni",
                     "private_action", "auto_detect_interface", "log_level",
                     "panel_listen", "panel_port",
                     "sub_host", "sub_port", "sub_path", "sub_user_agents",
                     "node_padding_scheme", "node_tcp_keep_alive",
                     "node_tcp_keep_alive_interval", "node_heartbeat_interval",
                     "access_log_enabled", "access_log_retention_days",
                     "cf_api_token", "cf_account_id", "cf_zone_id")


def validate_sub_user_agents(value):
    if not isinstance(value, list) or len(value) > 32:
        raise ApiError("订阅 User-Agent 需为列表，最多 32 条")
    out = []
    for item in value:
        if not isinstance(item, str) or not re.fullmatch(r"[ -~]{1,160}", item):
            raise ApiError("每条订阅 User-Agent 需为 1–160 个可打印 ASCII 字符")
        rule = item.strip()
        if not rule or rule == "*" or "*" in rule[:-1]:
            raise ApiError("订阅 User-Agent 仅支持精确匹配或末尾 * 前缀匹配，不能单独使用 *")
        out.append(rule)
    return out


def sub_ua_allowed(headers, allowlist):
    if not allowlist:
        return True
    values = headers.get_all("User-Agent", [])
    if len(values) != 1 or not re.fullmatch(r"[ -~]{1,1024}", values[0]):
        return False
    ua = values[0].strip().lower()
    return bool(ua) and any(
        ua.startswith(rule[:-1].lower()) if rule.endswith("*") else ua == rule.lower()
        for rule in allowlist
    )


def h_settings_get(ctx):
    s = sbtool.get_settings(BASE)
    out = {k: s.get(k) for k in SETTINGS_EDITABLE if k != "cf_api_token"}  # token 只写不回显
    out["cf_token_set"] = bool(s.get("cf_api_token"))
    out["admin_user"] = s.get("admin_user", "admin")
    out["default_node_padding_scheme"] = sbtool.PADDING_SCHEME
    return 200, out


def h_settings_put(ctx):
    b = ctx.body
    with PROC_LOCK:  # load-modify-save 需串行化, 防并发 PUT 丢更新 (含 cf_api_token)
        raw = sbtool.load_json_strict(sbtool.paths(BASE)["settings"], {})
        old_cf_token = raw.get("cf_api_token") or ""
        old_cf_account = raw.get("cf_account_id") or ""
        was_logging = raw.get("access_log_enabled") is True
        for k in SETTINGS_EDITABLE:
            if k in b:
                v = b[k]
                if k == "panel_port":
                    v = int(v)
                    if not (1 <= v <= 65535):
                        raise ApiError("端口非法")
                if k == "sub_port":
                    v = int(v or 0)
                    if not (0 <= v <= 65535):
                        raise ApiError("订阅端口非法")
                if k == "auto_detect_interface":
                    v = bool(v)
                if k == "private_action" and v not in ("reject", "direct", "off"):
                    raise ApiError("private_action 非法")
                if k == "final":
                    nodes = sbtool.load_json_strict(sbtool.paths(BASE)["nodes"], {})
                    if v not in ("direct", "reject") and v not in nodes:
                        raise ApiError("默认出站不存在: %s" % v)
                if k == "sni" and v and not re.fullmatch(r"[A-Za-z0-9.\-]{1,128}", str(v)):
                    raise ApiError("SNI 仅限字母/数字/./-")
                if k == "sub_path":
                    v = str(v).strip().strip("/")
                    if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", v):
                        raise ApiError("订阅路径仅限字母/数字/_/-, 1-32 位")
                    if v == "api" or v == "agent":
                        raise ApiError("订阅路径不能是 api/agent")
                if k == "sub_host":
                    v = str(v).strip().rstrip("/")
                    if v and not split_host_port(v)[0]:
                        raise ApiError("订阅地址仅限 域名/IP[:端口]")
                if k == "host" and v and (not isinstance(v, str) or not split_host_port(v)[0]):
                    raise ApiError("主机地址仅限 域名/IP[:端口]")
                if k == "sub_user_agents":
                    v = validate_sub_user_agents(v)
                if k == "node_padding_scheme":
                    try:
                        v = sbtool.validate_padding_scheme(v)
                    except ValueError as e:
                        raise ApiError(str(e)) from e
                if k in ("node_tcp_keep_alive", "node_tcp_keep_alive_interval"):
                    if type(v) is not int or not 0 <= v <= 3600:
                        raise ApiError("TCP 保活时间必须为 0–3600 秒的整数")
                if k == "node_heartbeat_interval":
                    if type(v) is not int or not 5 <= v <= 60:
                        raise ApiError("Agent 心跳间隔必须为 5–60 秒的整数")
                if k == "access_log_enabled" and type(v) is not bool:
                    raise ApiError("访问日志开关需为布尔值")
                if k == "access_log_retention_days" and (type(v) is not int or not 1 <= v <= 90):
                    raise ApiError("日志保留天数必须为 1–90 的整数")
                if k == "cf_api_token":
                    v = str(v).strip()
                    if v and not re.fullmatch(r"[A-Za-z0-9_\-]{20,128}", v):
                        raise ApiError("Cloudflare API Token 格式非法")
                if k == "cf_account_id":
                    v = str(v).strip().lower()
                    if v and not re.fullmatch(r"[0-9a-f]{32}", v):
                        raise ApiError("Cloudflare Account ID 应为 32 位十六进制")
                if k == "cf_zone_id":
                    v = str(v).strip().lower()
                    if v and not re.fullmatch(r"[0-9a-f]{32}", v):
                        raise ApiError("Cloudflare Zone ID 应为 32 位十六进制")
                raw[k] = v
        if raw.get("access_log_enabled") is True and (not was_logging or not raw.get("access_log_since")):
            raw["access_log_since"] = max(int(time.time() * 1000), (raw.get("access_log_since") or 0) + 1)
        if (raw.get("cf_api_token") or "") != old_cf_token \
                or (raw.get("cf_account_id") or "") != old_cf_account:
            sbtool._CF_ZONE_CACHE.clear()  # 换账号后 zone 归属可能完全不同
        sbtool.save_json(sbtool.paths(BASE)["settings"], raw)
    return 200, {"ok": True}


def load_sub_templates():
    return sbtool.load_json_strict(os.path.join(BASE, "sub_templates.json"), {})


def h_sub_template_get(ctx):
    kind = ctx.match.group(1)
    saved = load_sub_templates().get(kind)
    default = subscription_templates.DEFAULTS[kind]
    return 200, {"template": saved if saved is not None else default,
                 "default": default, "custom": saved is not None}


def h_sub_template_put(ctx):
    kind = ctx.match.group(1)
    if "template" not in ctx.body:
        raise ApiError("缺少 template")
    template = ctx.body["template"]
    if template is not None:
        try:
            subscription_templates.validate(kind, template)
        except ValueError as e:
            raise ApiError(str(e)) from e
    with PROC_LOCK:
        saved = load_sub_templates()
        if template is None:
            saved.pop(kind, None)
        else:
            saved[kind] = template
        sbtool.save_json(os.path.join(BASE, "sub_templates.json"), saved)
    return h_sub_template_get(ctx)


def h_settings_cf_test(ctx):
    """校验 Cloudflare Token: 优先测用户刚输入的, 否则测已保存的; 返回可见 zone 数"""
    saved = sbtool.get_settings(BASE)
    token = str(ctx.body.get("token") or "").strip()
    if not token:
        token = saved.get("cf_api_token") or ""
    if not token:
        raise ApiError("未配置 Cloudflare API Token")
    account_id = str(ctx.body.get("account_id") or saved.get("cf_account_id") or "").strip().lower()
    if account_id and not re.fullmatch(r"[0-9a-f]{32}", account_id):
        raise ApiError("Cloudflare Account ID 应为 32 位十六进制")
    ok, err, zones = sbtool.cf_verify_token(token, account_id)
    if not ok:
        return 200, {"ok": False, "error": err}
    return 200, {"ok": True, "zones": zones}


def telegram_view(cfg):
    out = {key: cfg[key] for key in ("enabled", "alerts_enabled", "admin_id", "chat_id", "timezone", "send_time",
                                    "user_rank_limit", "node_rank_limit")}
    out["max_rank_limit"] = telegram_reports.MAX_RANK_LIMIT
    out["bot_token_set"] = bool(cfg["bot_token"])
    try:
        out["last_attempt"] = telegram_reports.read_state(BASE) or None
    except RuntimeError:
        out["status_unavailable"] = True
    try:
        out["last_alert_attempt"] = telegram_node_alerts.last_attempt(BASE)
    except RuntimeError:
        out["alert_status_unavailable"] = True
    return out


def h_telegram_get(ctx):
    return 200, telegram_view(telegram_reports.config(sbtool.get_settings(BASE)))


def h_telegram_put(ctx):
    with PROC_LOCK:
        check_session(ctx.user, "admin")
        path = sbtool.paths(BASE)["settings"]
        raw = sbtool.load_json_strict(path, {})
        try:
            cfg = telegram_reports.updated_config(telegram_reports.config(raw), ctx.body)
        except ValueError as e:
            raise ApiError(str(e)) from None
        raw["telegram_report"] = cfg
        sbtool.save_json(path, raw)
    return 200, telegram_view(cfg)


def h_telegram_test(ctx):
    try:
        return 200, telegram_reports.send_test(telegram_reports.config(sbtool.get_settings(BASE)), ctx.body)
    except ValueError as e:
        raise ApiError(str(e)) from None
    except telegram_reports.DeliveryError as e:
        return 200, e.view()  # 保留业务诊断；反代可能会把 HTTP 502 替换为自己的错误页


def h_telegram_pair(ctx):
    action = telegram_setup.check if "ticket" in ctx.body else telegram_setup.issue
    try:
        return 200, action(get_secret(), telegram_reports.config(sbtool.get_settings(BASE)), ctx.body)
    except ValueError as e:
        raise ApiError(str(e)) from None
    except telegram_reports.DeliveryError as e:
        return 200, e.view()


def h_settings_admin(ctx):
    b = ctx.body
    with PROC_LOCK:
        check_session(ctx.user, "admin")
        path = sbtool.paths(BASE)["settings"]
        raw = sbtool.load_json_strict(path, {})
        if not sbtool.verify_password(b.get("old_password") or "", raw.get("admin_pass_hash", "")):
            raise ApiError("原密码错误", 403)
        new_name = (b.get("new_username") or "").strip() or raw.get("admin_user", "admin")
        if not re.fullmatch(r"[A-Za-z0-9_\-]{1,32}", new_name):
            raise ApiError("用户名仅限字母/数字/_/-, 1-32 位")
        if b.get("new_password"):
            if not isinstance(b["new_password"], str) or len(b["new_password"]) < 6:
                raise ApiError("新密码至少 6 位")
            raw["admin_pass_hash"] = sbtool.hash_password(b["new_password"])
        raw["admin_user"] = new_name
        sbtool.save_json(path, raw)
        token = make_token("admin", new_name, admin_ver(raw))
    return 200, {"ok": True, "token": token, "name": new_name}


# ---- servers (远端服务器节点, 配置下发)

def _validate_server_payload(b, partial=False):
    out = {}
    if "agent_auto_update" in b:
        if not isinstance(b["agent_auto_update"], bool):
            raise ApiError("Agent 自动更新必须是布尔值")
        out["agent_auto_update"] = b["agent_auto_update"]
    if "traffic_multiplier" in b or not partial:
        try:
            out["traffic_multiplier_pct"] = sbtool.multiplier_percent(b.get("traffic_multiplier", 1))
        except ValueError as e:
            raise ApiError(str(e))
    if "name" in b or not partial:
        name = (b.get("name") or "").strip()
        if not name or len(name) > 32:
            raise ApiError("节点名必填且不超过 32 字符")
        out["name"] = name
    if "port" in b or not partial:
        try:
            port = int(b.get("port") or 0)
        except (TypeError, ValueError):
            raise ApiError("端口非法")
        if not (1 <= port <= 65535):
            raise ApiError("端口非法")
        out["port"] = port
    if "sni" in b or "address" in b:
        raise ApiError("SNI 与订阅地址已改为自动生成: acme 用域名, 自签用全局设置, 地址取节点上报 IP")
    if "domain" in b:
        domain = (b.get("domain") or "").strip().lower()[:253]
        if domain and not re.fullmatch(r"[a-z0-9]([a-z0-9\-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]*[a-z0-9])?)+", domain):
            raise ApiError("域名格式非法")
        out["domain"] = domain
    if "self_cert_domain" in b:
        domain = (b.get("self_cert_domain") or "").strip().lower().rstrip(".")
        if domain and (len(domain) > 253 or not re.fullmatch(
                r"[a-z0-9]([a-z0-9\-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]*[a-z0-9])?)+", domain)):
            raise ApiError("自签目标域名格式非法")
        out["self_cert_domain"] = domain
    if "domain6" in b:
        domain6 = (b.get("domain6") or "").strip().lower()[:253]
        if domain6 and not re.fullmatch(r"[a-z0-9]([a-z0-9\-]*[a-z0-9])?(\.[a-z0-9]([a-z0-9\-]*[a-z0-9])?)+", domain6):
            raise ApiError("IPv6 域名格式非法")
        out["domain6"] = domain6
    if "ip_mode" in b or not partial:
        ip_mode = str(b.get("ip_mode") or "dual")
        if ip_mode not in ("dual", "ipv4", "ipv6"):
            raise ApiError("网络模式非法: dual/ipv4/ipv6")
        out["ip_mode"] = ip_mode
    if "cert_mode" in b or not partial:
        cm = (b.get("cert_mode") or "").strip()
        if not cm and not partial:
            cm = "acme" if b.get("domain") else ""
        if cm not in ("acme", "selfip", "unsafe"):
            raise ApiError("证书模式必填: acme(域名自动证书) / selfip(IP自签) / unsafe(自签不安全)")
        if cm == "unsafe" and not b.get("unsafe_ok"):
            raise ApiError("unsafe 模式需要显式确认(unsafe_ok): 明文特征明显, 不建议生产使用")
        out["cert_mode"] = cm
    if "acme_email" in b:
        email = (b.get("acme_email") or "").strip()[:128]
        if email and not re.fullmatch(r"[^@\s]+@[^@\s]+", email):
            raise ApiError("邮箱格式非法")
        out["acme_email"] = email
    if "users_mode" in b:
        mode = str(b.get("users_mode") or "")
        if mode not in ("all", "selected", "none"):
            raise ApiError("用户分配模式非法: 仅支持 all/selected/none")
        out["users_mode"] = mode
    if "users" in b:
        ul = [str(u).strip() for u in (b.get("users") or []) if str(u).strip()]
        all_users = sbtool.load_users(BASE)
        unknown = [u for u in ul if u not in all_users]
        if unknown:
            raise ApiError("用户不存在: %s" % ", ".join(unknown))
        out["users"] = ul
        if "users_mode" not in b:
            # 兼容旧前端: 空列表仍表示全部; 无用户必须显式 users_mode=none
            out["users_mode"] = "selected" if ul else "all"
    if "note" in b:
        out["note"] = (b.get("note") or "")[:200]
    if "enabled" in b:
        out["enabled"] = bool(b["enabled"])
    if "dns_managed" in b:
        out["dns_managed"] = bool(b["dns_managed"])
    return out


def _apply_domain_plan(fields):
    """域名推导: 双栈节点只输入一个绑定域名, IPv6 域名留空时自动派生首段 -v6
    (hk.example.com → hk-v6.example.com); v4/v6 永远使用不同域名"""
    if (fields.get("ip_mode") or "dual") == "dual" \
            and fields.get("domain") and not fields.get("domain6"):
        fields["domain6"] = sbtool.derive_v6_domain(fields["domain"])


def _check_domain_unique(servers, sid, fields):
    """acme 节点的域名不可与其他 acme 节点重复 (否则 HTTP-01 验证与 DNS 管理互相打架)"""
    if fields.get("cert_mode") != "acme":
        return
    want = {d for d in (fields.get("domain"), fields.get("domain6")) if d}
    if not want:
        return
    for osid, o in servers.items():
        if osid == sid or o.get("cert_mode") != "acme":
            continue
        clash = want & {o.get("domain") or "", o.get("domain6") or ""}
        if clash:
            raise ApiError("域名 %s 已被节点 %s 使用" % (sorted(clash)[0], o.get("name", osid)))


def _validate_server_domain_plan(fields):
    """域名/网络模式组合校验: IPv4 与 IPv6 使用不同域名, A/AAAA 状态由节点上报后动态判定"""
    mode = fields.get("ip_mode") or "dual"
    domain = fields.get("domain") or ""
    domain6 = fields.get("domain6") or ""
    if domain and domain6 and domain == domain6:
        raise ApiError("IPv4 与 IPv6 域名不能相同")
    if mode == "ipv4" and domain6:
        raise ApiError("仅 IPv4 模式不能配置 IPv6 域名")
    if mode == "ipv6" and domain:
        raise ApiError("仅 IPv6 模式不能配置 IPv4 域名")
    if fields.get("cert_mode") == "acme":
        if mode != "ipv6" and not domain:
            raise ApiError("acme 模式需要配置 IPv4 域名")
        if mode == "ipv6" and not domain6:
            raise ApiError("纯 IPv6 节点需要配置 IPv6 域名")
    if fields.get("dns_managed") and fields.get("cert_mode") != "acme":
        raise ApiError("Cloudflare DNS 自动管理仅适用于域名证书 (acme) 模式")
    if fields.get("cert_mode") != "selfip":
        for key in ("self_cert_domain", "self_cert_status", "self_cert_error", "self_cert_dns",
                    "self_cert_fetched_serial", "self_cert_fetched_sans", "self_cert_pin", "self_cert_at"):
            fields.pop(key, None)


def h_servers_list(ctx):
    servers = sbtool.load_servers(BASE)
    traffic = sbtool.load_traffic(BASE)
    return 200, [server_view(sid, srv, traffic) for sid, srv in servers.items()]


def h_servers_add(ctx):
    fields = _validate_server_payload(ctx.body)
    _apply_domain_plan(fields)
    _validate_server_domain_plan(fields)
    with PROC_LOCK:
        servers = sbtool.load_servers(BASE)
        _check_domain_unique(servers, "", fields)
        sid = secrets.token_hex(4)
        while sid in servers:  # 防 sid 碰撞
            sid = secrets.token_hex(4)
        token = sbtool.gen_server_token()  # 一次性安装令牌 (激活时烧毁, 永久令牌届时生成)
        srv = {"install_hash": sbtool.hash_server_token(token),
               "created_at": int(time.time()), "enabled": True,
               "users": [], "users_mode": "all"}
        srv.update(fields)
        servers[sid] = srv
        sbtool.save_servers(BASE, servers)
    if fields.get("dns_managed"):
        maybe_dns_sync(sid, reason="manual")  # 尚无上报 IP → 先落 pending 状态
    return 200, {"sid": sid, "token": token,
                 "install_command": install_command(sid, token, request_host_port(ctx.headers),
                                                  "https" if ctx.headers.get("X-Forwarded-Proto") == "https" else "http")}


def h_servers_update(ctx):
    sid = ctx.match.group(1)
    fields = _validate_server_payload(ctx.body, partial=True)
    with PROC_LOCK:
        servers = sbtool.load_servers(BASE)
        if sid not in servers:
            raise ApiError("节点不存在", 404)
        old_srv = dict(servers[sid])
        merged = dict(servers[sid])
        merged.update(fields)
        cert_changed = "cert_mode" in fields or "self_cert_domain" in fields
        if merged.get("cert_mode") == "selfip" and not merged.get("self_cert_domain") \
                and ("self_cert_domain" in fields or old_srv.get("cert_mode") != "selfip"):
            raise ApiError("自签证书需要填写目标域名")
        if cert_changed and merged.get("cert_mode") == "selfip" and (
                old_srv.get("cert_mode") != "selfip" or old_srv.get("self_cert_domain") != merged.get("self_cert_domain")):
            merged.update(self_cert_status="pending", self_cert_error="", self_cert_dns=[], self_cert_pin="", self_cert_at=0,
                          self_cert_fetched_serial="", self_cert_fetched_sans=[])
        _apply_domain_plan(merged)  # domain6 显式清空 = 跟随 domain 重新派生
        _validate_server_domain_plan(merged)
        _check_domain_unique(servers, sid, merged)
        dns_keys = ("domain", "domain6", "ip_mode", "dns_managed", "cert_mode")
        dns_changed = any(servers[sid].get(k) != merged.get(k) for k in dns_keys)
        # 注意不能清空 dns_sync: off 族残留记录的清道夫需要其中的旧 name/ip
        servers[sid].update(merged)
        if not merged.get("enabled", True) or any(old_srv.get(k) != merged.get(k) for k in ("users_mode", "users")):
            clear_user_presence(sid, servers[sid])
        sbtool.save_servers(BASE, servers)
        if not merged.get("enabled", True):
            with _RATES_LOCK:
                _RATES["servers"].pop(sid, None)
    if dns_changed:
        # 清理旧方案里已不在新方案的域名记录 (改名/切模式后旧记录不悬垂)
        new_names = {(f, n) for f, n, _ in sbtool.node_dns_plan(merged)}
        stale = []
        for family, name, rtype in sbtool.node_dns_plan(old_srv):
            if (family, name) not in new_names:
                ip = old_srv.get("reported_ipv4" if family == "ipv4" else "reported_ipv6") or ""
                if ip:
                    stale.append((family, name, rtype, ip))
        if stale:
            threading.Thread(target=_dns_purge_bg, args=(stale,), daemon=True).start()
        if merged.get("dns_managed"):
            maybe_dns_sync(sid, reason="manual")
    return 200, {"ok": True}


def _dns_purge_bg(stale):
    """后台删除过期 DNS 记录 [(family, name, rtype, ip)]; 仅删指向已知旧 IP 的记录"""
    s = sbtool.get_settings(BASE)
    token = s.get("cf_api_token") or ""
    if not token:
        return
    zone_id = s.get("cf_zone_id") or ""
    for _family, name, rtype, ip in stale:
        try:
            zid = sbtool.cf_find_zone(token, name, zone_id)
            sbtool.cf_purge_record(token, zid, name, rtype, ip)
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()


def _dns_cleanup_bg(srv, sid):
    """节点删除后清理其 Cloudflare 记录 (仅删指向该节点上报 IP 的本族记录)。
    先等该节点进行中的同步线程结束, 防 cleanup 与 ensure 竞态产生孤儿记录"""
    deadline = time.time() + 60
    while time.time() < deadline:
        with _DNS_SYNCING_LOCK:
            busy = sid in _DNS_SYNCING
        if not busy:
            break
        time.sleep(0.5)
    s = sbtool.get_settings(BASE)
    token = s.get("cf_api_token") or ""
    if not token:
        return
    zone_id = s.get("cf_zone_id") or ""
    for family, name, rtype in sbtool.node_dns_plan(srv):
        ip = srv.get("reported_ipv4" if family == "ipv4" else "reported_ipv6") or ""
        if not ip:
            continue
        try:
            zid = sbtool.cf_find_zone(token, name, zone_id)
            sbtool.cf_purge_record(token, zid, name, rtype, ip)
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()


def h_servers_del(ctx):
    sid = ctx.match.group(1)
    with PROC_LOCK:
        servers = sbtool.load_servers(BASE)
        if sid not in servers:
            raise ApiError("节点不存在", 404)
        srv = dict(servers[sid])
        clear_user_presence(sid, servers[sid])
        del servers[sid]
        sbtool.save_servers(BASE, servers)
        # 清理分流规则中对该节点的引用
        rc = routes_data()
        changed = False
        for r in list(rc["rules"]):
            if sid in r.get("_node_rank", {}):
                del r["_node_rank"][sid]
                changed = True
            if r.get("nodes") and sid in r["nodes"]:
                r["nodes"] = [n for n in r["nodes"] if n != sid]
                if not r["nodes"]:
                    rc["rules"].remove(r)  # 不能把已删除节点的专属规则扩大成全局规则
                changed = True
        if changed:
            sbtool.save_json(sbtool.paths(BASE)["routes"], rc)
        with _RATES_LOCK:
            _RATES["servers"].pop(sid, None)
    if srv.get("dns_managed"):
        threading.Thread(target=_dns_cleanup_bg, args=(srv, sid), daemon=True).start()
    return 200, {"ok": True}


def h_servers_token(ctx):
    """重新生成部署命令: 新一次性安装令牌, 旧安装令牌与旧节点令牌立即失效"""
    sid = ctx.match.group(1)
    token = sbtool.gen_server_token()
    with PROC_LOCK:
        servers = sbtool.load_servers(BASE)
        if sid not in servers:
            raise ApiError("节点不存在", 404)
        servers[sid]["install_hash"] = sbtool.hash_server_token(token)
        servers[sid].pop("token_hash", None)  # 旧节点令牌立即失效, 重装激活时轮换新令牌
        clear_user_presence(sid, servers[sid])
        sbtool.save_servers(BASE, servers)
        with _RATES_LOCK:
            _RATES["servers"].pop(sid, None)
    return 200, {"ok": True, "token": token,
                 "install_command": install_command(sid, token, request_host_port(ctx.headers),
                                                  "https" if ctx.headers.get("X-Forwarded-Proto") == "https" else "http")}


def h_servers_config(ctx):
    """预览下发给节点的完整配置 (管理员调试)"""
    sid = ctx.match.group(1)
    servers = sbtool.load_servers(BASE)
    if sid not in servers:
        raise ApiError("节点不存在", 404)
    return 200, call_sbtool(sbtool.server_bundle, BASE, sid)


def h_traffic(ctx):
    t = sbtool.load_traffic(BASE)
    t.pop("telegram_daily", None)  # 日报汇总只供中控内部使用
    t["rates"] = current_rates()
    return 200, t


def h_traffic_rates(ctx):
    return 200, current_rates(include_history=True)


def h_traffic_reset(ctx):
    if ctx.body.get("confirm") != "RESET_ALL_TRAFFIC":
        raise ApiError("需确认清零全部流量统计")
    with PROC_LOCK:
        check_session(ctx.user, "admin")
        try:
            result = sbtool.reset_all_traffic(BASE)
        except OSError:
            raise ApiError("无法备份或重建流量账本，未完成清零", 500) from None
        with _RATES_LOCK:
            _RATES["servers"].clear()
            _RATES.pop("history", None)
        for _, rows in _LIVE_USERS.values():
            for row in rows.values():
                row.pop("rate", None)  # 清零流量不清除仍存在的连接
                for connection in row.get("connections", []):
                    connection["rate"] = None
        _BUNDLE_CACHE.clear()
        _KEY_CACHE.update(at=0, key=None)
    return 200, {"ok": True, **result}


# ------------------------------------------------------------------ Cloudflare DNS 同步调度

_DNS_SYNCING = set()           # 正在同步的 sid (防并发重入)
_DNS_SYNCING_LOCK = threading.Lock()


def maybe_dns_sync(sid, reason="auto"):
    """需要同步时启动后台线程执行 Cloudflare DNS 同步; 绝不阻塞调用方 (如节点心跳)。
    reason=manual 时强制同步 (跳过 ok/fail 节流)"""
    srv = sbtool.load_servers(BASE).get(sid)
    if not srv or not sbtool.dns_sync_needed(srv, force=(reason == "manual")):
        return False
    with _DNS_SYNCING_LOCK:
        if sid in _DNS_SYNCING:
            return False
        _DNS_SYNCING.add(sid)

    def _run():
        try:
            sbtool.sync_node_dns(BASE, sid, reason=reason, lock=PROC_LOCK)
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
        finally:
            with _DNS_SYNCING_LOCK:
                _DNS_SYNCING.discard(sid)

    threading.Thread(target=_run, daemon=True).start()
    return True


def h_servers_dns_sync(ctx):
    """手动强制同步节点 DNS 记录 (异步执行, 前端稍后刷新看状态)"""
    sid = ctx.match.group(1)
    srv = sbtool.load_servers(BASE).get(sid)
    if not srv:
        raise ApiError("节点不存在", 404)
    if not srv.get("dns_managed") or srv.get("cert_mode") != "acme":
        raise ApiError("该节点未启用 Cloudflare DNS 管理 (仅 acme 域名证书节点可用)")
    if not sbtool.get_settings(BASE).get("cf_api_token"):
        raise ApiError("未配置 Cloudflare API Token, 请先在设置页配置")
    maybe_dns_sync(sid, reason="manual")
    return 200, {"ok": True}


# ------------------------------------------------------------------ 实时带宽速率

_RATES_LOCK = threading.Lock()
_RATES = {"servers": {}}
MIN_RATE_INTERVAL = 2.0  # 连续重试/重启前快照不重复制造速率尖峰
RATE_STALE_SECONDS = 90  # 心跳可配置到 60 秒
RATE_HISTORY_SECONDS = 60


def _fresh_rate(r, now):
    return r.get("measured") and 0 <= now - r["at"] <= RATE_STALE_SECONDS


def _rate_total(fresh):
    return {"rate_up": round(sum(r["rate_up"] for r in fresh), 1),
            "rate_down": round(sum(r["rate_down"] for r in fresh), 1),
            "sampled_at": int(max((r["at"] for r in fresh), default=0) * 1000)}


def note_report_rates(sid, clean):
    """每次节点上报时按增量/间隔计算即时速率 (B/s)"""
    up = sum(p[0] for p in clean.values())
    down = sum(p[1] for p in clean.values())
    with _RATES_LOCK:
        now = time.time()
        cur = _RATES["servers"].setdefault(sid, {
            "at": 0, "rate_up": 0.0, "rate_down": 0.0,
            "pending_up": 0, "pending_down": 0,
        })
        dt = now - cur["at"]
        if not cur["at"] or dt < 0 or dt > RATE_STALE_SECONDS:
            # 首次上报或长时间断流后的第一笔只建基线；已记账的字节不受影响。
            cur.update(at=now, measured=False, pending_up=0, pending_down=0)
            return
        if dt < MIN_RATE_INTERVAL:
            cur["pending_up"] += up
            cur["pending_down"] += down
            return
        cur.update(at=now, measured=True, rate_up=(up + cur["pending_up"]) / dt,
                   rate_down=(down + cur["pending_down"]) / dt, pending_up=0, pending_down=0)
        sample = _rate_total([r for r in _RATES["servers"].values() if _fresh_rate(r, now)])
        history = _RATES.get("history")
        if history is None:
            history = _RATES["history"] = deque(maxlen=RATE_HISTORY_SECONDS)
        if history and history[-1]["sampled_at"] > sample["sampled_at"]:
            history.clear()  # 系统时钟回拨
        if history and history[-1]["sampled_at"] // 1000 == sample["sampled_at"] // 1000:
            history[-1] = sample
        else:
            history.append(sample)


def current_rates(include_history=False):
    """返回各节点速率及其总和。

    总速率必须由所有节点速率相加得到；若拿“最近一次上报的增量”当总量，
    多节点交错上报时会把其他节点的流量漏掉，产生明显跳动。
    """
    with _RATES_LOCK:
        now = time.time()
        fresh = {sid: r for sid, r in _RATES["servers"].items() if _fresh_rate(r, now)}
        result = {"total": _rate_total(fresh.values()),
                  "servers": {sid: _rate_total([fresh[sid]] if sid in fresh else [])
                              for sid in _RATES["servers"]}}
        if include_history:
            end = int(now * 1000)
            history = _RATES.get("history", ())
            result.update(as_of=end, last_sample_at=history[-1]["sampled_at"] if history else 0,
                          history=[p for p in history if 0 <= end - p["sampled_at"] <= RATE_HISTORY_SECONDS * 1000])
        return result


# ------------------------------------------------------------------ 系统状态 (3x-ui 风格)

_SYS_PREV = {"cpu": None}


def h_system(ctx):
    """面板主机的 CPU/内存/磁盘/负载 (读 /proc, 纯标准库)"""
    out = {"cpu": 0.0, "mem": {}, "disk": {}, "load": [], "uptime": 0}
    try:
        with open("/proc/stat") as f:
            parts = f.readline().split()[1:]
        vals = list(map(int, parts))
        idle = vals[3] + vals[4]
        total = sum(vals)
        prev = _SYS_PREV["cpu"]
        if prev:
            dt = total - prev[1]
            di = idle - prev[0]
            out["cpu"] = round(max(0.0, min(100.0, (1 - di / dt) * 100)), 1) if dt > 0 else 0.0
        _SYS_PREV["cpu"] = (idle, total)
    except OSError:
        pass
    try:
        mem = {}
        with open("/proc/meminfo") as f:
            for line in f:
                k, _, v = line.partition(":")
                mem[k.strip()] = int(v.strip().split()[0]) * 1024
        total = mem.get("MemTotal", 0)
        avail = mem.get("MemAvailable", 0)
        out["mem"] = {"total": total, "used": total - avail,
                      "percent": round((total - avail) / total * 100, 1) if total else 0}
    except (OSError, ValueError):
        pass
    try:
        st = os.statvfs("/")
        total = st.f_blocks * st.f_frsize
        free = st.f_bavail * st.f_frsize
        out["disk"] = {"total": total, "used": total - free,
                       "percent": round((total - free) / total * 100, 1) if total else 0}
    except OSError:
        pass
    try:
        out["load"] = list(os.getloadavg())
    except OSError:
        pass
    try:
        with open("/proc/uptime") as f:
            out["uptime"] = int(float(f.read().split()[0]))
    except OSError:
        pass
    return 200, out


def h_agent_info(ctx):
    """agent 通道信息: CA 指纹(供操作员在节点侧人工比对)与端口"""
    return 200, {"ca_fingerprint": agent_cert_fingerprint()}


def h_certs(ctx):
    """证书管理: 各节点证书状态一览 (申请/续签由节点 sing-box ACME 自动完成)"""
    servers = sbtool.load_servers(BASE)
    now = time.time()
    out = []
    for sid, srv in servers.items():
        exp = srv.get("cert_not_after") or 0
        days = round((exp - now) / 86400, 1) if exp else None
        if not exp:
            status = "pending"     # 未上报/申请中
        elif days < 0:
            status = "expired"
        elif days < 10:
            status = "expiring"
        else:
            status = "ok"
        out.append({
            "sid": sid, "name": srv.get("name", sid),
            "domain": srv.get("domain", ""),
            "domain6": srv.get("domain6", ""),
            "ip_status": sbtool.server_family_status(srv),
            "cert_mode": srv.get("cert_mode") or "",
            "self_cert_domain": srv.get("self_cert_domain", ""),
            "self_cert_status": srv.get("self_cert_status", ""),
            "self_cert_error": srv.get("self_cert_error", ""),
            "self_cert_dns": srv.get("self_cert_dns", []),
            "self_cert_fetched_serial": srv.get("self_cert_fetched_serial", ""),
            "self_cert_fetched_sans": srv.get("self_cert_fetched_sans", []),
            "self_cert_pin": srv.get("self_cert_pin", ""),
            "self_cert_at": srv.get("self_cert_at", 0),
            "issuer": srv.get("cert_issuer", ""),
            "not_after": exp, "days_left": days, "status": status,
            "online": bool(srv.get("last_seen")) and now - srv["last_seen"] < sbtool.NODE_HEARTBEAT_TTL,
        })
    return 200, out


# ---- agent 通道处理器 (仅 agent HTTPS 监听口, Bearer 节点 token 认证)

class Raw:
    """二进制/文本直出响应"""
    def __init__(self, data, ctype="application/octet-stream"):
        self.data = data
        self.ctype = ctype


def h_agent_config(ctx):
    """长轮询配置下发: hash 不变则挂起至变更或超时, 实现配置秒级下发"""
    cur = ctx.query.get("hash", "")
    try:
        wait = min(max(int(ctx.query.get("wait") or 0), 0), 45)
    except ValueError:
        wait = 0
    if wait:  # 限制单节点并发长轮询, 防被攻陷 token 耗尽面板线程
        with _CONFPULL_LOCK:
            n = _CONFPULL.get(ctx.sid, 0)
            if n >= 2:
                raise ApiError("并发长轮询超限", 429)
            _CONFPULL[ctx.sid] = n + 1
    try:
        touch_server(ctx.sid, last_seen=int(time.time()))  # 心跳前置; 不用连接来源冒充公网 IP
        deadline = time.time() + wait
        h = desired_hash(ctx.sid)
        while cur and h == cur and time.time() < deadline:
            time.sleep(1)
            h = desired_hash(ctx.sid)
    finally:
        if wait:
            with _CONFPULL_LOCK:
                left = _CONFPULL.get(ctx.sid, 1) - 1
                if left:
                    _CONFPULL[ctx.sid] = left
                else:
                    _CONFPULL.pop(ctx.sid, None)
    # 长轮询期间可能已撤销节点令牌或禁用该节点。
    with PROC_LOCK:
        sid, srv, _ = auth_agent(ctx.headers)
        if sid != ctx.sid:
            raise ApiError("令牌无效", 401)
        touch_server(ctx.sid, last_seen=int(time.time()))
    settings = sbtool.get_settings(BASE)
    agent_meta = {"heartbeat_interval": settings["node_heartbeat_interval"], "live_connections": True,
                  "access_log_since": settings["access_log_since"] if settings["access_log_enabled"] else 0}
    if srv.get("agent_auto_update", True):
        version, digest, _ = agent_release()
        if digest:
            # 同时兼容只识别 agent_sha256 的旧版 HTTPS Agent。
            agent_meta.update(agent_target_version=version, agent_sha256=digest)
    if cur and cur == h:
        # 即使配置未变也带上 agent 版本信息, 便于节点自更新
        return 200, {"unchanged": True, "hash": h, **agent_meta}
    bundle = call_sbtool(sbtool.server_bundle, BASE, ctx.sid)
    with PROC_LOCK:
        if auth_agent(ctx.headers)[0] != ctx.sid:
            raise ApiError("令牌无效", 401)
        note_config_users(ctx.sid, bundle["config"])
    bundle.update(agent_meta)
    return 200, bundle


@functools.lru_cache(maxsize=1)
def agent_release():
    """同一次面板发布固定一份本地快照：版本、校验值和下载内容始终一致。"""
    path = os.path.join(ROOT, "agent.py")
    try:
        with open(path, "rb") as f:
            data = f.read(1024 * 1024 + 1)
        match = re.search(rb'^VERSION = "(\d{1,6}\.\d{1,6}\.\d{1,6})"$', data, re.M)
        if match and len(data) <= 1024 * 1024:
            compile(data, path, "exec", dont_inherit=True)
            return match[1].decode("ascii"), hashlib.sha256(data).hexdigest(), data
    except (OSError, ValueError, SyntaxError):
        pass
    return "", "", b""


def h_agent_ruleset(ctx):
    tag = ctx.match.group(1)
    cat = sbtool.load_json_strict(sbtool.paths(BASE)["catalog"], {})
    ent = cat.get(tag)
    if not ent:
        raise ApiError("规则集不存在", 404)
    fp = os.path.normpath(os.path.join(BASE, ent["file"]))
    if not fp.startswith(os.path.join(os.path.abspath(BASE), "rulesets") + os.sep):
        raise ApiError("路径非法", 400)
    try:
        with open(fp, "rb") as f:
            return 200, Raw(f.read())
    except OSError:
        raise ApiError("规则集文件缺失", 404)


def h_agent_binary(ctx):
    arch = ctx.match.group(1)
    fp = os.path.join(BASE, "bin", "sing-box-linux-%s" % arch)
    if not os.path.isfile(fp):
        raise ApiError("面板未托管该架构的 sing-box 二进制", 404)
    with open(fp, "rb") as f:
        return 200, Raw(f.read())


def h_agent_agentpy(ctx):
    _, digest, data = agent_release()
    if not data:
        raise ApiError("Agent 发布包不可用", 503)
    if "sha256" in ctx.query:  # 新版在线升级；无参数的首次安装仍然可用
        if not ctx.srv.get("agent_auto_update", True):
            raise ApiError("该节点已暂停 Agent 自动更新", 403)
        if ctx.query["sha256"] != digest:
            raise ApiError("Agent 版本已变更，请重新获取更新信息", 409)
    return 200, Raw(data, "text/x-python")


def h_agent_install(ctx):
    """静态安装脚本 (不含任何机密; 完整性由安装命令中的 sha256 校验保证)"""
    with open(os.path.join(ROOT, "install_node.sh"), "rb") as f:
        return 200, Raw(f.read(), "text/x-shellscript")


def h_agent_faketls(ctx):
    """静态证书生成脚本；目标域名由节点元信息提供，不在脚本中硬编码。"""
    with open(os.path.join(ROOT, "tools", "faketls.sh"), "rb") as f:
        return 200, Raw(f.read(), "text/x-shellscript")


def h_agent_activate(ctx):
    """一次性安装令牌兑换永久节点令牌: 原子烧毁安装令牌并轮换永久令牌。
    永久令牌仅此一次以明文返回 (面板只存哈希), 安装命令泄露/重放均无法二次使用。"""
    with PROC_LOCK:
        servers = sbtool.load_servers(BASE)
        srv = servers.get(ctx.sid)
        ih = sbtool.hash_server_token(ctx.token)
        if not srv or not srv.get("install_hash") or \
                not hmac.compare_digest(ih, srv["install_hash"]):
            raise ApiError("安装令牌无效或已使用", 401)
        token = sbtool.gen_server_token()
        srv["token_hash"] = sbtool.hash_server_token(token)
        srv.pop("install_hash", None)  # 烧毁: 一次性
        srv.update(last_seen=0, sb_running=None, sb_running_at=0, sb_running_since=0)
        sbtool.save_servers(BASE, servers)
    return 200, {"ok": True, "token": token}


def h_agent_ca(ctx):
    ensure_agent_cert()
    _, cert, _ = agent_cert_paths()
    with open(cert, "rb") as f:
        return 200, Raw(f.read(), "application/x-pem-file")


MAX_TRAFFIC_BYTES = 1 << 60


def clean_traffic_pair(pair):
    """只接受 JSON 整数; 拒绝 bool/float/NaN/Infinity/负数和超上限值。"""
    if not isinstance(pair, (list, tuple)) or len(pair) != 2:
        return None
    up, down = pair
    if isinstance(up, bool) or isinstance(down, bool):
        return None
    if not isinstance(up, int) or not isinstance(down, int):
        return None
    if up < 0 or down < 0 or up > MAX_TRAFFIC_BYTES or down > MAX_TRAFFIC_BYTES:
        return None
    return [up, down]


def h_agent_report(ctx):
    b = ctx.body
    stats = b.get("stats")
    if not isinstance(stats, dict) or len(stats) > 10000:
        raise ApiError("stats 非法", 400)
    report_id = str(b.get("report_id") or "")
    if report_id and not re.fullmatch(r"[0-9a-f]{32}", report_id):
        raise ApiError("report_id 非法", 400)
    traffic_epoch = b.get("traffic_epoch", "")
    if not isinstance(traffic_epoch, str) or (traffic_epoch and not re.fullmatch(r"[0-9a-f]{32}", traffic_epoch)):
        raise ApiError("流量账期标识非法", 400)
    def clean_public_ip(value):
        try:
            addr = ipaddress.ip_address(str(value or ""))
            return str(addr) if addr.is_global else ""
        except ValueError:
            return ""

    has_family_fields = "public_ipv4" in b or "public_ipv6" in b
    if has_family_fields:
        reported_ipv4 = clean_public_ip(b.get("public_ipv4"))
        reported_ipv6 = clean_public_ip(b.get("public_ipv6"))
    else:
        # 旧 agent 只上报 public_ip: 按地址族归类, 不清空另一族
        legacy = clean_public_ip(b.get("public_ip"))
        reported_ipv4 = legacy if legacy and "." in legacy else None
        reported_ipv6 = legacy if legacy and ":" in legacy else None
    # 只采用 agent 自报且经校验的公网 IP; 连接来源可能是反代/回环地址, 不能冒充节点地址
    reported_ip = reported_ipv4 or reported_ipv6 or ""
    # 心跳先行: 记账/状态维护等任何后续故障都不能把节点打成离线
    now = int(time.time())
    fields = {"last_seen": now,
              "applied_hash": str(b.get("applied_hash") or "")[:64],
              "agent_version": str(b.get("agent_version") or "")[:32],
              "last_error": str(b.get("last_error") or "")[:300]}
    fields["agent_update_https"] = b.get("agent_update_https") if isinstance(b.get("agent_update_https"), bool) else None
    fields["agent_update_error"] = str(b.get("agent_update_error") or "")[:160]
    if reported_ip:
        fields["reported_ip"] = reported_ip
    if has_family_fields:
        prev = ctx.srv or {}
        for family, value in (("ipv4", reported_ipv4), ("ipv6", reported_ipv6)):
            key = "reported_" + family
            at_key = key + "_at"
            if value:
                fields[key] = value
                fields[at_key] = now
            else:
                # 单次探测失败/agent 重启不要立刻清空, 避免订阅族闪断
                prev_val = prev.get(key) or ""
                prev_at = int(prev.get(at_key) or 0)
                if not prev_val or (prev_at and now - prev_at >= REPORTED_IP_GRACE):
                    fields[key] = ""
    else:
        if reported_ipv4 is not None:
            fields["reported_ipv4"] = reported_ipv4
        if reported_ipv6 is not None:
            fields["reported_ipv6"] = reported_ipv6
    if type(b.get("sb_running")) is bool:  # 缺少核心状态或值非法时不刷新核心观测
        fields["sb_running"] = b["sb_running"]
    snapshot = b.get("online_users")
    if fields.get("sb_running") is False:
        fields.update(online_users=[], presence_at=now)
    elif isinstance(snapshot, list) and len(snapshot) <= 10000 and all(
            isinstance(n, str) and re.fullmatch(r"[A-Za-z0-9_-]{1,32}", n) for n in snapshot):
        fields.update(online_users=sorted(set(snapshot)), presence_at=now)
    cert = b.get("cert")
    self_cert = b.get("self_cert")
    if isinstance(cert, dict):  # agent 上报的证书状态
        try:
            fields["cert_not_after"] = int(cert.get("not_after") or 0)
        except (TypeError, ValueError):
            pass
        fields["cert_issuer"] = str(cert.get("issuer") or "")[:128]
    if isinstance(self_cert, dict):
        status = self_cert.get("status")
        fields["self_cert_status"] = status if status in ("ready", "failed") else "failed"
        fields["self_cert_error"] = str(self_cert.get("error") or "")[:500]
        fields["self_cert_domain"] = str(self_cert.get("domain") or ctx.srv.get("self_cert_domain") or "")[:253]
        dns = self_cert.get("dns")
        if isinstance(dns, list):
            valid = set()
            for value in dns[:16]:
                if not isinstance(value, str):
                    continue
                try:
                    address = ipaddress.ip_address(value)
                    valid.add(str(getattr(address, "ipv4_mapped", None) or address))
                except ValueError:
                    pass
            fields["self_cert_dns"] = sorted(valid)
        fetched_serial = self_cert.get("fetched_serial")
        fields["self_cert_fetched_serial"] = (fetched_serial if isinstance(fetched_serial, str)
                                              and re.fullmatch(r"[0-9A-Fa-f]{1,128}", fetched_serial) else "")
        fetched_sans = self_cert.get("fetched_sans")
        fields["self_cert_fetched_sans"] = list(dict.fromkeys(
            s for s in fetched_sans[:128] if isinstance(s, str) and re.fullmatch(r"[A-Za-z0-9.*_-]{1,253}", s)
        )) if isinstance(fetched_sans, list) else []
        pin = self_cert.get("spki_pin")
        fields["self_cert_pin"] = ("sha256//" + pin if isinstance(pin, str)
                                   and re.fullmatch(r"[A-Za-z0-9+/]{43}=", pin) else "")
        fields["self_cert_at"] = now
        if status == "ready" and fields["self_cert_domain"] != ctx.srv.get("self_cert_domain"):
            fields.update(self_cert_status="pending", self_cert_error="目标域名已变更，等待节点重新生成证书",
                          self_cert_dns=[], self_cert_pin="", self_cert_at=0,
                          self_cert_fetched_serial="", self_cert_fetched_sans=[])
    out = {"ok": True, "accounted": False}
    ignored = []
    users = {}
    with PROC_LOCK:
        # 请求体读取期间可能禁用或轮换令牌；使用提交时的授权和节点分配。
        sid, srv, _ = auth_agent(ctx.headers)
        if sid != ctx.sid:
            raise ApiError("令牌无效", 401)
        if "sb_running" in fields:
            at = time.time()
            prev_at = srv.get("sb_running_at") or 0
            since = at
            if srv.get("sb_running") is fields["sb_running"] and prev_at \
                    and 0 <= at - prev_at < sbtool.NODE_HEARTBEAT_TTL:
                since = srv.get("sb_running_since") or prev_at
            fields.update(sb_running_at=at, sb_running_since=since)
        snapshot_srv = touch_server(sid, **fields)
        try:
            # 近 90 天下发过的用户可补报，但已经删除的用户不再进入账本。
            users = sbtool.load_users(BASE)
            allowed = set(sbtool.server_users(BASE, srv))
            allowed.update(name for name, ts in (srv.get("config_users") or {}).items()
                           if name in users and time.time() - int(ts) < 90 * 86400)
            clean = {}
            for name, pair in stats.items():
                pair = clean_traffic_pair(pair)
                if pair is None:
                    continue
                if name in allowed:
                    clean[name] = pair
                else:
                    ignored.append(name)
            applied = sbtool.add_traffic(BASE, sid, clean, report_id, traffic_epoch=traffic_epoch)
            # 账本已写入；速率或状态维护失败不应让节点重传该笔。
            out["accounted"] = True
            if fields.get("sb_running") is False:
                with _RATES_LOCK:
                    _RATES["servers"].pop(sid, None)
            elif applied and b.get("traffic_sample_ok", True) is not False:
                note_report_rates(sid, clean)
            sbtool.sync_user_states(BASE, users_lock=PROC_LOCK)
        except sbtool.TrafficEpochChanged as e:
            out["traffic_epoch"] = e.args[0]
        except Exception:
            import traceback
            traceback.print_exc()  # report 流量记账失败不影响心跳
        if snapshot_srv is not None and "presence_at" in fields:
            rates = b.get("user_rates") if "traffic_epoch" not in out and b.get("traffic_sample_ok") is not False else None
            details = None
            if fields["agent_update_https"] is True and fields.get("sb_running") is True:
                details = sanitize_live_connections(b.get("live_connections"), snapshot_srv["online_users"], users)
            record_user_live(sid, now, snapshot_srv["online_users"],
                             rates, b.get("client_ips") if fields["agent_update_https"] else None, details)
            if details is not None and out["accounted"]:
                actions = _take_connection_actions(sid, snapshot_srv, users, time.time())
                if actions:
                    out["connection_actions"] = actions
    if srv.get("dns_managed") and srv.get("cert_mode") == "acme":
        try:
            maybe_dns_sync(sid)
        except Exception:
            import traceback
            traceback.print_exc()  # DNS 调度失败不改变已提交的账本结果
    if ignored:
        out["ignored_users"] = sorted(ignored)[:200]
    return 200, out


def h_agent_connection_results(ctx):
    results = ctx.body.get("results")
    if not isinstance(results, list) or len(results) > MAX_CLOSE_BATCH:
        raise ApiError("断开连接结果非法")
    with PROC_LOCK:
        sid, srv, _ = auth_agent(ctx.headers)
        if sid != ctx.sid or srv.get("agent_update_https") is not True:
            raise ApiError("无权回报此节点的断开结果", 403)
        jobs = _connection_jobs(sid, time.time())
        for result in results:
            if not isinstance(result, list) or len(result) != 2:
                continue
            request, status = result
            if not isinstance(request, str) or status not in ("closed", "gone", "failed"):
                continue
            job = jobs.get(request)
            if not job or job["status"] != "sent":
                continue
            job["status"] = status
            if status in ("closed", "gone"):
                live = _stored_live_row(sid, job["user"], srv.get("presence_at", 0))
                if "connections" in live:
                    live["connections"] = [r for r in live["connections"] if r["id"] != job["connection"]]
    return 200, {"ok": True}


def h_agent_access(ctx):
    events = ctx.body.get("events")
    policy = ctx.body.get("policy")
    if not isinstance(events, list) or len(events) > access_logs.MAX_BATCH or type(policy) is not int:
        raise ApiError("日志批次非法")
    with PROC_LOCK:
        sid, srv, _ = auth_agent(ctx.headers)
        if sid != ctx.sid:
            raise ApiError("令牌无效", 401)
        settings = sbtool.get_settings(BASE)
        if not settings["access_log_enabled"] or policy <= 0 or policy != settings["access_log_since"]:
            return 200, {"stored": 0, "active": False}
        now = int(time.time() * 1000)
        cutoff = max(policy, access_log_cutoff(settings, now))
        users = sbtool.load_users(BASE)
        mode = srv["users_mode"]
        allowed = set(users) if mode == "all" else set(srv["users"]) & users.keys() if mode == "selected" else set()
        rows = []
        for entry in events:
            if not isinstance(entry, list) or len(entry) != 4:
                continue
            conn, name, target, at = entry
            if not isinstance(name, str) or name not in allowed or not isinstance(conn, str) \
                    or not re.fullmatch(r"[0-9a-f]{32}", conn) or type(at) is not int or not cutoff <= at <= now + 300_000:
                continue
            user = users[name]
            if at < (user.get("access_log_created_ms") or (user.get("created_at") or 0) * 1000):
                continue
            site = access_logs.site_name(target)
            if site:
                rows.append((sid, conn, access_logs.account_key(name, user), site, at))
        try:
            stored = access_logs.write(BASE, rows)
        except (OSError, sqlite3.Error):
            raise ApiError("访问日志暂不可写", 503) from None
    return 200, {"stored": stored, "active": True}


def h_agent_node_meta(ctx):
    s = sbtool.get_settings(BASE)
    return 200, {"sni": sbtool.server_sni(s, ctx.srv) or "anytls.example.com",
                 "name": ctx.srv.get("name", ctx.sid),
                 "domain": ctx.srv.get("domain", ""),
                 "domain6": ctx.srv.get("domain6", ""),
                 "ip_mode": ctx.srv.get("ip_mode") or "dual",
                 "cert_mode": ctx.srv.get("cert_mode") or "unsafe",
                 "self_cert_domain": ctx.srv.get("self_cert_domain") or "",
                 "port": ctx.srv.get("port")}



# ---- user (self)

def h_me(ctx):
    name = ctx.user["name"]
    users = sbtool.load_users(BASE)
    u = users.get(name)
    if not u:
        raise ApiError("用户不存在", 404)
    s = sbtool.get_settings(BASE)
    host = request_host_port(ctx.headers)
    scheme = "https" if ctx.headers.get("X-Forwarded-Proto") == "https" else "http"
    v = user_view(name, u, s, host, scheme)
    # 我的出口信息
    rc = routes_data()
    my_final = rc.get("user_final", {}).get(name) or rc.get("final") or s.get("final", "direct")
    my_rules = [r for r in rc.get("rules", []) if name in (r.get("users") or [])]
    v["exit"] = my_final
    v["my_rules"] = len(my_rules)
    v["server_port"] = s["port"]
    v["sni"] = s.get("sni") or ""
    return 200, v


def h_me_password(ctx):
    name = ctx.user["name"]
    with PROC_LOCK:
        check_session(ctx.user, "user")
        return _me_password_locked(name, ctx.body)


def h_me_email(ctx):
    with PROC_LOCK:
        check_session(ctx.user, "user")
        users = sbtool.load_users(BASE)
        name = ctx.user["name"]
        email = checked_user_email(users, name, ctx.body.get("email"))
        if users[name].get("email", "") != email:
            users[name]["email"] = email
            sbtool.save_users(BASE, users)
    return 200, {"email": email}


def _me_password_locked(name, b):
    users = sbtool.load_users(BASE)
    u = users.get(name)
    if not u:
        raise ApiError("用户不存在", 404)
    if u.get("panel_password_hash"):
        if not sbtool.verify_password(b.get("old") or "", u["panel_password_hash"]):
            raise ApiError("原密码错误", 403)
    new = b.get("new") or ""
    if len(new) < 6:
        raise ApiError("新密码至少 6 位")
    u["panel_password_hash"] = sbtool.hash_password(new)
    u["sv"] = u.get("sv", 0) + 1  # 使旧会话失效
    sbtool.save_users(BASE, users)
    return 200, {"ok": True, "token": make_token("user", name, user_ver(u))}


def h_me_refresh_token(ctx):
    """一键重置订阅链接: 换 token, 旧订阅地址立即失效"""
    name = ctx.user["name"]
    with PROC_LOCK:
        check_session(ctx.user, "user")
        users = sbtool.load_users(BASE)
        u = users.get(name)
        if not u:
            raise ApiError("用户不存在", 404)
        u["token"] = sbtool.gen_token()
        sbtool.save_users(BASE, users)
    s = sbtool.get_settings(BASE)
    host = request_host_port(ctx.headers)
    scheme = "https" if ctx.headers.get("X-Forwarded-Proto") == "https" else "http"
    v = user_view(name, u, s, host, scheme)
    return 200, {"ok": True, "token": u["token"], "sub_url": v["sub_url"]}


# ---- panel content

ANNOUNCEMENT_MAX_BYTES = 16 * 1024
DOCUMENT_MAX_BYTES = 64 * 1024
DOCUMENT_MAX_COUNT = 50


def announcement_path():
    return os.path.join(BASE, "announcement.json")


def load_announcement():
    return sbtool.load_json_strict(announcement_path(), None)


def documents_path():
    return os.path.join(BASE, "documents.json")


def load_documents():
    return sbtool.load_json_strict(documents_path(), {})


def content_text(body, key, label, max_bytes):
    value = body.get(key)
    if not isinstance(value, str) or "\0" in value:
        raise ApiError("%s 必须为文本" % label)
    try:
        size = len(value.encode("utf-8"))
    except UnicodeEncodeError as e:
        raise ApiError("%s 包含无效字符" % label) from e
    if size > max_bytes:
        raise ApiError("%s 超出大小限制" % label, 413)
    return value


def h_announcement_get(ctx):
    return 200, {"announcement": load_announcement()}


def h_announcement_put(ctx):
    text = content_text(ctx.body, "content", "广播内容", ANNOUNCEMENT_MAX_BYTES).strip()
    with PROC_LOCK:
        announcement = load_announcement()
        if text != (announcement["content"] if announcement else ""):
            announcement = {"version": secrets.token_hex(16), "content": text} if text else None
            sbtool.save_json(announcement_path(), announcement)
    return 200, {"announcement": announcement}


def h_me_announcement(ctx):
    announcement = load_announcement()
    if announcement:
        u = sbtool.load_users(BASE).get(ctx.user["name"], {})
        if u.get("dismissed_announcement") == announcement["version"]:
            announcement = None
    return 200, {"announcement": announcement}


def h_me_announcement_dismiss(ctx):
    version = ctx.body.get("version")
    if not isinstance(version, str) or not re.fullmatch(r"[0-9a-f]{32}", version):
        raise ApiError("广播版本非法")
    with PROC_LOCK:
        check_session(ctx.user, "user")
        announcement = load_announcement()
        if not announcement or announcement["version"] != version:
            raise ApiError("广播已更新，请查看最新内容", 409)
        users = sbtool.load_users(BASE)
        u = users[ctx.user["name"]]
        if u.get("dismissed_announcement") != version:
            u["dismissed_announcement"] = version
            sbtool.save_users(BASE, users)
    return 200, {"ok": True}


def h_docs_list(ctx):
    docs = load_documents()
    return 200, {"documents": [{"id": doc_id, "title": doc["title"]} for doc_id, doc in docs.items()]}


def h_docs_get(ctx):
    doc_id = ctx.match.group(1)
    doc = load_documents().get(doc_id)
    if doc is None:
        raise ApiError("文档不存在", 404)
    return 200, {"id": doc_id, **doc}


def doc_payload(body):
    title = content_text(body, "title", "标题", 400).strip()
    if not title or len(title) > 100 or re.search(r"[\x00-\x1f\x7f-\x9f\u2028\u2029]", title):
        raise ApiError("标题需为 1–100 字的单行文本")
    markdown = content_text(body, "markdown", "文档内容", DOCUMENT_MAX_BYTES)
    if not markdown.strip():
        raise ApiError("文档内容不能为空")
    return {"title": title, "markdown": markdown}


def h_docs_create(ctx):
    doc = doc_payload(ctx.body)
    with PROC_LOCK:
        docs = load_documents()
        if len(docs) >= DOCUMENT_MAX_COUNT:
            raise ApiError("最多可创建 %d 篇文档" % DOCUMENT_MAX_COUNT)
        doc_id = secrets.token_hex(16)
        docs[doc_id] = doc
        sbtool.save_json(documents_path(), docs)
    return 201, {"id": doc_id, **doc}


def h_docs_update(ctx):
    doc_id = ctx.match.group(1)
    doc = doc_payload(ctx.body)
    with PROC_LOCK:
        docs = load_documents()
        if doc_id not in docs:
            raise ApiError("文档不存在", 404)
        docs[doc_id] = doc
        sbtool.save_json(documents_path(), docs)
    return 200, {"id": doc_id, **doc}


def h_docs_delete(ctx):
    doc_id = ctx.match.group(1)
    with PROC_LOCK:
        docs = load_documents()
        if doc_id not in docs:
            raise ApiError("文档不存在", 404)
        del docs[doc_id]
        sbtool.save_json(documents_path(), docs)
    return 200, {"ok": True}


# ------------------------------------------------------------------ routing

ROUTES = [
    # method, pattern, handler, role (None=公开, "admin", "user", "any")
    ("GET", r"/api/meta", h_meta, None),
    ("POST", r"/api/setup", h_setup, None),
    ("POST", r"/api/login", h_login, None),
    ("GET", r"/api/status", h_status, "admin"),
    ("GET", r"/api/nodes", h_nodes_list, "admin"),
    ("POST", r"/api/nodes", h_nodes_add, "admin"),
    ("POST", r"/api/nodes/parse", h_nodes_parse, "admin"),
    ("POST", r"/api/nodes/import", h_nodes_import, "admin"),
    ("PUT", r"/api/nodes/([^/]+)", h_nodes_update, "admin"),
    ("DELETE", r"/api/nodes/([^/]+)", h_nodes_del, "admin"),
    ("POST", r"/api/nodes/([^/]+)/test", h_nodes_test, "admin"),
    ("GET", r"/api/servers", h_servers_list, "admin"),
    ("POST", r"/api/servers", h_servers_add, "admin"),
    ("PUT", r"/api/servers/([0-9a-f]{8})", h_servers_update, "admin"),
    ("DELETE", r"/api/servers/([0-9a-f]{8})", h_servers_del, "admin"),
    ("POST", r"/api/servers/([0-9a-f]{8})/token", h_servers_token, "admin"),
    ("POST", r"/api/servers/([0-9a-f]{8})/dns_sync", h_servers_dns_sync, "admin"),
    ("GET", r"/api/servers/([0-9a-f]{8})/config", h_servers_config, "admin"),
    ("GET", r"/api/traffic", h_traffic, "admin"),
    ("GET", r"/api/traffic/rates", h_traffic_rates, "admin"),
    ("POST", r"/api/traffic/reset", h_traffic_reset, "admin"),
    ("GET", r"/api/system", h_system, "admin"),
    ("GET", r"/api/certs", h_certs, "admin"),
    ("GET", r"/api/agent-info", h_agent_info, "admin"),
    ("GET", r"/api/users", h_users_list, "admin"),
    ("GET", r"/api/users/status", h_users_status, "admin"),
    ("GET", r"/api/users/([^/]+)/usage", h_user_usage, "admin"),
    ("GET", r"/api/users/([^/]+)/connections", h_user_connections, "admin"),
    ("POST", r"/api/users/([^/]+)/connections/close", h_user_disconnect, "admin"),
    ("POST", r"/api/users/([^/]+)/access", h_user_access, "admin"),  # 目标过滤条件不出现在反代访问日志 URL
    ("POST", r"/api/users", h_users_add, "admin"),
    ("PUT", r"/api/users/([^/]+)", h_users_update, "admin"),
    ("PUT", r"/api/users/([^/]+)/servers", h_users_servers, "admin"),
    ("POST", r"/api/users/([^/]+)/reset_usage", h_users_reset_usage, "admin"),
    ("DELETE", r"/api/users/([^/]+)", h_users_del, "admin"),
    ("GET", r"/api/routes", h_routes_list, "admin"),
    ("POST", r"/api/routes", h_routes_add, "admin"),
    ("POST", r"/api/routes/move", h_routes_move, "admin"),
    ("PUT", r"/api/routes/([0-9]{1,10})", h_routes_update, "admin"),
    ("DELETE", r"/api/routes/(\d+)", h_routes_del, "admin"),
    ("POST", r"/api/routes/final", h_routes_final, "admin"),
    ("DELETE", r"/api/routes/final", h_routes_final_del, "admin"),
    ("GET", r"/api/rulesets", h_rulesets, "admin"),
    ("GET", r"/api/rulesets/sources", h_ruleset_sources, "admin"),
    ("POST", r"/api/rulesets/index", h_ruleset_index, "admin"),
    ("POST", r"/api/rulesets/download", h_rulesets_download, "admin"),
    ("GET", r"/api/settings", h_settings_get, "admin"),
    ("PUT", r"/api/settings", h_settings_put, "admin"),
    ("GET", r"/api/settings/templates/(singbox|mihomo)", h_sub_template_get, "admin"),
    ("PUT", r"/api/settings/templates/(singbox|mihomo)", h_sub_template_put, "admin"),
    ("POST", r"/api/settings/admin", h_settings_admin, "admin"),
    ("POST", r"/api/settings/cf_test", h_settings_cf_test, "admin"),
    ("GET", r"/api/telegram", h_telegram_get, "admin"),
    ("PUT", r"/api/telegram", h_telegram_put, "admin"),
    ("POST", r"/api/telegram/test", h_telegram_test, "admin"),
    ("POST", r"/api/telegram/pair", h_telegram_pair, "admin"),
    ("GET", r"/api/content/announcement", h_announcement_get, "admin"),
    ("PUT", r"/api/content/announcement", h_announcement_put, "admin"),
    ("GET", r"/api/content/docs", h_docs_list, "admin"),
    ("POST", r"/api/content/docs", h_docs_create, "admin"),
    ("GET", r"/api/content/docs/([0-9a-f]{32})", h_docs_get, "admin"),
    ("PUT", r"/api/content/docs/([0-9a-f]{32})", h_docs_update, "admin"),
    ("DELETE", r"/api/content/docs/([0-9a-f]{32})", h_docs_delete, "admin"),
    ("GET", r"/api/me", h_me, "user"),
    ("PUT", r"/api/me/email", h_me_email, "user"),
    ("POST", r"/api/me/password", h_me_password, "user"),
    ("POST", r"/api/me/refresh_token", h_me_refresh_token, "user"),
    ("GET", r"/api/me/announcement", h_me_announcement, "user"),
    ("POST", r"/api/me/announcement/dismiss", h_me_announcement_dismiss, "user"),
    ("GET", r"/api/me/docs", h_docs_list, "user"),
    ("GET", r"/api/me/docs/([0-9a-f]{32})", h_docs_get, "user"),
]

SUB_HTML = """<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>__TITLE__</title>
<style>
body{margin:0;min-height:100vh;display:flex;align-items:center;justify-content:center;
background:#0f1115;color:#e6e8eb;font-family:-apple-system,"PingFang SC","Microsoft YaHei",sans-serif}
.card{width:min(680px,92vw);background:#171a21;border:1px solid #262b36;border-radius:14px;padding:28px}
h1{font-size:20px;margin:0 0 4px}.brand{color:#4cc2ff}
.sub{color:#8b93a3;font-size:13px;margin-bottom:18px}
.row{margin:14px 0}.label{font-size:12px;color:#8b93a3;margin-bottom:6px}
.box{background:#0d0f13;border:1px solid #262b36;border-radius:8px;padding:12px;
word-break:break-all;font-family:ui-monospace,Menlo,monospace;font-size:12px;line-height:1.6}
button{margin-top:8px;background:#4cc2ff;border:none;color:#04121c;border-radius:6px;
padding:8px 16px;font-size:13px;cursor:pointer}
button:hover{opacity:.85}.warn{color:#e2b93d;font-size:13px}
</style></head><body><div class="card">
<h1><span class="brand">KSING</span>-UI · 订阅</h1>
<div class="sub">用户 __NAME__ __STATE__</div>
__BODY__
</div>
<script>
function cp(id,btn){navigator.clipboard.writeText(document.getElementById(id).textContent).then(()=>{btn.textContent='已复制';setTimeout(()=>btn.textContent='复制',1500)})}
</script></body></html>"""


def sub_page(name, links, sub_url):
    name = html.escape(name)
    rows = []
    if sub_url:
        subs = [("v2rayN/通用", sub_url),
                ("sing-box", sub_url + "?type=singbox"),
                ("mihomo / Clash", sub_url + "?type=clash")]
        box = []
        for i, (label, url) in enumerate(subs):
            box.append('<div class="label">%s 订阅地址</div>'
                       '<div class="box" id="sub%d">%s</div>'
                       '<button onclick="cp(\'sub%d\',this)">复制</button>'
                       % (label, i, html.escape(url), i))
        rows.append('<div class="row">%s</div>' % "\n".join(box))
    if links:
        box = []
        for i, link in enumerate(links):
            box.append('<div class="box" style="margin-bottom:6px" id="link%d">%s</div>'
                       '<button onclick="cp(\'link%d\',this)">复制</button>'
                       % (i, html.escape(link), i))
        rows.append('<div class="row"><div class="label">节点链接 (AnyTLS, 共 %d 条)</div>%s</div>'
                    % (len(links), "\n".join(box)))
    if not links:
        rows.append('<div class="warn">该用户已禁用或暂无可用节点。</div>')
    page = SUB_HTML.replace("__TITLE__", "KSING-UI 订阅")
    page = page.replace("__NAME__", name)
    page = page.replace("__STATE__", "" if links else "(不可用)")
    page = page.replace("__BODY__", "\n".join(rows))
    return page


def sub_format(handler):
    """订阅格式: ?type= 优先, 否则 UA 嗅探; 返回 singbox / clash / v2ray"""
    t = (handler.sub_query.get("type") or handler.sub_query.get("format") or "").lower()
    if t in ("singbox", "sing-box", "sfa", "sfi"):
        return "singbox"
    if t in ("clash", "mihomo", "yaml"):
        return "clash"
    if t in ("v2ray", "v2rayn", "b64", "links", "raw"):
        return "v2ray"
    ua = handler.headers.get("User-Agent", "").lower()
    if "clash" in ua or "mihomo" in ua or "stash" in ua:
        return "clash"
    if "sing-box" in ua or "sfa" in ua or "sfi" in ua:
        return "singbox"
    return "v2ray"


def handle_sub(handler, token, s):
    users = sbtool.load_users(BASE)
    found = None
    for name, u in users.items():
        tok = u.get("token") or ""
        if hmac.compare_digest(tok.encode("utf-8"), token.encode("utf-8")):
            found = (name, u)
            break
    if not found:
        handler.send_text(404, "")
        return
    handler._subscription_response = True
    name, u = found
    req_host = request_host_port(handler.headers)
    scheme = "https" if handler.headers.get("X-Forwarded-Proto") == "https" else "http"
    v = user_view(name, u, s, req_host, scheme)
    accept = handler.headers.get("Accept", "")
    if "text/html" in accept and not (handler.sub_query.get("type") or handler.sub_query.get("format")):
        handler.send_html(200, sub_page(name, v["links"], v["sub_url"]))
        return
    # 信息节点置顶 (流量/到期状态常驻客户端); 过期/耗尽/禁用后真实节点已被剔除, 只剩状态
    nodes = sub_info_nodes(v) + (user_nodes(name, u) if u.get("enable") else [])
    tr = v["traffic"]
    info_hdr = {"Subscription-Userinfo": "upload=%d; download=%d; total=%d; expire=%d"
                                         % (tr["up"], tr["down"],
                                            v["traffic_limit"], v["expire_at"]),
                "Profile-Update-Interval": "12"}
    fmt = sub_format(handler)
    if fmt == "clash":
        handler._send(200, subscription_templates.render("mihomo", nodes, load_sub_templates().get("mihomo")),
                      "application/x-yaml; charset=utf-8",
                      dict(info_hdr, **{
                          "Content-Disposition": "attachment; filename*=UTF-8''ksing.yaml"}))
        return
    if fmt == "singbox":
        handler._send(200, subscription_templates.render("singbox", nodes, load_sub_templates().get("singbox")),
                      "application/json; charset=utf-8",
                      dict(info_hdr, **{
                          "Content-Disposition": "attachment; filename*=UTF-8''ksing.json"}))
        return
    links = ["socks://%s@%s:%d#%s" % (INFO_SOCKS_USERINFO, n["server"], n["port"],
                                      urllib.parse.quote(n["name"], safe=""))
             for n in nodes if n.get("socks")] + v["links"]
    if handler.sub_query.get("format") == "raw":
        handler.send_text(200, "\n".join(links) + "\n")
        return
    raw = "\n".join(links) + "\n"
    body = base64.b64encode(raw.encode()).decode()
    handler.send_text(200, body, headers=dict(info_hdr, **{
        "Content-Disposition": "attachment; filename*=UTF-8''ksing-ui"}))


# ------------------------------------------------------------------ HTTP server

class Ctx:
    def __init__(self, handler, body, query, user, match):
        self.handler = handler
        self.body = body
        self.query = query
        self.user = user
        self.match = match
        self.headers = handler.headers
        self.client_ip = handler.client_address[0]


class DecodedMatch:
    """路由先匹配原始 URL path, 捕获段再解码: 兼容旧数据中包含 / 的 tag"""

    def __init__(self, match):
        self._match = match

    def group(self, *args):
        value = self._match.group(*args)
        if isinstance(value, tuple):
            return tuple(urllib.parse.unquote(v) if v is not None else None for v in value)
        return urllib.parse.unquote(value) if value is not None else None


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"
    server_version = "ksing-ui"

    def setup(self):
        super().setup()
        self.connection.settimeout(30)  # 防慢速连接占用线程

    def log_message(self, fmt, *args):
        pass

    # ---- response helpers
    def _send(self, code, body, ctype, extra=None):
        data = body.encode("utf-8") if isinstance(body, str) else body
        self.send_response(code)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.send_header("X-Content-Type-Options", "nosniff")
        self.send_header("X-Frame-Options", "DENY")
        self.send_header("Referrer-Policy", "no-referrer")
        if ctype.startswith("application/json") or self._private_response:
            self.send_header("Cache-Control", "no-store")
        if self._subscription_response:
            self.send_header("Vary", "User-Agent, Accept")
        if self.close_connection:
            self.send_header("Connection", "close")  # 告知客户端勿复用即将关闭的连接
        for k, v in (extra or {}).items():
            self.send_header(k, v)
        self.end_headers()
        if self.command != "HEAD":
            self.wfile.write(data)

    def send_json(self, code, obj):
        self._send(code, json.dumps(obj, ensure_ascii=False), "application/json; charset=utf-8")

    def send_html(self, code, html):
        self._send(code, html, "text/html; charset=utf-8")

    def send_text(self, code, text, headers=None):
        self._send(code, text, "text/plain; charset=utf-8", headers)

    # ---- request helpers
    def request_length(self):
        """只支持单一、定长的请求体；不接受歧义 framing 或 GET 请求体。"""
        lengths = self.headers.get_all("Content-Length", [])
        if self.headers.get_all("Transfer-Encoding") or len(lengths) > 1 \
                or (lengths and not re.fullmatch(r"[0-9]{1,10}", lengths[0].strip())):
            self.close_connection = True
            raise ApiError("请求体长度非法或使用了不支持的传输编码")
        n = int(lengths[0]) if lengths else 0
        if n and self.command not in ("POST", "PUT", "DELETE"):
            self.close_connection = True
            raise ApiError("此方法不接受请求体")
        return n

    def read_body(self, max_bytes=4 * 1024 * 1024):
        n = self._request_length
        if not n:
            return {}
        if n > max_bytes:
            self.close_connection = True  # 残留 body 不读, 断开防破坏 keep-alive 解析
            raise ApiError("请求体过大", 413)
        raw = self.rfile.read(n)
        try:
            if len(raw) != n:
                self.close_connection = True
                raise ValueError("incomplete body")
            obj = json.loads(raw.decode("utf-8"))
        except (ValueError, RecursionError):
            raise ApiError("请求体必须是 JSON")
        if not isinstance(obj, dict):
            raise ApiError("请求体必须是 JSON 对象")
        return obj

    def handle_agent(self, path, query):
        """agent 通道: /agent/* 接口, 节点 token 认证。返回 True 表示已处理。"""
        for method, pattern, fn in AGENT_ROUTES_PUBLIC:
            if method == self.command and re.fullmatch(pattern, path):
                code, obj = fn(Ctx(self, {}, query, None, None))
                self._send(code, obj.data, obj.ctype)
                return True
        for method, pattern, fn in AGENT_ROUTES_INSTALL:
            if method != self.command:
                continue
            m = re.fullmatch(pattern, path)
            if not m:
                continue
            try:
                sid, srv, token = auth_agent_install(self.headers)  # 先认证再读 body
            except ApiError:
                self._drop_unread_body()
                raise
            body = {}
            if self.command in ("POST", "PUT", "DELETE"):
                body = self.read_body(16 * 1024)
            ctx = Ctx(self, body, query, None, m)
            ctx.sid = sid
            ctx.srv = srv
            ctx.token = token
            code, obj = fn(ctx)
            self.send_json(code, obj)
            return True
        for method, pattern, fn in AGENT_ROUTES:
            if method != self.command:
                continue
            m = re.fullmatch(pattern, path)
            if not m:
                continue
            try:
                sid, srv, token = auth_agent(self.headers)  # 先认证再读 body, 防未认证资源消耗
            except ApiError:
                self._drop_unread_body()
                raise
            body = {}
            if self.command in ("POST", "PUT", "DELETE"):
                body = self.read_body()
            ctx = Ctx(self, body, query, None, m)
            ctx.sid = sid
            ctx.srv = srv
            ctx.token = token
            code, obj = fn(ctx)
            if isinstance(obj, Raw):
                self._send(code, obj.data, obj.ctype)
            else:
                self.send_json(code, obj)
            return True
        return False

    def auth_user(self):
        auth = self.headers.get("Authorization", "")
        if auth.startswith("Bearer "):
            return parse_token(auth[7:].strip())
        return None

    def _drop_unread_body(self):
        """请求体尚未读取时关闭连接: 残留字节会被 keep-alive 误当成下一个请求"""
        if self._request_length:
            self.close_connection = True

    def dispatch(self):
        try:
            parsed = urllib.parse.urlsplit(self.path)
            query = urllib.parse.parse_qs(parsed.query, max_num_fields=64)
        except ValueError as e:
            self._drop_unread_body()
            raise ApiError("请求地址非法") from e
        if parsed.scheme or parsed.netloc:
            self._drop_unread_body()
            raise ApiError("请求地址非法")
        raw_path = parsed.path
        path = urllib.parse.unquote(raw_path)  # agent/订阅/静态路径使用解码后的 path
        query = {k: v[0] for k, v in query.items()}

        # agent 通道 (与面板同端口): /agent/*
        if path.startswith("/agent/"):
            self._private_response = True
            if self.handle_agent(path, query):
                return

        # 订阅 (路径可通过设置 sub_path 自定义)
        s = sbtool.get_settings(BASE)
        sub_path = re.escape(s.get("sub_path") or "sub")
        m = re.fullmatch(r"/%s/([A-Za-z0-9_\-]+)" % sub_path, path)
        if m:
            self._private_response = True
            if self.command not in ("GET", "HEAD") or not sub_ua_allowed(self.headers, s["sub_user_agents"]):
                self._drop_unread_body()
                self.send_text(404, "")
                return
            self.sub_query = query
            handle_sub(self, m.group(1), s)
            return

        # API
        if path.startswith("/api/"):
            for method, pattern, fn, role in ROUTES:
                if method != self.command:
                    continue
                m = re.fullmatch(pattern, raw_path)
                if not m:
                    continue
                user = None
                if role is not None:
                    try:
                        user = self.auth_user()
                        if not user:
                            raise ApiError("未登录或会话已过期", 401)
                        if role != "any":
                            check_session(user, role)
                    except ApiError:
                        self._drop_unread_body()  # body 未读, 断开防残留字节破坏 keep-alive
                        raise
                # 认证通过后再读 body (公开接口给小额度), 防未认证资源消耗
                body = {}
                if self.command in ("POST", "PUT", "DELETE"):
                    body = self.read_body(64 * 1024 if role is None else 4 * 1024 * 1024)
                ctx = Ctx(self, body, query, user, DecodedMatch(m))
                code, obj = fn(ctx)
                self.send_json(code, obj)
                return
            self._drop_unread_body()
            raise ApiError("接口不存在", 404)

        # 静态文件 + SPA
        if self.command == "GET":
            self.serve_static(path)
            return
        self._drop_unread_body()
        raise ApiError("Not Found", 404)

    def serve_static(self, path):
        if path == "/":
            path = "/index.html"
        rel = os.path.normpath(path).lstrip("/")
        root = os.path.realpath(WEB_DIST)
        index = os.path.realpath(os.path.join(root, "index.html"))
        # realpath 避免 web/dist 内的符号链接间接暴露面板数据。
        fp = os.path.realpath(os.path.join(root, rel)) if "\0" not in rel else index
        if not fp.startswith(root + os.sep) or not os.path.isfile(fp):
            fp = index
        if not fp.startswith(root + os.sep) or not os.path.isfile(fp):
            self.send_text(503, "前端未构建: 请先 cd web && npm run build")
            return
        ctype = mimetypes.guess_type(fp)[0] or "application/octet-stream"
        if fp.endswith(".js"):
            ctype = "application/javascript"
        with open(fp, "rb") as f:
            data = f.read()
        headers = {}
        if "/assets/" in fp:
            headers["Cache-Control"] = "public, max-age=31536000, immutable"
        self._send(200, data, ctype, headers)

    def _handle(self):
        self._private_response = self._subscription_response = False
        try:
            self._request_length = self.request_length()
            self.dispatch()
        except ApiError as e:
            self.send_json(e.code, {"error": str(e)})
        except BrokenPipeError:
            pass
        except Exception:  # noqa: BLE001
            import traceback
            traceback.print_exc()
            try:
                self.send_json(500, {"error": "服务器内部错误"})
            except Exception:
                pass

    do_GET = _handle
    do_HEAD = _handle
    do_POST = _handle
    do_PUT = _handle
    do_DELETE = _handle


class LimitedHTTPServer(ThreadingHTTPServer):
    """带并发连接上限: 超限时立即回 503 并关闭, 防未认证连接泛洪耗尽线程/内存"""
    daemon_threads = True
    max_conns = 256
    request_queue_size = 128  # 监听 backlog (默认 5, 瞬时并发连接会被内核直接拒绝)

    def __init__(self, *args, **kwargs):
        self._conns = 0
        self._conn_lock = threading.Lock()
        super().__init__(*args, **kwargs)

    def process_request(self, request, client_address):
        with self._conn_lock:
            over = self._conns >= self.max_conns
            if not over:
                self._conns += 1
        if over:
            try:
                request.sendall(b"HTTP/1.1 503 Service Unavailable\r\n"
                                b"Content-Length: 0\r\nConnection: close\r\n\r\n")
            except OSError:
                pass
            self.shutdown_request(request)
            return
        try:
            super().process_request(request, client_address)
        except BaseException:
            with self._conn_lock:
                self._conns -= 1
            raise

    def process_request_thread(self, request, client_address):
        try:
            super().process_request_thread(request, client_address)
        finally:
            with self._conn_lock:
                self._conns -= 1


class V6Server(LimitedHTTPServer):
    address_family = __import__("socket").AF_INET6

    def server_bind(self):
        import socket
        try:
            self.socket.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 0)
        except OSError:
            pass
        super().server_bind()


# ------------------------------------------------------------------ agent HTTPS 服务

AGENT_ROUTES_PUBLIC = [  # 无需认证 (内容公开且静态)
    ("GET", r"/agent/install\.sh", h_agent_install),
    ("GET", r"/agent/faketls\.sh", h_agent_faketls),
    ("GET", r"/agent/ca\.pem", h_agent_ca),
]

AGENT_ROUTES_INSTALL = [  # Bearer 一次性安装令牌认证 (仅激活兑换)
    ("POST", r"/agent/activate", h_agent_activate),
]

AGENT_ROUTES = [  # Bearer 节点 token 认证
    ("GET", r"/agent/config", h_agent_config),
    ("GET", r"/agent/node-meta", h_agent_node_meta),
    ("GET", r"/agent/ruleset/(.{1,256})", h_agent_ruleset),
    ("GET", r"/agent/binary/(amd64|arm64)", h_agent_binary),
    ("GET", r"/agent/agent\.py", h_agent_agentpy),
    ("POST", r"/agent/report", h_agent_report),
    ("POST", r"/agent/connection-results", h_agent_connection_results),
    ("POST", r"/agent/access", h_agent_access),
]


def _janitor():
    """每分钟维护用户状态 (到期/超额/按月重置), 触发节点配置更新"""
    while True:
        time.sleep(60)
        try:
            with PROC_LOCK:
                now = time.time()
                ttl = presence_ttl(sbtool.get_settings(BASE))
                for sid, (at, _) in list(_LIVE_USERS.items()):
                    if not 0 <= now - at < ttl:
                        del _LIVE_USERS[sid]
                for sid in list(_CONNECTION_JOBS):
                    _connection_jobs(sid, now)
                sbtool.sync_user_states(BASE, users_lock=PROC_LOCK)
        except Exception:
            pass
        try:
            settings = sbtool.get_settings(BASE)
            access_logs.prune(BASE, access_log_cutoff(settings, int(time.time() * 1000)))
        except (OSError, RuntimeError, sqlite3.Error):
            pass


def main():
    global BASE
    import argparse
    ap = argparse.ArgumentParser(prog="server.py", description="ksing-ui 面板服务")
    ap.add_argument("--dir", help="数据目录 (默认 ./sbdata 或 SBTOOL_DIR)")
    ap.add_argument("--port", type=int, help="面板端口 (默认取设置 panel_port=8080)")
    ap.add_argument("--listen", help="监听地址 (默认取设置 panel_listen=::)")
    args = ap.parse_args()
    if args.dir:
        BASE = os.path.abspath(args.dir)
    os.makedirs(BASE, exist_ok=True)
    s = sbtool.get_settings(BASE)
    listen = args.listen or s.get("panel_listen") or "::"
    port = args.port or int(s.get("panel_port") or 8080)
    get_secret()
    if ":" in listen:
        srv = V6Server((listen, port), Handler)
    else:
        srv = LimitedHTTPServer((listen, port), Handler)
    telegram_reports.prepare_daily_tracking(BASE)
    threading.Thread(target=_janitor, daemon=True).start()
    threading.Thread(target=telegram_reports.run, args=(BASE,), name="telegram-reports", daemon=True).start()
    threading.Thread(target=telegram_node_alerts.run, args=(BASE,), name="telegram-node-alerts", daemon=True).start()
    print("%s v%s 面板已启动: http://[%s]:%d (数据目录 %s)" % (PANEL_NAME, PANEL_VERSION, listen, port, BASE))
    if not s.get("admin_pass_hash"):
        print("首次运行: 请打开面板页面设置管理员密码")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
