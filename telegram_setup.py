"""用短时签名指令识别 Telegram 管理员及私密群，不接收常驻更新。"""

import base64
import hashlib
import hmac
import json
import secrets
import time

import telegram_reports as tg


TTL = 600
COMMAND = "/ksing_setup"


def _b64(data):
    return base64.urlsafe_b64encode(data).decode("ascii").rstrip("=")


def _signature(secret, body):
    return _b64(hmac.digest(secret.encode(), ("ksing-tg-setup:" + body).encode(), "sha256"))


def _fingerprint(token):
    return hashlib.sha256(token.encode()).hexdigest()


def issue(secret, settings, edits, now=None):
    scope = edits.get("scope")
    if scope not in ("admin", "group"):
        raise ValueError("请选择识别管理员或私密群")
    expected = tg.admin_id(edits.get("admin_id", settings["admin_id"])) if scope == "group" else ""
    token = tg.selected_token(settings, edits)
    username = tg.get_bot_username(token)
    now = int(time.time() if now is None else now)
    command = f"{COMMAND}@{username} {secrets.token_urlsafe(12)}"
    body = _b64(json.dumps({
        "kind": scope, "admin": expected, "bot": _fingerprint(token), "command": command, "at": now,
    }, separators=(",", ":")).encode())
    ticket = body + "." + _signature(secret, body)
    return {"ok": True, "ticket": ticket, "scope": scope, "command": command, "bot_username": username,
            "expires_at": now + TTL}


def _read_ticket(secret, ticket, now):
    error = "验证指令无效或已过期，请重新生成"
    if not isinstance(ticket, str) or len(ticket) > 1024 or not ticket.isascii():
        raise ValueError(error)
    body, sep, sig = ticket.partition(".")
    if not sep or not hmac.compare_digest(sig, _signature(secret, body)):
        raise ValueError(error)
    try:
        data = json.loads(base64.urlsafe_b64decode(body + "=" * (-len(body) % 4)))
        if not isinstance(data, dict) or not 0 <= now - data["at"] < TTL:
            raise ValueError(error)
    except (ValueError, KeyError, TypeError):
        raise ValueError(error) from None
    return data


def check(secret, settings, edits, now=None):
    now = int(time.time() if now is None else now)
    request = _read_ticket(secret, edits.get("ticket"), now)
    token = tg.selected_token(settings, edits)
    if not hmac.compare_digest(request["bot"], _fingerprint(token)):
        raise ValueError("Bot Token 已变更，请重新生成验证指令")
    group = request["kind"] == "group"
    if group and tg.admin_id(edits.get("admin_id", settings["admin_id"])) != request["admin"]:
        raise ValueError("Telegram 管理员已变更，请重新生成验证指令")

    # 不传 offset、不清 webhook、不改变订阅的更新类型。只读 Telegram 当前待处理的更新。
    updates = tg.bot_api(token, "getUpdates", {"limit": 100, "timeout": 0})
    if not isinstance(updates, list):
        raise tg.DeliveryError("Telegram 没有返回可读取的更新列表", step="getUpdates", code="upstream")
    for update in updates:
        message = update.get("message") if isinstance(update, dict) else None
        if (not isinstance(message, dict) or message.get("text") != request["command"]
                or any(key in message for key in ("sender_chat", "forward_origin", "forward_date"))):
            continue
        at = message.get("date")
        sender, chat = message.get("from"), message.get("chat")
        if (type(at) is not int or not request["at"] - 30 <= at <= now + 30
                or not isinstance(sender, dict) or sender.get("is_bot") is not False
                or not isinstance(chat, dict)):
            continue
        user_id, chat_id = sender.get("id"), chat.get("id")
        if type(user_id) is not int or type(chat_id) is not int or not 0 < user_id < (1 << 52):
            continue
        if group and chat.get("type") in ("group", "supergroup") and str(user_id) == request["admin"] \
                and -(1 << 52) < chat_id < 0:
            return {"ok": True, "chat_id": str(chat_id)}
        if not group and chat.get("type") == "private" and chat_id == user_id:
            return {"ok": True, "admin_id": str(user_id)}
    if len(updates) == 100:
        return {"ok": False, "code": "updates_backlog",
                "error": "Telegram 待处理更新较多，未找到验证指令。可手动填写数字 ID，或使用专用 Bot"}
    return {"ok": False, "code": "not_found",
            "error": ("还没收到指定管理员在群里发送的指令。请确认 Bot 已入群，管理员用本人身份发送完整指令"
                      if group else "还没收到私聊指令。请先在 Bot 私聊中发送 /start，再发送完整指令")}
