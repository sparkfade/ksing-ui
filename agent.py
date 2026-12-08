#!/usr/bin/env python3
# -*- coding: utf-8 -*-
"""
ksing-ui 节点 agent (纯 Python 标准库, 无需第三方依赖)

职责:
  1. 周期性从面板拉取本节点的 sing-box 配置 (hash 增量), sing-box check 校验后切换
  2. 同步规则集 .srs 文件 (sha256 校验)
  3. 读取本机用户流量计数器和当前连接，向面板上报记账增量及实时数据

配置: agent.json (install.sh 生成)
  {"panel": "https://1.2.3.4:9443", "sid": "...", "token": "...",
   "ca": "<面板CA路径>", "dir": "/etc/ksing", "bin": "/usr/local/bin/sing-box",
   "stats": "127.0.0.1:18899", "pull_interval": 30, "push_interval": 10}
"""

from collections import OrderedDict
from contextlib import closing
import hashlib
import ipaddress
from itertools import islice
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import tempfile
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

# 服务器常见 C/POSIX locale 会把 stdout 切成 latin-1, 中文日志会崩; 强制 UTF-8
for _f in (sys.stdout, sys.stderr):
    try:
        _f.reconfigure(encoding="utf-8", errors="replace")
    except Exception:  # noqa: BLE001
        pass

VERSION = "1.11.0"
MAX_AGENT_BYTES = 1024 * 1024
MAX_CLIENT_IPS = 16  # 每用户最多保留的不同来源
MAX_REPORT_CLIENT_IPS = 16000
MAX_LIVE_CONNECTIONS = 2048
MAX_USER_CONNECTIONS = 256
MAX_CLOSE_BATCH = 4
CONNECTION_ID = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

CFG_PATH = os.path.join(os.path.dirname(os.path.abspath(__file__)), "agent.json")
if not os.path.exists(CFG_PATH):
    CFG_PATH = "/etc/ksing/agent.json"

with open(CFG_PATH, "r", encoding="utf-8") as _f:
    _C = json.load(_f)

PANEL = _C["panel"].rstrip("/")
IS_HTTPS = PANEL.lower().startswith("https://")
if not IS_HTTPS:
    print("警告: 面板地址为明文 HTTP, agent 通信(含节点 token)不加密, 建议用 nginx 反代加 TLS", flush=True)
TOKEN = _C["token"]
DIR = _C.get("dir", "/etc/ksing")
BIN = _C.get("bin", "/usr/local/bin/sing-box")
CA = _C.get("ca", os.path.join(DIR, "panel-ca.pem"))
STATS = _C.get("stats", "127.0.0.1:18899")
PULL_INTERVAL = int(_C.get("pull_interval", 30))
PUSH_INTERVAL = int(_C.get("push_interval", 10))
_report_interval = PUSH_INTERVAL
STATE_PATH = os.path.join(DIR, "agent-state.json")
PENDING_PATH = os.path.join(DIR, "agent-pending.json")  # 未获面板确认的流量增量与目标累计值
BASELINE_PATH = os.path.join(DIR, "agent-baseline.json")  # 面板已确认的 core 累计计数器基线
RULESET_DIR = os.path.join(DIR, "rulesets")
HEALTH = {"ok_at": time.time()}  # 看门狗: 面板通信连续失败则退出让 systemd 重启
LAST_ERROR = [""]  # 最近一次错误, 随上报带给面板 (列表包一层便于跨线程改写)
REPORT_LOCK = threading.RLock()  # report 与重启前结算串行化, 防 pending 文件竞态
_LIVE_TRAFFIC_SAMPLE = None  # 实时速率基线独立于可能重试的账本批次，只保留在内存
_LIVE_CONNECTION_SAMPLE = None
_LIVE_CONNECTIONS_ENABLED = False
_ACCESS_CV = threading.Condition()
_ACCESS_POLICY = 0
_ACCESS_QUEUE = OrderedDict()
_ACCESS_SEEN = OrderedDict()
ACCESS_BUFFER = 4096
ACCESS_BATCH = 512


def log(msg):
    print("[%s] %s" % (time.strftime("%Y-%m-%d %H:%M:%S"), msg), flush=True)


# ------------------------------------------------------------------ 面板 HTTPS (CA 固定)

def make_ssl_ctx():
    if _C.get("ca") or (CA and os.path.exists(CA)):
        # 只信任面板这张自签证书, 等效于证书指纹锁定; 故不再校验主机名
        ctx = ssl.create_default_context(cafile=CA)
        ctx.check_hostname = False
        return ctx
    # 无面板 CA: 系统 CA + 主机名校验 (面板用正式证书, 如 nginx 反代)
    return ssl.create_default_context()


SSL_CTX = make_ssl_ctx()


class _NoRedirect(urllib.request.HTTPRedirectHandler):
    """禁止重定向: 避免节点凭据或公网 IP 查询被带往第三方"""

    def redirect_request(self, *args, **kwargs):
        return None


# ProxyHandler({}): 显式置空代理, 免疫节点环境里残留的 http_proxy/https_proxy 变量
_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}),
                                      _NoRedirect(),
                                      urllib.request.HTTPSHandler(context=SSL_CTX))
# 公网 IP 查询独立通道: 不使用面板 CA, 也不继承环境代理/重定向
_PUBLIC_OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}), _NoRedirect())


def api(method, path, body=None, timeout=30, max_bytes=None):
    data = json.dumps(body).encode("utf-8") if body is not None else None
    req = urllib.request.Request(PANEL + path, data=data, method=method, headers={
        "Authorization": "Bearer " + TOKEN,
        "User-Agent": "ksing-agent/" + VERSION,
        "Content-Type": "application/json",
    })
    try:
        with _OPENER.open(req, timeout=timeout) as r:
            out = r.read(max_bytes + 1) if max_bytes is not None else r.read()
            if max_bytes is not None and len(out) > max_bytes:
                raise ValueError("下载内容超出大小限制")
    except urllib.error.HTTPError as e:
        e.close()
        if e.code == 401:
            log("!! 节点 token 已失效(401): 请在面板对本节点执行「重新部署」获取新安装命令")
        elif e.code == 403:
            log("!! 节点已被面板禁用(403), 请在面板检查节点状态")
        raise
    if path != "/agent/access":
        HEALTH["ok_at"] = time.time()  # 日志通道不替代配置/流量通信的看门狗
    return out


def api_json(method, path, body=None, timeout=30):
    return json.loads(api(method, path, body, timeout).decode("utf-8"))


# ------------------------------------------------------------------ 最小 HTTP/2 + gRPC 客户端
# 用于本机 StatsService 和连接事件流:
# HPACK 全部使用 "不索引字面量" 编码; 响应只取 DATA 帧, 忽略头部帧内容

class H2Error(Exception):
    pass


def _read_exact(sock, n):
    buf = b""
    while len(buf) < n:
        chunk = sock.recv(n - len(buf))
        if not chunk:
            raise H2Error("连接被关闭")
        buf += chunk
    return buf


def _frame(typ, flags, sid, payload):
    return len(payload).to_bytes(3, "big") + bytes([typ, flags]) + sid.to_bytes(4, "big") + payload


def _hpack_str(s):
    b = s.encode("utf-8")
    return bytes([len(b)]) + b  # 不使用 Huffman (最高位 0), 长度均 < 128


def _headers_block(headers):
    out = b""
    for k, v in headers:
        out += b"\x00" + _hpack_str(k) + _hpack_str(v)  # literal header field without indexing
    return out


def _grpc_data(host, port, method_path, req_body, timeout=15, secret=None):
    sock = socket.create_connection((host, port), timeout=timeout)
    try:
        sock.settimeout(timeout)
        sock.sendall(b"PRI * HTTP/2.0\r\n\r\nSM\r\n\r\n")
        # SETTINGS: 把流级初始窗口提到最大, 避免统计量大时漏发 WINDOW_UPDATE 卡死
        sock.sendall(_frame(0x4, 0, 0, (0x4).to_bytes(2, "big") + (16777215).to_bytes(4, "big")))
        sock.sendall(_frame(0x8, 0, 0, (16777215).to_bytes(4, "big")))  # 连接级窗口
        headers = [
            (":method", "POST"), (":scheme", "http"), (":path", method_path),
            (":authority", "%s:%d" % (host, port)),
            ("content-type", "application/grpc"), ("te", "trailers"),
        ]
        if secret:
            headers.append(("authorization", "Bearer " + secret))
        sock.sendall(_frame(0x1, 0x4, 1, _headers_block(headers)))  # HEADERS + END_HEADERS
        msg = b"\x00" + len(req_body).to_bytes(4, "big") + req_body  # gRPC 帧: 压缩标志+长度+消息
        sock.sendall(_frame(0x0, 0x1, 1, msg))  # DATA + END_STREAM
        while True:
            hdr = _read_exact(sock, 9)
            ln = int.from_bytes(hdr[0:3], "big")
            if ln > 16 * 1024 * 1024:
                raise H2Error("帧过长")
            typ, flags = hdr[3], hdr[4]
            payload = _read_exact(sock, ln) if ln else b""
            if typ == 0x4:  # SETTINGS
                if not flags & 0x1:
                    sock.sendall(_frame(0x4, 0x1, 0, b""))  # ACK
            elif typ == 0x6 and not flags & 0x1:  # PING
                sock.sendall(_frame(0x6, 0x1, 0, payload))
            elif typ == 0x0:  # DATA
                if secret and ln:
                    increment = ln.to_bytes(4, "big")
                    sock.sendall(_frame(0x8, 0, 0, increment) + _frame(0x8, 0, 1, increment))
                if payload:
                    yield payload
                if flags & 0x1:
                    break
            elif typ == 0x1:  # HEADERS (grpc trailers)
                if flags & 0x1:  # END_STREAM: 响应结束
                    break
            elif typ == 0x3:  # RST_STREAM
                raise H2Error("stream reset: %s" % payload.hex())
            elif typ == 0x7:  # GOAWAY
                raise H2Error("goaway")
    finally:
        sock.close()


def grpc_call(host, port, method_path, req_body, timeout=15):
    data = bytearray()
    with closing(_grpc_data(host, port, method_path, req_body, timeout)) as chunks:
        for payload in chunks:
            data.extend(payload)
            if len(data) > 32 * 1024 * 1024:
                raise H2Error("响应过大")
    return bytes(data)


# ------------------------------------------------------------------ 最小 protobuf 编解码

def pb_varint(n):
    out = b""
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out += bytes([b | 0x80])
        else:
            return out + bytes([b])


def pb_read_varint(buf, i):
    n = 0
    shift = 0
    while True:
        b = buf[i]
        i += 1
        n |= (b & 0x7F) << shift
        if not b & 0x80:
            return n, i
        shift += 7


def pb_skip(buf, i, wt):
    if wt == 0:
        _, i = pb_read_varint(buf, i)
        return i
    if wt == 1:
        return i + 8
    if wt == 2:
        ln, i = pb_read_varint(buf, i)
        return i + ln
    if wt == 5:
        return i + 4
    raise ValueError("未知 wire type %d" % wt)


def encode_query_stats_request(pattern, reset):
    out = b""
    if pattern:
        p = pattern.encode("utf-8")
        out += b"\x0a" + pb_varint(len(p)) + p  # field 1 (string)
    if reset:
        out += b"\x10\x01"  # field 2 (bool) = true
    return out


def decode_stat(buf):
    name, value, i = "", 0, 0
    while i < len(buf):
        key, i = pb_read_varint(buf, i)
        field, wt = key >> 3, key & 7
        if field == 1 and wt == 2:
            ln, i = pb_read_varint(buf, i)
            name = buf[i:i + ln].decode("utf-8", "replace")
            i += ln
        elif field == 2 and wt == 0:
            value, i = pb_read_varint(buf, i)
        else:
            i = pb_skip(buf, i, wt)
    return name, value


def decode_query_stats_response(msg):
    stats = {}
    i = 0
    while i < len(msg):
        key, i = pb_read_varint(msg, i)
        field, wt = key >> 3, key & 7
        if field == 1 and wt == 2:
            ln, i = pb_read_varint(msg, i)
            name, value = decode_stat(msg[i:i + ln])
            i += ln
            if name:
                stats[name] = value
        else:
            i = pb_skip(msg, i, wt)
    return stats


def query_traffic():
    """读取 core 累计计数器(不 reset), 返回 {user: [up, down]}。
    非破坏式读取消除了 reset 后到 pending 落盘前的丢账窗口。"""
    host, port = STATS.rsplit(":", 1)
    data = grpc_call(host, int(port),
                     "/v2ray.core.app.stats.command.StatsService/QueryStats",
                     encode_query_stats_request("", False))
    if len(data) < 5 or data[0] != 0:
        raise H2Error("gRPC 响应为空或被压缩")
    ln = int.from_bytes(data[1:5], "big")
    if ln != len(data) - 5:
        raise H2Error("gRPC 统计响应长度不匹配")
    stats = decode_query_stats_response(data[5:])
    out = {}
    for name, value in stats.items():
        m = re.fullmatch(r"user>>>(.+)>>>traffic>>>(uplink|downlink)", name)
        if not m or value <= 0:
            continue
        pair = out.setdefault(m.group(1), [0, 0])
        pair[0 if m.group(2) == "uplink" else 1] += value
    return out


# ------------------------------------------------------------------ 状态与配置应用

def load_state():
    try:
        with open(STATE_PATH, "r", encoding="utf-8") as f:
            return json.load(f)
    except (OSError, ValueError):
        return {}


def _atomic_json(path, obj, mode=0o600):
    """持久化 JSON: 临时文件落盘 + fsync, 再原子替换并同步目录。"""
    d = os.path.dirname(path) or "."
    os.makedirs(d, exist_ok=True)
    fd, tmp = tempfile.mkstemp(prefix="." + os.path.basename(path) + ".",
                               suffix=".tmp", dir=d)
    replaced = False
    try:
        os.fchmod(fd, mode)
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            fd = -1
            json.dump(obj, f, ensure_ascii=False)
            f.flush()
            os.fsync(f.fileno())
        os.replace(tmp, path)
        replaced = True
    finally:
        if fd >= 0:
            try:
                os.close(fd)
            except OSError:
                pass
        if not replaced:
            try:
                os.remove(tmp)
            except OSError:
                pass
    try:
        dfd = os.open(d, os.O_DIRECTORY)
        try:
            os.fsync(dfd)
        finally:
            os.close(dfd)
    except (OSError, AttributeError):
        pass


def save_state(state):
    _atomic_json(STATE_PATH, state)


def load_pending():
    try:
        with open(PENDING_PATH, "r", encoding="utf-8") as f:
            p = json.load(f)
        if isinstance(p.get("id"), str) and p["id"] and \
                isinstance(p.get("stats"), dict) and p["stats"]:
            return p
        return None
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise RuntimeError("pending 文件损坏或不可读: %s" % e) from e


def save_pending(p):
    _atomic_json(PENDING_PATH, p)


def clear_pending():
    """清除已确认 pending; 删除失败时写入忽略标记, 避免永久重试旧报告。"""
    try:
        os.remove(PENDING_PATH)
        return True
    except FileNotFoundError:
        return True
    except OSError:
        try:
            save_pending({"id": "", "stats": {}, "target": None})
            return True
        except OSError:
            return False


def load_baseline():
    try:
        with open(BASELINE_PATH, "r", encoding="utf-8") as f:
            data = json.load(f)
        if not isinstance(data, dict):
            return None
        if isinstance(data.get("counters"), dict):
            return {"epoch": str(data.get("epoch") or ""), "counters": data["counters"],
                    "traffic_epoch": data.get("traffic_epoch", "")}
        # 兼容旧版纯计数器基线
        return {"epoch": "", "counters": data}
    except FileNotFoundError:
        return None
    except (OSError, ValueError) as e:
        raise RuntimeError("baseline 文件损坏或不可读: %s" % e) from e


def save_baseline(counters, epoch="", traffic_epoch=""):
    _atomic_json(BASELINE_PATH, {"epoch": epoch or "", "counters": counters, "traffic_epoch": traffic_epoch})


def traffic_delta(baseline, current, epoch_changed=False):
    """累计值差分。

    core 重启后计数器从零开始；若新核心在下次查询前已超过旧基线，单纯比较
    数值大小会少计。调用方通过进程启动代际显式告知重启，此时当前值全部计入。
    """
    delta = {}
    for name, pair in current.items():
        if epoch_changed:
            up, down = pair[0], pair[1]
            if up > 0 or down > 0:
                delta[name] = [up, down]
            continue
        old = baseline.get(name, [0, 0])
        up = pair[0] if pair[0] < old[0] else pair[0] - old[0]
        down = pair[1] if pair[1] < old[1] else pair[1] - old[1]
        if up > 0 or down > 0:
            delta[name] = [up, down]
    return delta


def singbox_process_epoch():
    """当前 sing-box 进程代际: boot_id + /proc 启动时间。

    用于识别计数器是否已随核心重启归零。取不到时返回空串，退回旧的数值比较。
    """
    pid = 0
    if have_systemd_unit():
        try:
            r = subprocess.run(["systemctl", "show", "-p", "MainPID", "--value", svc_name()],
                               capture_output=True, text=True, timeout=5)
            pid = int((r.stdout or "").strip() or 0)
        except (OSError, ValueError, KeyError, TypeError, subprocess.SubprocessError):
            pid = 0
    if not pid:
        try:
            with open(os.path.join(DIR, "sing-box.pid"), "r", encoding="utf-8") as f:
                pid = int(f.read().strip())
        except (OSError, ValueError):
            return ""
    try:
        os.kill(pid, 0)
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            cmdline = f.read()
        if b"sing-box" not in cmdline and b"k-sing" not in cmdline:
            return ""
        with open("/proc/sys/kernel/random/boot_id", "r", encoding="ascii") as f:
            boot_id = f.read().strip()
        with open("/proc/%d/stat" % pid, "r", encoding="ascii") as f:
            stat = f.read()
        rest = stat.rsplit(")", 1)[1].split()
        started = rest[19]  # /proc/<pid>/stat 第 22 字段 starttime
        return "%s:%s" % (boot_id, started)
    except (OSError, ValueError, IndexError):
        return ""


def sync_rulesets(metas):
    os.makedirs(RULESET_DIR, exist_ok=True)
    for m in metas:
        fname = os.path.basename(m["file"])  # 防路径穿越
        fp = os.path.join(RULESET_DIR, fname)
        try:
            with open(fp, "rb") as f:
                if hashlib.sha256(f.read()).hexdigest() == m["sha256"]:
                    continue
        except OSError:
            pass
        data = api("GET", "/agent/ruleset/" + urllib.parse.quote(m["tag"], safe=""), timeout=120)
        if hashlib.sha256(data).hexdigest() != m["sha256"]:
            raise RuntimeError("规则集 %s 校验和不匹配" % m["tag"])
        tmp = fp + ".tmp"
        with open(tmp, "wb") as f:
            f.write(data)
        os.replace(tmp, fp)
        log("规则集已同步: %s (%d 字节)" % (m["tag"], len(data)))


def svc_name():
    """我们的 systemd 服务名: 新版 k-sing; 兼容旧部署(我们装的 sing-box.service, 含 ksing 标记)"""
    for base in ("/etc/systemd/system", "/usr/lib/systemd/system", "/lib/systemd/system"):
        if os.path.exists(os.path.join(base, "k-sing.service")):
            return "k-sing"
    p = "/etc/systemd/system/sing-box.service"
    if os.path.exists(p):
        try:
            if "ksing" in open(p, encoding="utf-8", errors="ignore").read():
                return "sing-box"
        except OSError:
            pass
    return ""


def have_systemd_unit():
    return (os.path.isdir("/run/systemd/system") and shutil.which("systemctl")
            and bool(svc_name()))


_RESTARTS = []  # 崩溃循环检测: 记录最近的拉起时间


def recent_core_log():
    """取 sing-box 最近几行日志, 用于把崩溃原因透出到面板"""
    if have_systemd_unit():
        try:
            r = subprocess.run(["journalctl", "-u", svc_name(), "-n", "8", "--no-pager"],
                               capture_output=True, text=True, timeout=10)
            lines = [l.strip() for l in (r.stdout or "").splitlines() if l.strip()]
            if lines:
                return " | ".join(lines[-3:])[:250]
        except Exception:  # noqa: BLE001
            pass
    try:
        with open(os.path.join(DIR, "sing-box.log"), "rb") as f:
            f.seek(0, 2)
            f.seek(max(0, f.tell() - 4096))
            data = f.read().decode("utf-8", "replace")
        lines = [l.strip() for l in data.splitlines() if l.strip()]
        return " | ".join(lines[-3:])[:250]
    except OSError:
        return ""


def wait_stats_ready(timeout=12):
    """等 sing-box 的统计端口就绪 (重启后立刻查询必然 connection refused)"""
    host, port = STATS.rsplit(":", 1)
    deadline = time.time() + timeout
    while time.time() < deadline:
        try:
            with socket.create_connection((host, int(port)), timeout=2):
                return True
        except OSError:
            time.sleep(0.6)
    return False


def restart_singbox(relaunch=False):
    if relaunch:
        # 只有「存活检查发现没运行」的拉起才算崩溃迹象; 配置更新的正常重启不算
        _RESTARTS.append(time.time())
        del _RESTARTS[:-10]
        recent = [t for t in _RESTARTS if time.time() - t < 120]
        if len(recent) >= 3:
            tail = recent_core_log()
            LAST_ERROR[0] = ("sing-box 反复重启, 疑似配置或端口问题" +
                             (": " + tail if tail else ""))[:300]
    svc = svc_name()
    if have_systemd_unit():
        r = subprocess.run(["systemctl", "restart", svc], capture_output=True, text=True,
                           timeout=30)
        if r.returncode == 0:
            return
        log("systemctl restart %s 失败(%s), 改用直接进程管理" % (svc, (r.stderr or r.stdout).strip()[:200]))
    # 无 systemd 单元 (容器/调试): 直接管理进程
    pidfile = os.path.join(DIR, "sing-box.pid")
    try:
        with open(pidfile) as f:
            old = int(f.read().strip())
        os.kill(old, 15)
        time.sleep(0.5)
    except (OSError, ValueError):
        pass
    lf = open(os.path.join(DIR, "sing-box.log"), "ab", buffering=0)
    p = subprocess.Popen([BIN, "run", "-c", os.path.join(DIR, "config.json")],
                         stdout=lf, stderr=subprocess.STDOUT, start_new_session=True)
    with open(pidfile, "w") as f:
        f.write(str(p.pid))


def ensure_cert_files(cfg):
    """配置引用本地证书文件但文件缺失时(如面板切换了证书模式), 用目标域名证书脚本补生成。"""
    error = None
    try:
        _ensure_cert_files(cfg)
    except Exception as e:  # noqa: BLE001
        error = str(e)
        try:
            with open(os.path.join(DIR, "faketls.json"), "w", encoding="utf-8") as f:
                json.dump({"status": "failed", "error": error[:500]}, f)
            os.chmod(os.path.join(DIR, "faketls.json"), 0o600)
        except OSError:
            pass
        raise RuntimeError(error)


def _ensure_cert_files(cfg):
    try:
        tls = cfg["inbounds"][0]["tls"]
        cert, key = tls["certificate_path"], tls["key_path"]
    except (KeyError, IndexError, TypeError):
        return
    if os.path.isfile(cert) and os.path.isfile(key):
        return
    meta = api_json("GET", "/agent/node-meta")
    mode = meta.get("cert_mode", "unsafe")
    if mode == "selfip":
        domain = meta.get("self_cert_domain") or ""
        if not re.fullmatch(r"[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?(\.[A-Za-z0-9]([A-Za-z0-9-]*[A-Za-z0-9])?)+", domain):
            raise RuntimeError("自签证书缺少有效的目标域名，请先在面板填写")
        script = os.path.join(DIR, "faketls.sh")
        if not os.path.isfile(script):
            data = api("GET", "/agent/faketls.sh", max_bytes=1024 * 1024)
            fd, tmp = tempfile.mkstemp(prefix=".faketls-", suffix=".sh", dir=DIR)
            try:
                with os.fdopen(fd, "wb") as f:
                    f.write(data)
                os.chmod(tmp, 0o700)
                os.replace(tmp, script)
            finally:
                if os.path.exists(tmp):
                    os.unlink(tmp)
        r = subprocess.run(["bash", script, domain, DIR], capture_output=True, text=True, timeout=90)
        if r.returncode != 0:
            raise RuntimeError("生成自签证书失败: %s" % (r.stderr or r.stdout).strip()[-300:])
        log("已用目标域名 %s 生成节点证书" % domain)
        return
    sni = meta.get("sni") or "anytls.example.com"
    cmd = ["openssl", "req", "-x509", "-newkey", "ec", "-pkeyopt", "ec_paramgen_curve:P-256",
           "-nodes", "-days", "3650", "-subj", "/CN=%s" % sni,
           "-keyout", key, "-out", cert]
    r = subprocess.run(cmd, capture_output=True, text=True, timeout=60)
    if r.returncode != 0:
        raise RuntimeError("生成自签证书失败: %s" % (r.stderr or "").strip()[:200])
    os.chmod(key, 0o600)
    log("已补生成节点证书 (mode=%s, CN=%s)" % (mode, sni))


_PUBLIC_ENDPOINTS = {
    "ipv4": ("https://ipv4.icanhazip.com", "https://api.ipify.org"),
    "ipv6": ("https://ipv6.icanhazip.com", "https://api6.ipify.org"),
}


def query_public_ips(families=("ipv4", "ipv6")):
    """分别探测公网 IPv4/IPv6; 仅接受全球单播地址, 不走代理/重定向"""
    out = {"ipv4": "", "ipv6": ""}
    for family in families:
        urls = _PUBLIC_ENDPOINTS[family]
        for url in urls:
            try:
                req = urllib.request.Request(url, headers={"User-Agent": "curl/8"})
                with _PUBLIC_OPENER.open(req, timeout=10) as r:
                    ip = r.read(256).decode("ascii", "ignore").strip()
                addr = ipaddress.ip_address(ip)
                if addr.is_global and (addr.version == 4) == (family == "ipv4"):
                    out[family] = str(addr)
                    break
            except (OSError, ValueError, urllib.error.URLError):
                continue
    return out


def query_public_ip():
    return query_public_ips()["ipv4"]

_PUBLIC_IPS = {"value": {"ipv4": "", "ipv6": ""},
               "at": {"ipv4": 0.0, "ipv6": 0.0},
               "ok": {"ipv4": False, "ipv6": False}}
PUBLIC_IP_TTL = 6 * 3600     # 成功值有效期
PUBLIC_IP_RETRY = 60         # 失败族重试间隔 (不再被另一族的 6 小时 TTL 拖住)


def cached_public_ips():
    """低频获取公网 IPv4/IPv6; 分族独立计时, 失败时保留上次成功值避免链接抖动"""
    now = time.time()
    cur = _PUBLIC_IPS["value"]
    due = []
    for family in ("ipv4", "ipv6"):
        age = now - _PUBLIC_IPS["at"][family]
        ttl = PUBLIC_IP_TTL if _PUBLIC_IPS["ok"][family] else PUBLIC_IP_RETRY
        if not _PUBLIC_IPS["at"][family] or age >= ttl:
            due.append(family)
    if due:
        got = query_public_ips(tuple(due))
        for family in due:
            _PUBLIC_IPS["at"][family] = now
            if got[family]:
                cur[family] = got[family]
                _PUBLIC_IPS["ok"][family] = True
            else:
                _PUBLIC_IPS["ok"][family] = False
    return dict(cur)


def cached_public_ip():
    ips = cached_public_ips()
    return ips["ipv4"] or ips["ipv6"]


def install_agent_update(data, version):
    """先在节点当前 Python/配置下预检，再原子切换；exec 失败恢复旧脚本。"""
    me = os.path.abspath(__file__)
    folder = os.path.dirname(me)
    fd, tmp = tempfile.mkstemp(dir=folder, prefix=".agent-update-", suffix=".py")
    try:
        with os.fdopen(fd, "wb") as f:
            os.fchmod(f.fileno(), 0o700)
            f.write(data)
            f.flush()
            os.fsync(f.fileno())
        # 仅在 HTTPS 及摘要已验证后执行。非 __main__ 导入，不启动服务、不获取实例锁。
        check = subprocess.run([sys.executable, "-I", "-B", "-c",
                                "import runpy,sys; m=runpy.run_path(sys.argv[1]); "
                                "sys.exit(not (m.get('VERSION') == sys.argv[2] and callable(m.get('main'))))",
                                tmp, version], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=15)
        if check.returncode != 0:
            raise ValueError("Agent 预检失败（版本、语法或运行环境不匹配）")
        with REPORT_LOCK:  # 等待正在进行的流量上报完成，不打断 pending/基线提交
            os.link(me, tmp + ".bak")
            os.replace(tmp + ".bak", me + ".previous")
            os.replace(tmp, me)
            try:
                log("Agent 已校验，切换到 v%s" % version)
                os.execv(sys.executable, [sys.executable, me] + sys.argv[1:])
            except OSError:
                os.replace(me + ".previous", me)
                raise
    finally:
        for path in (tmp, tmp + ".bak"):
            try:
                os.unlink(path)
            except FileNotFoundError:
                pass


AGENT_UPDATE_ERROR = ""
_UPDATE_RETRY = ("", 0.0)


def self_update(resp):
    """跟随已认证 HTTPS 面板发布，只前进版本，不接受清单指定的任意 URL。"""
    global AGENT_UPDATE_ERROR, _UPDATE_RETRY
    version = resp.get("agent_target_version")
    digest = resp.get("agent_sha256")
    if not IS_HTTPS or version is None:
        AGENT_UPDATE_ERROR = ""
        return
    if (not isinstance(version, str) or not re.fullmatch(r"\d{1,6}\.\d{1,6}\.\d{1,6}", version)
            or not isinstance(digest, str) or not re.fullmatch(r"[0-9a-f]{64}", digest)):
        AGENT_UPDATE_ERROR = "Agent 更新信息格式错误"
        return
    if tuple(map(int, version.split("."))) <= tuple(map(int, VERSION.split("."))):
        AGENT_UPDATE_ERROR = ""
        return
    if _UPDATE_RETRY[0] == digest and time.monotonic() < _UPDATE_RETRY[1]:
        return
    try:
        data = api("GET", "/agent/agent.py?sha256=" + digest, max_bytes=MAX_AGENT_BYTES)
        if hashlib.sha256(data).hexdigest() != digest:
            raise ValueError("Agent 更新包 SHA-256 不匹配")
        install_agent_update(data, version)
    except Exception as e:  # noqa: BLE001
        _UPDATE_RETRY = (digest, time.monotonic() + 60)
        AGENT_UPDATE_ERROR = "v%s 更新失败：%s" % (version, str(e)[:120])
        log(AGENT_UPDATE_ERROR)


def apply_agent_settings(resp):
    global _report_interval, _LIVE_CONNECTIONS_ENABLED
    interval = resp.get("heartbeat_interval")
    if type(interval) is int and 5 <= interval <= 60:
        _report_interval = interval
    _LIVE_CONNECTIONS_ENABLED = IS_HTTPS and resp.get("live_connections") is True
    policy = resp.get("access_log_since")
    set_access_policy(policy if IS_HTTPS and type(policy) is int and policy > 0 else 0)


def pull_config(state, wait=0):
    cfg_path = os.path.join(DIR, "config.json")
    cur = state.get("hash", "") if os.path.isfile(cfg_path) else ""
    resp = api_json("GET", "/agent/config?hash=%s&wait=%d" % (cur, wait), timeout=wait + 45)
    self_update(resp)
    apply_agent_settings(resp)  # 独立于 core 配置；心跳调整不需要重启 sing-box
    if resp.get("unchanged"):
        return False
    sync_rulesets(resp.get("rulesets", []))
    ensure_cert_files(resp["config"])
    fd, tmp = tempfile.mkstemp(prefix=".config-", suffix=".json", dir=DIR)  # 从创建起即 0600
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as f:
            json.dump(resp["config"], f, ensure_ascii=False, indent=2)
        try:
            r = subprocess.run([BIN, "check", "-c", tmp], capture_output=True, text=True, timeout=60)
        except subprocess.TimeoutExpired:
            r = subprocess.CompletedProcess([], 1, "", "sing-box check 超时 (60s)")
        if r.returncode != 0:
            LAST_ERROR[0] = "配置校验失败: %s" % (r.stdout + r.stderr).strip()[-240:]
            log(LAST_ERROR[0])
            return None
        with REPORT_LOCK:
            if not flush_traffic_before_restart(state):
                if singbox_running():
                    LAST_ERROR[0] = "核心仍在运行但无法读取流量统计，暂缓应用新配置以保护流量"
                    log(LAST_ERROR[0])
                    return None
                log("核心未运行，继续应用已校验的配置")
            os.replace(tmp, cfg_path)
            restart_singbox()
            state["hash"] = resp["hash"]
            save_state(state)
            wait_stats_ready()  # 避免上报线程读到核心切换中途的计数器
    finally:
        try:
            os.unlink(tmp)
        except FileNotFoundError:
            pass
    log("配置已更新并重启 sing-box, hash=%s" % resp["hash"][:12])
    return True


def singbox_running():
    if have_systemd_unit():
        try:
            r = subprocess.run(["systemctl", "is-active", svc_name()],
                               capture_output=True, text=True, timeout=15)
            if r.stdout.strip() == "active":
                return True
        except Exception:  # noqa: BLE001
            pass
    # pidfile 兜底: 无 systemd, 或 restart 时 systemctl 失败后直管的进程
    pidfile = os.path.join(DIR, "sing-box.pid")
    try:
        with open(pidfile) as f:
            pid = int(f.read().strip())
        with open("/proc/%d/cmdline" % pid, "rb") as f:
            cmd = f.read()
        # 只能读一次: 二次 f.read() 必为空, 会让 k-sing 回退检测永远失败 (误判未运行→反复重启)
        if b"sing-box" not in cmd and b"k-sing" not in cmd:
            return False
        os.kill(pid, 0)
        return True
    except (OSError, ValueError):
        return False


def cert_info():
    """采集节点证书状态和自签证书生成结果；DNS 与 pin 从生成脚本的结果文件读取。"""
    import glob
    candidates = glob.glob(os.path.join(DIR, "acme", "certificates", "*", "*", "*.crt"))  # certmagic 现行布局
    candidates += glob.glob(os.path.join(DIR, "acme", "*", "sites", "*", "*.crt"))        # 旧版布局
    candidates.append(os.path.join(DIR, "cert.pem"))
    best = None
    for fp in candidates:
        if not os.path.isfile(fp):
            continue
        try:
            r = subprocess.run(["openssl", "x509", "-enddate", "-issuer", "-noout", "-in", fp],
                               capture_output=True, text=True, timeout=10)
            if r.returncode != 0:
                continue
            m = re.search(r"notAfter=(.+)", r.stdout)
            if not m:
                continue
            import calendar
            exp = calendar.timegm(time.strptime(m.group(1).strip(), "%b %d %H:%M:%S %Y %Z"))
            issuer = ""
            mi = re.search(r"issuer=.+", r.stdout)
            if mi:
                issuer = mi.group(0)[7:].strip()[:128]
            if not best or exp > best["not_after"]:
                best = {"not_after": exp, "issuer": issuer}
        except Exception:  # noqa: BLE001
            continue
    self_cert = None
    try:
        with open(os.path.join(DIR, "faketls.json"), encoding="utf-8") as f:
            info = json.load(f)
        if isinstance(info, dict) and info.get("status") == "failed" and info.get("error"):
            self_cert = {"status": "failed", "error": str(info["error"])[:500]}
        elif isinstance(info, dict) and re.fullmatch(r"[A-Za-z0-9+/]{43}=", info.get("spki_pin") or ""):
            fetched_serial = info.get("fetched_serial") or ""
            fetched_sans = info.get("fetched_sans") if isinstance(info.get("fetched_sans"), list) else []
            self_cert = {"status": "ready", "domain": info.get("domain") or "",
                         "dns": info.get("dns") if isinstance(info.get("dns"), list) else [],
                         "spki_pin": info["spki_pin"],
                         "fetched_serial": fetched_serial if re.fullmatch(r"[0-9A-Fa-f]{1,128}", fetched_serial) else "",
                         "fetched_sans": [s for s in fetched_sans[:128] if isinstance(s, str)
                                         and re.fullmatch(r"[A-Za-z0-9.*_-]{1,253}", s)]}
    except FileNotFoundError:
        pass
    except (OSError, ValueError):
        self_cert = {"status": "failed", "error": "faketls.json 损坏或不可读"}
    return {"cert": best, "self_cert": self_cert} if self_cert is not None else best


def flush_traffic_before_restart(state):
    """配置切换前把未结算增量持久化为 pending，避免核心重启丢计。

    若已有 pending，先尝试向面板确认它；确认后才抓取下一段增量，避免两个批次
    混在一起导致重试双计。最终快照只写本地文件，不等待 HTTP 回包，因此从查询
    到停止核心之间的丢计窗口尽量小。
    """
    with REPORT_LOCK:
        if load_pending():
            try:
                _report(state)  # 仅重试已有 pending；不在这里生成新批次
            except Exception as e:  # noqa: BLE001
                log("重启前确认旧 pending 失败(已保留): %s" % e)
                return False
            if load_pending():
                log("旧 pending 尚未确认，暂不生成新快照")
                return False
        if not os.path.isfile(os.path.join(DIR, "config.json")) and not singbox_running():
            if load_baseline() is None:
                save_baseline({})  # 全新核心从零计数；无需跳过第一次真实流量
            return True
        try:
            current, epoch = _sample_traffic(required=True)
            snapshot = _build_traffic_snapshot(current, epoch)
            if snapshot:
                save_pending(snapshot)
            return True
        except Exception as e:  # noqa: BLE001
            log("重启前流量快照失败: %s" % e)
            return False


def report(state):
    with REPORT_LOCK:
        return _report(state, require_snapshot=False)


def _query_traffic_retry(required=False):
    last_error = None
    for attempt in (0, 1):
        try:
            return query_traffic()
        except OSError as e:
            # sing-box 刚重启时统计端口尚未就绪, 等 3 秒重试一次
            last_error = e
            if attempt == 0:
                time.sleep(3)
        except Exception as e:  # noqa: BLE001
            last_error = e
            break
    if required:
        raise RuntimeError("无法读取核心流量计数器: %s" % last_error)
    log("流量查询失败(sing-box 可能未运行): %s" % last_error)
    return None


def _sample_traffic(required=False):
    """读取计数器并返回与其对应的核心代际；采样期间核心重启则重试一次。"""
    for _ in (0, 1):
        epoch_before = singbox_process_epoch()
        current = _query_traffic_retry(required=required)
        if current is None:
            return None, ""
        epoch_after = singbox_process_epoch()
        if not epoch_before or not epoch_after or epoch_before == epoch_after:
            return current, epoch_after or epoch_before
    if required:
        raise RuntimeError("采样期间 sing-box 进程发生重启")
    return None, ""


def _build_traffic_snapshot(current, epoch):
    baseline = load_baseline()
    if baseline is None:
        # 升级/首次运行只建立基线, 避免把旧 reset 模式已报过的累计值重复记账
        save_baseline(current, epoch)
        return None
    epoch_changed = bool(baseline["epoch"] and epoch and baseline["epoch"] != epoch)
    traffic_epoch = baseline.get("traffic_epoch", "")
    stats = traffic_delta(baseline["counters"], current, epoch_changed)
    if stats:
        return {
            "id": secrets.token_hex(16),
            "stats": stats,
            "target": current,
            "epoch": epoch or baseline["epoch"],
            "traffic_epoch": traffic_epoch,
        }
    if current != baseline["counters"] or (epoch and baseline["epoch"] != epoch):
        save_baseline(current, epoch or baseline["epoch"], traffic_epoch)
    return None


def _source_ip(source):
    host, _, port = source.rpartition(":")
    if not re.fullmatch(r"[0-9]{1,5}", port) or int(port) > 65535:
        return None
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].split("%", 1)[0]
    elif ":" in host:
        return None
    try:
        ip = ipaddress.ip_address(host)
    except ValueError:
        return None
    return str(getattr(ip, "ipv4_mapped", None) or ip)


def presence_service():
    with open(os.path.join(DIR, "config.json"), encoding="utf-8") as f:
        services = json.load(f).get("services", [])
    svc = next((s for s in services if s.get("tag") == "ksing-presence"), None)
    if not svc or svc.get("listen") != "127.0.0.1" or not svc.get("secret"):
        return None  # 旧配置还未切换，没有快照
    return svc


def _connection_cli(svc, *args, **options):
    return subprocess.run(
        [BIN, "api", "connection", *args, "--url", "http://127.0.0.1:%d" % svc["listen_port"]],
        env={**os.environ, "BOX_API_SECRET": svc["secret"], "no_proxy": "127.0.0.1", "NO_PROXY": "127.0.0.1"},
        stderr=subprocess.DEVNULL, timeout=3, check=True, **options)


def query_user_connections():
    """官方 CLI 在管道模式输出无表头的 TSV，只列出未关闭的连接。"""
    svc = presence_service()
    if svc is None:
        return None
    columns = "inbound,user,source" if IS_HTTPS else "inbound,user"
    result = _connection_cli(svc, "list", "--columns", columns, stdout=subprocess.PIPE, text=True)
    users = {}
    ip_count = 0
    for line in result.stdout.splitlines():
        fields = line.split("\t", 2)
        if len(fields) < 2 or fields[0] != "anytls/anytls-in" or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", fields[1]):
            continue
        name = fields[1]
        if name not in users and len(users) >= 10000:
            continue
        ips = users.setdefault(name, set())
        if IS_HTTPS and len(fields) == 3 and len(ips) < MAX_CLIENT_IPS and ip_count < MAX_REPORT_CLIENT_IPS:
            ip = _source_ip(fields[2])
            if ip and ip not in ips:
                ips.add(ip)
                ip_count += 1
    return {name: sorted(ips) for name, ips in users.items()}


def _access_fields(data):
    """只解析连接事件所需的 protobuf 字段，协议不依赖第三方包。"""
    i = 0
    while i < len(data):
        key, i = pb_read_varint(data, i)
        field, wt = key >> 3, key & 7
        if wt == 0:
            value, i = pb_read_varint(data, i)
            yield field, value
        elif wt == 2:
            size, i = pb_read_varint(data, i)
            if size > len(data) - i:
                raise ValueError("连接事件字段长度非法")
            yield field, data[i:i + size]
            i += size
        else:
            i = pb_skip(data, i, wt)


def _access_site(value):
    if not 0 < len(value) <= 253 or "%" in value:
        return ""
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    value = value.rstrip(".").lower()
    if value and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                     for label in value.split(".")):
        return value
    return ""


def _connection_text(fields, key):
    value = fields.get(key)
    return value.decode("ascii", "replace") if isinstance(value, bytes) else ""


def _decode_access_events(data):
    for field, message in _access_fields(data):
        if field != 1 or not isinstance(message, bytes):
            continue
        event = dict(_access_fields(message))
        if event.get(1, 0) not in (0, 2) or not isinstance(event.get(3), bytes):
            continue  # 流量更新不重复计数；关闭事件可补获同一个连接
        conn = dict(_access_fields(event[3]))
        name, at = _connection_text(conn, 10), conn.get(12)
        if _connection_text(conn, 2) != "anytls-in" or _connection_text(conn, 3) != "anytls" \
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name) or type(at) is not int:
            continue
        conn_id = (_connection_text(conn, 1) or _connection_text(event, 2)).replace("-", "")
        if not re.fullmatch(r"[0-9a-f]{32}", conn_id):
            continue
        target = _connection_text(conn, 7)  # 内核的 host:port，不取来源地址或完整 URL
        host, _, _ = target.rpartition(":")
        site = _access_site(_connection_text(conn, 8)) or _access_site(host.strip("[]"))
        if site:
            yield [conn_id, name, site, at]


def _connection_messages(svc, timeout):
    path = "/daemon.StartedService/SubscribeConnections"
    request = b"\x08" + pb_varint(5_000_000_000)  # 新建/关闭立即送达；降低无用速率更新频率
    data = bytearray()
    with closing(_grpc_data("127.0.0.1", svc["listen_port"], path, request, timeout=timeout,
                            secret=svc["secret"])) as chunks:
        for payload in chunks:
            data.extend(payload)
            while len(data) >= 5:
                size = int.from_bytes(data[1:5], "big")
                if data[0] != 0 or size > 8 * 1024 * 1024:
                    raise H2Error("连接事件响应非法")
                if len(data) < 5 + size:
                    break
                yield bytes(data[5:5 + size])
                del data[:5 + size]


def _access_stream():
    svc = presence_service()
    if svc:
        with closing(_connection_messages(svc, timeout=15)) as messages:
            for message in messages:
                yield from _decode_access_events(message)


def _decode_live_connections(data):
    users, rows, truncated = {}, {}, set()
    counts = {}
    reset = False
    ip_count = 0
    for field, message in _access_fields(data):
        if field == 2:
            reset = message == 1
        if field != 1 or not isinstance(message, bytes):
            continue
        event = dict(_access_fields(message))
        if event.get(1, 0) != 0 or not isinstance(event.get(3), bytes):
            continue
        conn = dict(_access_fields(event[3]))
        name = _connection_text(conn, 10)
        if conn.get(13) or _connection_text(conn, 2) != "anytls-in" or _connection_text(conn, 3) != "anytls" \
                or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", name):
            continue
        if name not in users and len(users) >= 10000:
            continue
        ips = users.setdefault(name, set())
        source = _source_ip(_connection_text(conn, 6)) or ""
        if source and source not in ips and len(ips) < MAX_CLIENT_IPS and ip_count < MAX_REPORT_CLIENT_IPS:
            ips.add(source)
            ip_count += 1
        if len(rows) >= MAX_LIVE_CONNECTIONS or counts.get(name, 0) >= MAX_USER_CONNECTIONS:
            truncated.add(name)
            continue
        ident = _connection_text(conn, 1)
        at = conn.get(12)
        if not CONNECTION_ID.fullmatch(ident) or ident in rows or type(at) is not int or not 0 < at < 10**14:
            continue
        host, _, port = _connection_text(conn, 7).rpartition(":")
        site = _access_site(_connection_text(conn, 8)) or _access_site(host.strip("[]"))
        network = _connection_text(conn, 5)
        rows[ident] = {
            "id": ident, "user": name, "client_ip": source, "site": site, "created_at": at,
            "port": int(port) if re.fullmatch(r"[0-9]{1,5}", port) and int(port) <= 65535 else 0,
            "network": network if network in ("tcp", "udp") else "",
            "counters": (conn.get(16, 0), conn.get(17, 0)),
        }
        counts[name] = counts.get(name, 0) + 1
    if not reset:
        raise H2Error("核心未返回完整连接快照")
    return {name: sorted(ips) for name, ips in users.items()}, rows, sorted(truncated)


def query_live_connections():
    svc = presence_service()
    if svc:
        with closing(_connection_messages(svc, timeout=3)) as messages:
            snapshot = next(messages, None)
        if snapshot is not None:
            return _decode_live_connections(snapshot)
    return None


def connection_rates(rows):
    global _LIVE_CONNECTION_SAMPLE
    now = time.monotonic()
    previous = _LIVE_CONNECTION_SAMPLE
    _LIVE_CONNECTION_SAMPLE = (now, {ident: row["counters"] for ident, row in rows.items()}) if rows is not None else None
    if previous is None or rows is None:
        return {}
    then, old = previous
    seconds = now - then
    if not 1 <= seconds <= max(30, 2 * _report_interval + 10):
        return {}
    rates = {}
    for ident, row in rows.items():
        before = old.get(ident)
        after = row["counters"]
        if before is not None and all(type(b) is int and type(a) is int and 0 <= b <= a < (1 << 63)
                                      for b, a in zip(before, after)):
            rates[ident] = [round((a - b) / seconds, 1) for b, a in zip(before, after)]
    return rates


def close_live_connections(actions, rows, truncated):
    if not IS_HTTPS or not _LIVE_CONNECTIONS_ENABLED or not isinstance(actions, list) or not actions:
        return
    results = []
    for item in actions[:MAX_CLOSE_BATCH]:
        if not isinstance(item, dict):
            continue
        request, ident, user = item.get("request"), item.get("connection"), item.get("user")
        if not isinstance(request, str) or not re.fullmatch(r"[0-9a-f]{32}", request) \
                or not isinstance(ident, str) or not CONNECTION_ID.fullmatch(ident) \
                or not isinstance(user, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,32}", user):
            continue
        row = rows.get(ident)
        status = "gone"
        if row and row["user"] == user:
            try:
                svc = presence_service()
                if not svc:
                    raise ValueError("缺少本机连接 API")
                _connection_cli(svc, "close", ident, stdout=subprocess.DEVNULL)
                status = "closed"
            except (OSError, ValueError, KeyError, subprocess.SubprocessError):
                status = "failed"
        elif row or user in truncated:
            status = "failed"
        results.append([request, status])
    if results:
        try:
            api_json("POST", "/agent/connection-results", {"results": results}, timeout=5)
        except (OSError, ValueError):
            pass  # 无回执则由中控提示结果未知，不自动重复执行


def set_access_policy(policy, expected=None):
    global _ACCESS_POLICY
    with _ACCESS_CV:
        if (expected is not None and _ACCESS_POLICY != expected) or _ACCESS_POLICY == policy:
            return
        _ACCESS_POLICY = policy
        _ACCESS_QUEUE.clear()
        _ACCESS_SEEN.clear()
        _ACCESS_CV.notify_all()


def queue_access_event(policy, event):
    with _ACCESS_CV:
        if _ACCESS_POLICY != policy:
            return False
        conn_id, _, _, at = event
        if at >= policy and conn_id not in _ACCESS_SEEN:
            if len(_ACCESS_QUEUE) >= ACCESS_BUFFER:
                _ACCESS_QUEUE.popitem(last=False)
            if len(_ACCESS_SEEN) >= 4 * ACCESS_BUFFER:
                _ACCESS_SEEN.popitem(last=False)
            _ACCESS_QUEUE[conn_id] = event
            _ACCESS_SEEN[conn_id] = None
            _ACCESS_CV.notify_all()
        return True


def access_collect_loop():
    while True:
        with _ACCESS_CV:
            _ACCESS_CV.wait_for(lambda: _ACCESS_POLICY > 0)
            policy = _ACCESS_POLICY
        try:
            with closing(_access_stream()) as stream:
                for event in stream:
                    if not queue_access_event(policy, event):
                        break
        except (OSError, ValueError, H2Error, KeyError, IndexError):
            pass  # 不把目标、报文或连接元数据写到节点日志
        time.sleep(1)


def access_upload_loop():
    while True:
        with _ACCESS_CV:
            _ACCESS_CV.wait_for(lambda: _ACCESS_POLICY > 0 and _ACCESS_QUEUE)
            _ACCESS_CV.wait_for(lambda: not _ACCESS_POLICY or len(_ACCESS_QUEUE) >= ACCESS_BATCH, timeout=1)
            policy = _ACCESS_POLICY
            events = list(islice(_ACCESS_QUEUE.values(), ACCESS_BATCH))
        if not policy or not events:
            continue
        try:
            result = api_json("POST", "/agent/access", {"policy": policy, "events": events}, timeout=8)
            if result.get("active") is False:
                set_access_policy(0, expected=policy)
            elif result.get("active") is True:
                with _ACCESS_CV:
                    if _ACCESS_POLICY == policy:
                        for event in events:
                            _ACCESS_QUEUE.pop(event[0], None)
            else:
                raise ValueError("未确认访问日志批次")
        except (OSError, ValueError):
            time.sleep(3)  # 重试不落盘；中控按节点与连接 ID 幂等导入


def _sample_user_rates(sample, users):
    """用两次实时查询之间的单调时间算 B/s，不以补报字节或到达间隔推算。"""
    global _LIVE_TRAFFIC_SAMPLE
    previous, _LIVE_TRAFFIC_SAMPLE = _LIVE_TRAFFIC_SAMPLE, sample
    if previous is None or sample is None:
        return {}
    now, epoch, current = sample
    then, old_epoch, old = previous
    dt = now - then
    if not epoch or epoch != old_epoch or not 1 <= dt <= max(30, 2 * _report_interval + 10):
        return {}
    rates = {}
    for name in users:
        up, down = current.get(name, (0, 0))
        prev_up, prev_down = old.get(name, (0, 0))
        if up >= prev_up and down >= prev_down:
            rates[name] = [round((up - prev_up) / dt, 1), round((down - prev_down) / dt, 1)]
    return rates


def _report(state, require_snapshot=False):
    pending = load_pending()
    generation = (load_baseline() or {}).get("traffic_epoch", "")
    if pending and pending.get("traffic_epoch", "") != generation and generation:
        # 上次收到清零通知后已落盘新基线，但进程在清理旧 pending 前退出。
        if not clear_pending():
            raise RuntimeError("无法清理旧账期的待上报流量")
        pending = None
    running = singbox_running()
    report_id = pending["id"] if pending else ""
    target = pending.get("target") if pending else None
    target_epoch = pending.get("epoch", "") if pending else ""
    traffic_epoch = pending.get("traffic_epoch", "") if pending else generation
    stats = {}
    sampled = bool(pending)
    live_sample = None
    if pending:
        # 上轮未获确认: 重试同一 ID/增量; core 新流量仍累计, 不会丢失。
        stats = pending["stats"]
    elif running or require_snapshot or os.path.isfile(os.path.join(DIR, "config.json")):
        current, epoch = _sample_traffic(required=require_snapshot)
        if current is not None:
            sampled = True
            live_sample = (time.monotonic(), epoch, current)
            snapshot = _build_traffic_snapshot(current, epoch)
            if snapshot:
                report_id = snapshot["id"]
                stats = snapshot["stats"]
                target = snapshot["target"]
                target_epoch = snapshot["epoch"]
                save_pending(snapshot)
    body = {
        "stats": stats,
        "traffic_sample_ok": sampled,
        "applied_hash": state.get("hash", ""),
        "agent_version": VERSION,
        "agent_update_https": IS_HTTPS,
        "agent_update_error": AGENT_UPDATE_ERROR,
        "last_error": LAST_ERROR[0],
        "sb_running": running,
    }
    if report_id:
        body["report_id"] = report_id
    if traffic_epoch:
        body["traffic_epoch"] = traffic_epoch
    public_ips = cached_public_ips()
    body["public_ipv4"] = public_ips["ipv4"]
    body["public_ipv6"] = public_ips["ipv6"]
    if public_ips["ipv4"] or public_ips["ipv6"]:
        body["public_ip"] = public_ips["ipv4"] or public_ips["ipv6"]  # 兼容旧面板
    info = cert_info()
    ci = info.get("cert") if isinstance(info, dict) and "cert" in info else info
    if ci:
        body["cert"] = ci
    if isinstance(info, dict) and info.get("self_cert"):
        body["self_cert"] = info["self_cert"]
    connections = live_rows = None
    truncated = []
    if running and IS_HTTPS and _LIVE_CONNECTIONS_ENABLED:
        try:
            snapshot = query_live_connections()
            if snapshot is not None:
                connections, live_rows, truncated = snapshot
        except (OSError, ValueError, H2Error, KeyError, IndexError):
            pass  # 老核心或连接 API 暂不可用时，仍保留原来的在线状态上报
    speeds = connection_rates(live_rows)
    if live_rows is not None:
        body["live_connections"] = {
            "rows": [{**{k: v for k, v in row.items() if k != "counters"}, "rate": speeds.get(ident)}
                     for ident, row in live_rows.items()],
            "truncated": truncated,
        }
    if running and connections is None:
        try:
            connections = query_user_connections()
        except (OSError, ValueError, subprocess.SubprocessError):
            # 采样失败不是“零连接”；继续发送心跳与流量，旧快照由面板限时淘汰。
            body["last_error"] = body["last_error"] or "无法读取节点用户连接状态"
    if connections is not None:
        body["online_users"] = sorted(connections)
        if IS_HTTPS:
            body["client_ips"] = {name: ips for name, ips in connections.items() if ips}
    rates = {}
    if live_sample is not None and running:
        rates = _sample_user_rates(live_sample, connections or {})
    elif not running:
        _sample_user_rates(None, ())
    if rates:
        body["user_rates"] = rates
    resp = api_json("POST", "/agent/report", body)
    new_epoch = resp.get("traffic_epoch")
    if resp.get("accounted") is False and isinstance(new_epoch, str) and re.fullmatch(r"[0-9a-f]{32}", new_epoch) \
            and new_epoch != traffic_epoch:
        # 不重启核心。以首次成功采集到的新账期计数器作为零点，丢弃旧批次。
        if running or os.path.isfile(os.path.join(DIR, "config.json")):
            current, epoch = _sample_traffic(required=True)
            if current is None:
                raise RuntimeError("面板已清零，等待成功读取新的流量基线")
        else:
            current, epoch = {}, ""
        save_baseline(current, epoch, new_epoch)
        _sample_user_rates((time.monotonic(), epoch, current) if epoch else None, ())
        connection_rates(None)
        if not clear_pending():
            raise RuntimeError("无法清理旧账期的待上报流量")
        LAST_ERROR[0] = ""
        log("面板已清零全部流量，节点已重建统计基线")
        return
    if not resp.get("accounted", True):
        raise RuntimeError("面板暂未确认流量记账, 下轮将按原报告 ID 重试")
    LAST_ERROR[0] = ""
    if report_id:
        if isinstance(target, dict):
            save_baseline(target, target_epoch, traffic_epoch)
        else:
            # 兼容旧版 pending(无 target): 确认后以当前累计值建基线, 避免下轮双计
            try:
                current, epoch = _sample_traffic(required=True)
                save_baseline(current, epoch, traffic_epoch)
            except Exception as e:  # noqa: BLE001
                raise RuntimeError("旧格式 pending 已确认，但无法建立新基线: %s" % e) from e
        if not clear_pending():
            LAST_ERROR[0] = "流量已确认但 pending 清理失败，请检查节点数据目录权限"
            log(LAST_ERROR[0])
    ignored = resp.get("ignored_users")
    if isinstance(ignored, list) and ignored:
        log("面板忽略未授权用户流量: %s" % ",".join(str(x) for x in ignored[:20]))
    if stats:
        total = sum(p[0] + p[1] for p in stats.values())
        log("已上报流量: %d 用户, 合计 %d 字节" % (len(stats), total))
    if live_rows is not None:
        close_live_connections(resp.get("connection_actions"), live_rows, truncated)


def pull_loop(state):
    """长轮询线程: 面板配置一变更立即返回, 校验后秒级重启 sing-box 生效"""
    while True:
        try:
            ok = pull_config(state, wait=25)
            if ok is None:
                time.sleep(PULL_INTERVAL)  # 应用失败退避, 防热循环
        except Exception as e:  # noqa: BLE001
            LAST_ERROR[0] = str(e)[:300]
            log("拉取配置失败: %s" % e)
            time.sleep(PULL_INTERVAL)  # 出错退避


def acquire_instance_lock():
    """单实例锁: 防止重复部署/手动调试导致多个 agent 互踩 (重复重启 sing-box、上报互相覆盖)"""
    import fcntl
    fp = open(os.path.join(DIR, "agent.lock"), "w")
    try:
        fcntl.flock(fp, fcntl.LOCK_EX | fcntl.LOCK_NB)
    except OSError:
        print("已有另一个 ksing-agent 实例在运行, 本实例退出", flush=True)
        sys.exit(1)
    return fp  # 保持引用；Python fd 默认 close-on-exec，新 Agent 启动后重新加锁


_LOCK_F = None


def main():
    global _LOCK_F
    once = "--once" in sys.argv
    log("ksing-agent v%s 启动, 面板 %s" % (VERSION, PANEL))
    _LOCK_F = acquire_instance_lock()
    state = load_state()
    if once:
        # 先上报公网 IPv4/IPv6: 面板据此自动创建 Cloudflare DNS 记录,
        # 再拉配置才不会卡在 "ACME 域名 DNS 未就绪"
        try:
            report(state)
        except Exception as e:  # noqa: BLE001
            log("初始上报失败(稍后重试拉配置): %s" % e)
        deadline = time.time() + 180  # DNS 创建与生效需要时间, 最长等 3 分钟
        while True:
            try:
                if pull_config(state) is None:
                    raise RuntimeError(LAST_ERROR[0] or "节点配置未应用")
                break
            except Exception as e:  # noqa: BLE001
                msg = str(e)
                LAST_ERROR[0] = msg[:300]
                # 只有 DNS/证书未就绪类错误值得等 (面板正在建记录); 其他错误重试无意义
                retryable = any(k in msg for k in ("DNS", "域名", "未就绪"))
                if not retryable or time.time() >= deadline:
                    raise
                log("首次拉取配置失败: %s (10 秒后重试, 等待面板 DNS 同步生效)" % msg)
                time.sleep(10)
        if not singbox_running():
            log("sing-box 未运行, 启动")
            restart_singbox(relaunch=True)
            wait_stats_ready()
        report(state)
        return
    threading.Thread(target=pull_loop, args=(state,), daemon=True).start()
    if IS_HTTPS:
        threading.Thread(target=access_collect_loop, daemon=True).start()
        threading.Thread(target=access_upload_loop, daemon=True).start()
    first_push_at = time.monotonic() + 20  # 等 sing-box 就绪
    last_push = None
    next_check = 0.0
    while True:
        now = time.time()
        if now - HEALTH["ok_at"] > 300:
            # 有 systemd 时退出重启可解开卡死线程; 无 supervisor 时必须继续重试,
            # 否则一次网络分区就会变成永久离线。
            if have_systemd_unit():
                log("与面板通信中断超过 5 分钟, 重启 agent 自愈")
                os._exit(1)
            log("与面板通信中断超过 5 分钟, 无 systemd, 继续后台重试")
            HEALTH["ok_at"] = now
        try:
            if now >= next_check:
                with REPORT_LOCK:
                    if not singbox_running():
                        log("sing-box 未运行, 拉起")
                        restart_singbox(relaunch=True)
                        wait_stats_ready(8)
                next_check = now + 30
        except Exception as e:  # noqa: BLE001
            log("存活检查失败: %s" % e)
            next_check = now + 30
        push_now = time.monotonic()
        if push_now >= (first_push_at if last_push is None else last_push + _report_interval):
            try:
                report(state)
            except Exception as e:  # noqa: BLE001
                LAST_ERROR[0] = str(e)[:300]
                log("上报失败: %s" % e)
            finally:
                last_push = push_now
        time.sleep(2)


if __name__ == "__main__":
    try:
        main()
    except (KeyboardInterrupt, SystemExit):
        raise
    except BaseException:  # noqa: BLE001
        # 致命异常必须把 traceback 留进 journal, 否则节点"静默离线"无从排查
        import traceback
        traceback.print_exc()
        sys.exit(1)
