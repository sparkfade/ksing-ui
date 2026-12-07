"""中控 Telegram 配置、Bot API 与每日流量报告。"""

from datetime import date, datetime, timedelta
import fcntl
import http.client
import json
import os
import re
import socket
import ssl
import sys
import time

import sbtool


DEFAULTS = {"enabled": False, "alerts_enabled": False, "bot_token": "", "chat_id": "",
            "admin_id": "", "timezone": "Asia/Shanghai", "send_time": "09:00",
            "user_rank_limit": 8, "node_rank_limit": 8,
            "tracking_since": 0, "calendar_tracking": False, "alerts_since": 0}
STATE_FILE = "telegram-report.json"
RETRY_SECONDS = 300
# 限制节点名与榜单长度，确保完整日报能在一条 Telegram 消息内发出。
MAX_RANK_LIMIT = 20
MEDALS = ("🥇", "🥈", "🥉")
TEST_MESSAGE = "KSING-UI Telegram 测试消息：Bot 可以向此聊天发送消息。未发送任何用户流量数据。"


def config(settings):
    stored = settings.get("telegram_report")
    if not isinstance(stored, dict):
        return dict(DEFAULTS)
    return {k: stored.get(k, v) for k, v in DEFAULTS.items()}


def _token(value, *, optional=False):
    if isinstance(value, str):
        value = value.strip()
        if (optional and not value) or re.fullmatch(r"[1-9][0-9]{0,19}:[A-Za-z0-9_-]{20,128}", value):
            return value
    raise ValueError("请填写有效的 Telegram Bot Token")


def _chat(value, *, optional=False):
    if isinstance(value, str):
        value = value.strip()
        # Telegram 私密帖子链接可直接换算成 Bot API Chat ID，不访问用户提供的地址。
        private_link = re.fullmatch(r"https://t\.me/c/([1-9][0-9]{0,11})/[1-9][0-9]{0,15}(?:\?single(?:=1)?)?", value)
        if private_link:
            channel_id = int(private_link[1])
            if channel_id <= 997_852_516_352:  # Telegram Bot API 的频道/超级群范围
                value = str(-1_000_000_000_000 - channel_id)
        if (optional and not value) or re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", value):
            return value
        if re.fullmatch(r"-?[1-9][0-9]{0,15}", value) and abs(int(value)) < (1 << 52):
            return value
    raise ValueError("请填写数字 Chat ID（保留负号）、公开频道 @用户名或 t.me/c/… 帖子链接")


def admin_id(value, *, optional=False):
    if isinstance(value, str):
        value = value.strip()
        if (optional and not value) or (
                re.fullmatch(r"[1-9][0-9]{0,15}", value) and int(value) < (1 << 52)):
            return value
    raise ValueError("请填写 Telegram 管理员的数字用户 ID（不是 @用户名或群 Chat ID）")


def updated_config(previous, edits):
    result = dict(previous)
    for key in ("enabled", "alerts_enabled", "bot_token", "chat_id", "admin_id", "timezone", "send_time",
                "user_rank_limit", "node_rank_limit"):
        if key not in edits:
            continue
        value = edits[key]
        if key in ("enabled", "alerts_enabled") and type(value) is not bool:
            raise ValueError("通知开关需为布尔值")
        if key == "bot_token":
            value = _token(value, optional=True)
        if key == "chat_id":
            value = _chat(value, optional=True)
        if key == "admin_id":
            value = admin_id(value, optional=True)
        if key == "timezone":
            if not isinstance(value, str) or not re.fullmatch(r"[A-Za-z0-9_+/-]{1,80}", value.strip()):
                raise ValueError("请填写 IANA 时区，例如 Asia/Shanghai")
            value = value.strip()
            sbtool.report_timezone(value)
        if key == "send_time" and (
                not isinstance(value, str) or not re.fullmatch(r"(?:[01][0-9]|2[0-3]):[0-5][0-9]", value)):
            raise ValueError("发送时间需为 24 小时制 HH:MM")
        if key in ("user_rank_limit", "node_rank_limit") and (type(value) is not int or not 1 <= value <= MAX_RANK_LIMIT):
            raise ValueError(f"榜单名次须为 1–{MAX_RANK_LIMIT} 的整数")
        result[key] = value
    if result["enabled"] or result["alerts_enabled"]:
        _token(result["bot_token"])
        admin_id(result["admin_id"])
        _chat(result["chat_id"])
    if result["enabled"]:
        if not previous["enabled"] or not previous["tracking_since"] or not previous["calendar_tracking"]:
            result["tracking_since"] = time.time()
        result["calendar_tracking"] = True
    if result["alerts_enabled"] and (not previous["alerts_enabled"] or not previous["alerts_since"]
                                     or any(previous[k] != result[k] for k in ("bot_token", "chat_id"))):
        result["alerts_since"] = time.time()
    return result


def prepare_daily_tracking(base, now=None):
    """旧日报只有计费汇总，无法重建新日报。只更新采集起点。"""
    path = sbtool.paths(base)["settings"]
    settings = sbtool.load_json_strict(path, {})
    current = config(settings)
    if current["enabled"] and not current["calendar_tracking"]:
        settings["telegram_report"].update(calendar_tracking=True, tracking_since=time.time() if now is None else now)
        sbtool.save_json(path, settings)


def read_state(base):
    return sbtool.load_json_strict(os.path.join(base, STATE_FILE), {})


class DeliveryError(Exception):
    def __init__(self, message, retry_in=0, *, step="sendMessage", code="telegram_error", chat_id=None):
        super().__init__(message)
        # 仅在确认未投递时重试。请求发出后断线可能已经发到了聊天里。
        self.retry_in = retry_in
        self.step = step
        self.code = code
        self.chat_id = chat_id

    def view(self):
        result = {"ok": False, "error": str(self), "step": self.step, "code": self.code}
        if self.chat_id is not None:
            result["migrate_to_chat_id"] = self.chat_id
        return result


def _api_rejection(method, status, data):
    code = data.get("error_code")
    code = code if type(code) is int else status
    description = data.get("description")
    desc = description.lower() if isinstance(description, str) else ""
    params = data.get("parameters")
    params = params if isinstance(params, dict) else {}
    delay = params.get("retry_after")
    delay = max(RETRY_SECONDS, min(86400, delay)) if type(delay) is int else RETRY_SECONDS
    migrated = params.get("migrate_to_chat_id")
    new_chat_id = None
    if type(migrated) is int and -(1 << 52) < migrated < 0:
        key, message = "chat_migrated", "群组已升级为超级群，请使用新的数字 Chat ID"
        new_chat_id = str(migrated)
    elif code in (401, 404):
        key, message = "invalid_token", "Telegram Bot Token 无效或已撤销"
    elif code == 409 and method == "getUpdates":
        key, message = "updates_conflict", "此 Bot 正在使用 Webhook 或由其他程序接收消息，请使用专用 Bot 或手动填写 ID"
    elif code == 429:
        key, message = "rate_limited", "Telegram 限流，请稍后再试"
    elif method == "getChatMember" and code in (400, 403):
        key, message = "channel_membership_unavailable", "无法核实频道管理员。请确认 Bot 已是频道管理员，且指定的 Telegram 账号在该频道"
    elif "chat not found" in desc:
        key, message = "chat_not_found", "找不到聊天。请核对数字 Chat ID（保留负号），确认 Bot 已加入群或频道；私聊请先发送 /start"
    elif "bot was blocked" in desc or "can't initiate conversation" in desc or "user is deactivated" in desc:
        key, message = "private_chat_unavailable", "Bot 无法发起私聊。请确认账号可用、未屏蔽 Bot，并先发送 /start"
    elif code == 403 or "not enough rights" in desc or "have no rights" in desc or "chat_write_forbidden" in desc:
        key, message = "chat_permission", "Bot 无法向目标发言。请确认 Bot 在群内且未被禁言；频道需授予发帖权限"
    else:
        key, message = "telegram_rejected", f"Telegram 拒绝了此操作（{status}），请核对 Bot 与目标聊天的设置"
    return DeliveryError(message, delay, step=method, code=key, chat_id=new_chat_id)


def bot_api(token, method, payload):
    token = _token(token)
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=8)
    try:
        try:
            conn.connect()
        except socket.gaierror:
            raise DeliveryError("中控无法解析 api.telegram.org，请检查 DNS", RETRY_SECONDS,
                                step=method, code="dns") from None
        except ssl.SSLError:
            raise DeliveryError("中控连接 Telegram 时 TLS 校验或握手失败，请检查系统时间及 CA 证书", RETRY_SECONDS,
                                step=method, code="tls") from None
        except (OSError, http.client.HTTPException):
            raise DeliveryError("中控无法连接 api.telegram.org:443，请检查服务器的网络和出站防火墙", RETRY_SECONDS,
                                step=method, code="connect") from None
        try:
            conn.request("POST", "/bot" + token + "/" + method, body=body,
                         headers={"Content-Type": "application/json"})
            with conn.getresponse() as response:
                status = response.status
                raw = response.read(1024 * 1024 + 1)
        except (OSError, http.client.HTTPException):
            message = ("Telegram 请求中断或超时，无法确认是否送达" if method == "sendMessage"
                       else "Telegram 请求中断或超时，请稍后重试")
            raise DeliveryError(message, step=method, code="timeout") from None
    finally:
        conn.close()
    try:
        data = json.loads(raw) if len(raw) <= 1024 * 1024 else None
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict):
        if status == 200 and data.get("ok") is True:
            return data.get("result")
        if 200 <= status < 500 and data.get("ok") is False:
            raise _api_rejection(method, status, data)
    # 不回显上游响应、连接异常或带 Token 的请求路径，也不跟随重定向。
    detail = "，无法确认是否送达" if method == "sendMessage" else ""
    raise DeliveryError(f"Telegram Bot API 返回异常响应（HTTP {status}）{detail}", step=method, code="upstream")


def get_bot_username(token):
    bot = bot_api(token, "getMe", {})
    username = bot.get("username") if isinstance(bot, dict) and bot.get("is_bot") is True else None
    if not isinstance(username, str) or not re.fullmatch(r"[A-Za-z0-9_]{5,32}", username):
        raise DeliveryError("Telegram 没有返回有效的 Bot 资料", step="getMe", code="upstream")
    return username


def selected_token(settings, edits):
    return _token(_token(edits.get("bot_token", ""), optional=True) or settings["bot_token"])


def send_message(token, chat, text):
    chat = _chat(chat)
    bot_api(token, "sendMessage", {"chat_id": chat if chat.startswith("@") else int(chat), "text": text,
                                   "link_preview_options": {"is_disabled": True}})


def send_test(settings, edits):
    target = edits.get("target", "chat")
    if target == "admin":
        chat = admin_id(edits.get("admin_id", settings["admin_id"]))
    elif target == "chat":
        chat = _chat(edits.get("chat_id", settings["chat_id"]))
    else:
        raise ValueError("请选择测试目标")
    token = selected_token(settings, edits)
    username = get_bot_username(token)
    send_message(token, chat, TEST_MESSAGE)
    return {"ok": True, "bot_username": username, "target": target}


def _format_bytes(size):
    unit = 0
    while unit < 6 and size >= 1024 ** (unit + 1):
        unit += 1
    if not unit:
        return f"{size} B"
    amount = f"{size / (1024 ** unit):.1f}".rstrip("0").rstrip(".")
    return f"{amount} {('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB')[unit]}"


def _rank_label(rank):
    return MEDALS[rank - 1] if rank <= len(MEDALS) else f"{rank}."


def format_report(day, traffic, settings, recent_total, *, partial=False, recent_partial=False):
    users = traffic.get("users", {})
    nodes = traffic.get("servers", {})
    up = sum(row["up"] for row in nodes.values())
    down = sum(row["down"] for row in nodes.values())
    day_note = "（部分数据）" if partial else ""
    history_note = "（部分数据）" if recent_partial else ""
    lines = [f"📅 每日流量报告 · {day}{day_note}", f"总流量：{_format_bytes(up + down)}",
             f"上传：{_format_bytes(up)} · 下载：{_format_bytes(down)}"]

    user_limit = settings["user_rank_limit"]
    lines.extend(["", f"👤 用户流量 Top {user_limit}"])
    ranked_users = sorted(users.values(), key=lambda row: (-row["actual"], row["initial"]))[:user_limit]
    for rank, row in enumerate(ranked_users, 1):
        initial = row["initial"] if re.fullmatch(r"[A-Za-z0-9_-]", row["initial"]) else "*"
        lines.append(f"{_rank_label(rank)} {initial}** — {_format_bytes(row['actual'])}")
    if not ranked_users:
        lines.append("无用户流量。")

    node_limit = settings["node_rank_limit"]
    lines.extend(["", f"🖥 节点流量 Top {node_limit}"])
    ranked_nodes = sorted(nodes.items(), key=lambda item: (-(item[1]["up"] + item[1]["down"]), item[0]))[:node_limit]
    for rank, (sid, row) in enumerate(ranked_nodes, 1):
        name = "".join(c if c.isprintable() else " " for c in str(row.get("name") or "")[:32]).strip() or sid
        lines.append(f"{_rank_label(rank)} {name} — {_format_bytes(row['up'] + row['down'])}")
    if not ranked_nodes:
        lines.append("无节点流量。")
    lines.extend(["", f"📊 最近 {sbtool.REPORT_TOTAL_DAYS} 天总流量：{_format_bytes(recent_total)}{history_note}"])
    return "\n".join(lines)


def publish_due(base, now=None):
    now = time.time() if now is None else now
    settings = config(sbtool.get_settings(base))
    if not settings["enabled"] or not settings["tracking_since"] or not settings["calendar_tracking"]:
        return
    local = datetime.fromtimestamp(now, sbtool.REPORT_TIMEZONE)
    if local.strftime("%H:%M") < settings["send_time"]:
        return
    midnight = local.replace(hour=0, minute=0, second=0, microsecond=0)
    yesterday = midnight - timedelta(days=1)
    due_date, report_date = midnight.date().isoformat(), yesterday.date().isoformat()
    start, end = yesterday.timestamp(), midnight.timestamp()
    state_path = os.path.join(base, STATE_FILE)
    with open(state_path + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        prior = read_state(base)
        prior_date = prior.get("date", "")
        if prior_date and "window_end" not in prior:
            # 旧凭据写的是报表自然日（发送日前一天）。
            prior_date = (date.fromisoformat(prior_date) + timedelta(days=1)).isoformat()
        if prior_date >= due_date and not (
                prior_date == due_date and prior.get("status") == "retry" and prior.get("retry_at", 0) <= now):
            return
        # 等待截止前已开始入账的报告落盘；网络发送不持有账本锁。
        with open(sbtool.paths(base)["traffic"] + ".lock", "a") as ledger_lock:
            fcntl.flock(ledger_lock, fcntl.LOCK_SH)
            ledger = sbtool.load_traffic(base)
        coverage = max(settings["tracking_since"], ledger.get("reset_at", 0))
        if coverage >= end:  # 窗口结束后才启用、升级或清零，不发送空历史日报
            return
        daily = ledger.get("telegram_daily", {})
        if daily.get("since") != settings["tracking_since"]:
            daily = {}
        traffic = daily.get("calendar", {}).get(report_date, {})
        totals, totals_from = sbtool.telegram_daily_totals(daily)
        history_start = midnight - timedelta(days=sbtool.REPORT_TOTAL_DAYS)
        first_date = history_start.date().isoformat()
        recent_total = sum(row["actual"] for day, row in totals.items() if first_date <= day <= report_date)
        text = format_report(report_date, traffic, settings, recent_total, partial=coverage > start,
                             recent_partial=coverage > history_start.timestamp() or totals_from > first_date)
        if config(sbtool.get_settings(base)) != settings:
            return
        state = {"date": due_date, "report_date": report_date, "window_end": end, "at": now, "status": "sending"}
        # Telegram 没有幂等键。先落盘占位，避免重启或投递结果未知时自动重发。
        sbtool.save_json(state_path, state)
        try:
            send_message(settings["bot_token"], settings["chat_id"], text)
        except DeliveryError as e:
            if e.retry_in:
                state.update(status="retry", error=str(e), retry_at=now + e.retry_in)
            else:
                state.update(status="unknown", error=str(e))
        else:
            state["status"] = "sent"
        sbtool.save_json(state_path, state)


def run(base):
    while True:
        try:
            publish_due(base)
        except Exception as e:
            print(f"Telegram 日报任务异常: {type(e).__name__}", file=sys.stderr)
        time.sleep(60)
