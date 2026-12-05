"""中控 Telegram 配置、投递与流量日报。只发消息，不接收命令或绑定用户。"""

from datetime import datetime, time as wall_time, timedelta
import fcntl
import http.client
import json
import os
import re
import sys
import time

import sbtool


DEFAULTS = {"enabled": False, "alerts_enabled": False, "bot_token": "", "chat_id": "",
            "timezone": "Asia/Shanghai", "send_time": "09:00", "tracking_since": 0, "alerts_since": 0}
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
        if (optional and not value) or re.fullmatch(r"@[A-Za-z][A-Za-z0-9_]{3,31}", value):
            return value
        if re.fullmatch(r"-?[1-9][0-9]{0,15}", value) and abs(int(value)) < (1 << 52):
            return value
    raise ValueError("Chat ID 需为数字（保留负号）或公开频道的 @用户名")


def updated_config(previous, edits):
    result = dict(previous)
    for key in ("enabled", "alerts_enabled", "bot_token", "chat_id", "timezone", "send_time"):
        if key not in edits:
            continue
        value = edits[key]
        if key in ("enabled", "alerts_enabled") and type(value) is not bool:
            raise ValueError("通知开关需为布尔值")
        if key == "bot_token":
            value = _token(value, optional=True)
        if key == "chat_id":
            value = _chat(value, optional=True)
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
        _chat(result["chat_id"])
    if result["enabled"]:
        sbtool.report_timezone(result["timezone"])
        if not previous["enabled"] or previous["timezone"] != result["timezone"] or not previous["tracking_since"]:
            result["tracking_since"] = time.time()
    if result["alerts_enabled"] and (not previous["alerts_enabled"] or not previous["alerts_since"]
                                     or any(previous[k] != result[k] for k in ("bot_token", "chat_id"))):
        result["alerts_since"] = time.time()
    return result


def read_state(base):
    return sbtool.load_json_strict(os.path.join(base, STATE_FILE), {})


class DeliveryError(Exception):
    def __init__(self, message, retry_in=0):
        super().__init__(message)
        # 仅在确认未投递时重试。请求发出后断线可能已经发到了聊天里。
        self.retry_in = retry_in


def send_message(token, chat, text):
    token, chat = _token(token), _chat(chat)
    body = json.dumps({"chat_id": chat if chat.startswith("@") else int(chat), "text": text,
                       "link_preview_options": {"is_disabled": True}},
                      ensure_ascii=False).encode("utf-8")
    conn = http.client.HTTPSConnection("api.telegram.org", timeout=8)
    try:
        try:
            conn.connect()
        except (OSError, http.client.HTTPException):
            raise DeliveryError("无法连接 Telegram Bot API，请检查面板服务器的网络", RETRY_SECONDS) from None
        try:
            conn.request("POST", "/bot" + token + "/sendMessage", body=body,
                         headers={"Content-Type": "application/json"})
            with conn.getresponse() as response:
                status = response.status
                raw = response.read(65536)
        except (OSError, http.client.HTTPException):
            raise DeliveryError("Telegram 连接中断或超时，无法确认是否送达") from None
    finally:
        conn.close()
    try:
        data = json.loads(raw)
    except (ValueError, RecursionError):
        data = None
    if isinstance(data, dict):
        if status == 200 and data.get("ok") is True:
            return
        if 200 <= status < 500 and data.get("ok") is False:
            code = data.get("error_code")
            code = code if type(code) is int else status
            message = {
                400: "Telegram 拒绝发送，请检查 Chat ID 与 Bot 发言权限",
                401: "Telegram Bot Token 无效",
                403: "Bot 无法向该聊天发送消息，请检查权限或先在私聊发送 /start",
                404: "Telegram Bot Token 无效或已撤销",
                429: "Telegram 限流，请稍后再试",
            }.get(code, "Telegram 拒绝发送消息")
            params = data.get("parameters")
            delay = params.get("retry_after") if isinstance(params, dict) else 0
            delay = min(86400, delay) if type(delay) is int else 0
            raise DeliveryError(message, max(RETRY_SECONDS, delay))
    # 不回显上游响应、连接异常或带 Token 的请求路径，也不跟随重定向。
    raise DeliveryError("Telegram 返回异常响应，无法确认是否送达")


def send_test(settings, edits):
    token = _token(edits.get("bot_token", ""), optional=True) or settings["bot_token"]
    chat = _chat(edits.get("chat_id", settings["chat_id"]))
    send_message(token, chat, TEST_MESSAGE)


def _format_bytes(size):
    unit = 0
    while unit < 6 and size >= 1024 ** (unit + 1):
        unit += 1
    if not unit:
        return f"{size} B"
    return f"{size / (1024 ** unit):.2f} {('B', 'KiB', 'MiB', 'GiB', 'TiB', 'PiB', 'EiB')[unit]}"


def format_report(day, timezone, rows, partial=False):
    lines = [f"KSING-UI 流量日报 · {day}（{timezone}）", "按计费流量排名 · 前 8 名"]
    if partial:
        lines.append("部分数据：仅统计采集开始或最近一次全局清零之后的入账。")
    lines.append("")
    ranked = sorted(rows.values(), key=lambda row: (-row["billed"], row["initial"]))[:8]
    for rank, row in enumerate(ranked, 1):
        initial = row["initial"] if re.fullmatch(r"[A-Za-z]", row["initial"]) else "*"
        lines.append(f"{rank}. {initial}｜{_format_bytes(row['billed'])}")
    if not ranked:
        lines.append("当日无计费流量。")
    lines.append("\n按面板入账日期统计，延迟上报计入到账日。")
    return "\n".join(lines)


def publish_due(base, now=None):
    now = time.time() if now is None else now
    settings = config(sbtool.get_settings(base))
    if not settings["enabled"] or not settings["tracking_since"]:
        return
    tz = sbtool.report_timezone(settings["timezone"])
    local = datetime.fromtimestamp(now, tz)
    if local.strftime("%H:%M") < settings["send_time"]:
        return
    day = local.date() - timedelta(days=1)
    date = day.isoformat()
    start = datetime.combine(day, wall_time.min, tz).timestamp()
    end = datetime.combine(local.date(), wall_time.min, tz).timestamp()
    state_path = os.path.join(base, STATE_FILE)
    with open(state_path + ".lock", "a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            return
        prior = read_state(base)
        if prior.get("date", "") >= date and not (
                prior["date"] == date and prior.get("status") == "retry" and prior.get("retry_at", 0) <= now):
            return
        # 等待午夜前已开始入账的报告落盘；网络发送不持有账本锁。
        with open(sbtool.paths(base)["traffic"] + ".lock", "a") as ledger_lock:
            fcntl.flock(ledger_lock, fcntl.LOCK_SH)
            ledger = sbtool.load_traffic(base)
        coverage = max(settings["tracking_since"], ledger.get("reset_at", 0))
        if max(coverage, start) >= end:  # 当日无覆盖时间（未启用、已清零，或时区跳过该日期）
            return
        daily = ledger.get("telegram_daily", {})
        rows = daily.get("days", {}).get(date, {}) if (
            daily.get("since"), daily.get("timezone")
        ) == (settings["tracking_since"], settings["timezone"]) else {}
        text = format_report(date, settings["timezone"], rows, partial=coverage > start)
        if config(sbtool.get_settings(base)) != settings:
            return
        state = {"date": date, "at": now, "status": "sending"}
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
