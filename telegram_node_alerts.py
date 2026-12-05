"""中控监测节点状态变化并经 Telegram 播报。不会阻塞节点心跳。"""

from datetime import datetime, timezone
import fcntl
import os
import sys
import time

import sbtool
import telegram_reports as tg


STATE_FILE = "telegram-node-alerts.json"
POLL_SECONDS = 15
CORE_GRACE = 30
QUEUE_TTL = 3600
QUEUE_LIMIT = 100
BATCH_LIMIT = 25
EVENTS = {
    "offline": "⚠️ 节点离线",
    "online": "✅ 节点恢复在线",
    "stopped": "⚠️ sing-box 核心停止",
    "running": "✅ sing-box 核心恢复",
}


def last_attempt(base):
    return sbtool.load_json_strict(os.path.join(base, STATE_FILE), {}).get("last_attempt")


def _fresh(since, now):
    return since > 0 and 0 <= now - since < sbtool.NODE_HEARTBEAT_TTL


def _collect(servers, state, now):
    """只比较观测过的节点状态；离线不会被误报为核心停止。"""
    nodes = {}
    events = []
    for sid, srv in servers.items():
        token_hash = srv.get("token_hash")
        if not srv.get("enabled", True) or not token_hash:
            continue
        registration = token_hash[:16]
        prev = state.get("nodes", {}).get(sid, {})
        if prev.get("registration") != registration:
            prev = {}
        seen = srv.get("last_seen") or 0
        online = _fresh(seen, now) if seen else None
        core = prev.get("core")
        kinds = []
        if prev.get("online") is not None and online is not None and prev["online"] != online:
            kinds.append("online" if online else "offline")
        if online:
            core_at = srv.get("sb_running_at") or 0
            core_since = srv.get("sb_running_since") or core_at
            running = srv.get("sb_running")
            if _fresh(core_at, now) and core_at - core_since >= CORE_GRACE and type(running) is bool:
                if core is not None and core != running:
                    kinds.append("running" if running else "stopped")
                core = running
        nodes[sid] = {"registration": registration, "online": online, "core": core}
        events.extend({"sid": sid, "registration": registration, "kind": kind, "at": now} for kind in kinds)
    pending = [e for e in state.get("pending", [])
               if nodes.get(e["sid"], {}).get("registration") == e["registration"] and 0 <= now - e["at"] < QUEUE_TTL]
    return nodes, (pending + events)[-QUEUE_LIMIT:]


def _format_alerts(events, servers, zone):
    try:
        tz = sbtool.report_timezone(zone)
    except ValueError:
        tz, zone = timezone.utc, "UTC"
    lines = [f"KSING-UI 节点告警（{zone}）"]
    for e in events:
        sid = e["sid"]
        raw = str(servers[sid].get("name") or sid)[:64]
        name = "".join(c if c.isprintable() else " " for c in raw).strip() or sid
        at = datetime.fromtimestamp(e["at"], tz).strftime("%m-%d %H:%M:%S")
        lines.append(f"{EVENTS[e['kind']]}：{name} · {at}")
    return "\n".join(lines)


def publish_alerts(base, now=None):
    now = time.time() if now is None else now
    settings = tg.config(sbtool.get_settings(base))
    since = settings["alerts_since"]
    if not settings["alerts_enabled"] or not since:
        return
    path = os.path.join(base, STATE_FILE)
    with open(path + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        old = sbtool.load_json_strict(path, {})
        current = old if old.get("since") == since else {}
        servers = sbtool.load_servers(base)
        nodes, pending = _collect(servers, current, now)
        attempt = current.get("last_attempt")
        state = {"since": since, "nodes": nodes, "pending": pending, "last_attempt": attempt}
        if attempt and attempt["status"] == "retry" and not pending:
            state["last_attempt"] = {**attempt, "status": "discarded"}
        if not pending or (attempt and attempt.get("retry_at", 0) > now):
            if state != old:
                sbtool.save_json(path, state)
            return

        if tg.config(sbtool.get_settings(base)) != settings:
            return
        events, remaining = pending[:BATCH_LIMIT], pending[BATCH_LIMIT:]
        attempt = {"at": now, "count": len(events), "status": "sending"}
        text = _format_alerts(events, servers, settings["timezone"])
        # 先落盘出队；只有确认未投递时重新入队。断线或重启不重复播报同一事件。
        state.update(last_attempt=attempt, pending=remaining)
        sbtool.save_json(path, state)
        try:
            tg.send_message(settings["bot_token"], settings["chat_id"], text)
        except tg.DeliveryError as e:
            if e.retry_in:
                attempt.update(status="retry", error=str(e), retry_at=now + e.retry_in)
                state["pending"] = pending
            else:
                attempt.update(status="unknown", error=str(e))
        else:
            attempt["status"] = "sent"
        sbtool.save_json(path, state)


def run(base):
    while True:
        try:
            publish_alerts(base)
        except Exception as e:
            print(f"Telegram 节点告警任务异常: {type(e).__name__}", file=sys.stderr)
        time.sleep(POLL_SECONDS)
