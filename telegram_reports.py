"""中控 Telegram 配置、Bot API 与计费流量日报。"""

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
            "tracking_since": 0, "window_tracking": False, "alerts_since": 0}
STATE_FILE = "telegram-report.json"
RETRY_SECONDS = 300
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
    for key in ("enabled", "alerts_enabled", "bot_token", "chat_id", "admin_id", "timezone", "send_time"):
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
        result[key] = value
    if result["enabled"] or result["alerts_enabled"]:
        _token(result["bot_token"])
        admin_id(result["admin_id"])
        _chat(result["chat_id"])
    if result["enabled"]:
        sbtool.report_timezone(result["timezone"])
        if (not previous["enabled"] or not previous["tracking_since"] or not previous["window_tracking"]
                or any(previous[k] != result[k] for k in ("timezone", "send_time"))):
            result["tracking_since"] = time.time()
        result["window_tracking"] = True
    if result["alerts_enabled"] and (not previous["alerts_enabled"] or not previous["alerts_since"]
                                     or any(previous[k] != result[k] for k in ("bot_token", "chat_id"))):
        result["alerts_since"] = time.time()
    return result


def prepare_window_tracking(base, now=None):
    """旧自然日数据不能拆回任意 24 小时。仅迁移采集起点，不更改账本或通知目标。"""
    path = sbtool.paths(base)["settings"]
    settings = sbtool.load_json_strict(path, {})
    current = config(settings)
    if current["enabled"] and not current["window_tracking"]:
        settings["telegram_report"].update(window_tracking=True, timezone=current["timezone"],
                                           send_time=current["send_time"],
                                           tracking_since=time.time() if now is None else now)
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
    return f"{size / (1024 ** unit):.2f} {('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB')[unit]}"


def format_report(start, end, tz, zone, rows, partial=False):
    first, last = (datetime.fromtimestamp(ts, tz).isoformat(sep=" ", timespec="minutes") for ts in (start, end))
    lines = [f"KSING-UI 流量日报（{zone}）", f"统计区间：{first} → {last}（24 小时）", "按计费流量排名 · 前 8 名"]
    if partial:
        lines.append("部分数据：仅统计采集开始或最近一次全局清零之后的入账。")
    lines.append("")
    ranked = sorted(rows.values(), key=lambda row: (-row["billed"], row["initial"]))[:8]
    for rank, row in enumerate(ranked, 1):
        initial = row["initial"] if re.fullmatch(r"[A-Za-z]", row["initial"]) else "*"
        lines.append(f"{rank}. {initial}｜{_format_bytes(row['billed'])}")
    if not ranked:
        lines.append("该窗口内无计费流量。")
    lines.append("\n按面板入账时间统计，延迟上报计入实际入账的窗口。")
    return "\n".join(lines)


def publish_due(base, now=None):
    now = time.time() if now is None else now
    settings = config(sbtool.get_settings(base))
    if not settings["enabled"] or not settings["tracking_since"] or not settings["window_tracking"]:
        return
    zone = settings["timezone"]
    tz = sbtool.report_timezone(zone)
    day = datetime.fromtimestamp(now, tz).date()
    end = sbtool.report_cutoff(day, tz, settings["send_time"])
    if now < end:
        return
    due_date = day.isoformat()
    start = end - sbtool.REPORT_WINDOW_SECONDS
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
        rows = daily.get("windows", {}).get(due_date, {}) if (
            daily.get("since"), daily.get("timezone"), daily.get("send_time")
        ) == (settings["tracking_since"], zone, settings["send_time"]) else {}
        text = format_report(start, end, tz, zone, rows, partial=coverage > start)
        if config(sbtool.get_settings(base)) != settings:
            return
        state = {"date": due_date, "window_end": end, "at": now, "status": "sending"}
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
