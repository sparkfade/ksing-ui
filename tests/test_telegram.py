import json
import socket
import ssl
import tempfile
import unittest
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch

import sbtool
import telegram_reports as tg


TOKEN = "123456789:" + "testBotSecret_ABCDef123"
CHAT = "-1001234567890"


def stamp(day, hour=0, minute=0, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=timezone(timedelta(hours=8))).timestamp()


class TelegramReportTests(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.base = data.name
        self.paths = sbtool.paths(self.base)
        sbtool.save_servers(self.base, {"standard": {"name": "Standard"}, "premium": {
            "name": "Dual Stack", "traffic_multiplier_pct": 200, "ip_mode": "dual",
            "reported_ipv4": "192.0.2.10", "reported_ipv6": "2001:db8::10",
        }, "discount": {"name": "Discount", "traffic_multiplier_pct": 33}})

    def configure(self, at, **edits):
        raw = sbtool.load_json_strict(self.paths["settings"], {})
        with patch.object(tg.time, "time", return_value=at):
            raw["telegram_report"] = tg.updated_config(tg.config(raw), edits)
        sbtool.save_json(self.paths["settings"], raw)
        return raw["telegram_report"]

    def enable(self, at):
        return self.configure(at, enabled=True, chat_id=CHAT, admin_id="123456", bot_token=TOKEN, timezone="UTC")

    def report(self, node, stats, at, report_id="", epoch=""):
        return sbtool.add_traffic(self.base, node, stats, report_id, now=at, traffic_epoch=epoch)

    def test_user_rank_uses_charged_bytes_and_shows_actual_anonymized(self):
        self.report("standard", {"LegacyLarge": [0, 999999]}, stamp(4, 1))
        self.assertNotIn("telegram_daily", sbtool.load_traffic(self.base))

        since = stamp(4, 9, 30)
        self.enable(since)
        self.assertEqual(self.configure(stamp(4, 9, 45), send_time="09:00")["tracking_since"], since)
        self.report("standard", {"AlicePrivate": [2, 8], "AllenPrivate": [0, 220], "BravoPrivate": [221, 0],
                                 "DeltaPrivate": [0, 219], "GammaPrivate": [0, 218], "HotelPrivate": [0, 217],
                                 "JonPrivate": [0, 216], "_ShadowPrivate": [0, 215], "KayPrivate": [0, 214],
                                 "LexPrivate": [0, 213]}, stamp(4, 10))
        self.assertTrue(self.report("premium", {"AlicePrivate": [40, 70]}, stamp(4, 23), "batch"))
        self.assertFalse(self.report("premium", {"AlicePrivate": [40, 70]}, stamp(5), "batch"))
        sbtool.reset_user_usage(self.base, "AlicePrivate")
        self.report("standard", {"TodayOnly": [1000, 1000]}, stamp(5, 9))

        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 8, 59))
            send.assert_not_called()
            tg.publish_due(self.base, stamp(5, 9))
            tg.publish_due(self.base, stamp(5, 10))  # only persisted state guards repeat
            send.assert_called_once()
        bot, chat, text = send.call_args.args
        self.assertEqual((bot, chat), (TOKEN, CHAT))
        self.assertTrue(text.startswith("📊 每日流量报告\n日期：2026-12-04（UTC+8）\n"
                                        "总流量（实际）：2.02 KiB\n上行（实际）：263 B\n下行（实际）：1.77 KiB"))
        self.assertIn("部分数据", text)
        self.assertEqual([line for line in text.splitlines() if "｜计费" in line], [
            "1. A｜计费 230 B · 实际 120 B", "2. B｜计费 221 B · 实际 221 B",
            "3. A｜计费 220 B · 实际 220 B", "4. D｜计费 219 B · 实际 219 B",
            "5. G｜计费 218 B · 实际 218 B", "6. H｜计费 217 B · 实际 217 B",
            "7. J｜计费 216 B · 实际 216 B", "8. *｜计费 215 B · 实际 215 B",
        ])
        for name in ("AlicePrivate", "LegacyLarge", "TodayOnly", TOKEN, CHAT, "原始流量"):
            self.assertNotIn(name, text)
        self.assertEqual(tg.read_state(self.base)["status"], "sent")
        self.assertEqual(Path(self.base, tg.STATE_FILE).stat().st_mode & 0o777, 0o600)

    def test_midnight_and_one_am_report_the_same_previous_utc8_day(self):
        since = stamp(4, 20)
        self.enable(since)  # 节点告警时区使用 UTC，但日报固定东八区
        self.report("standard", {"Old": [999, 0]}, stamp(4, 23, 59, 59))
        self.report("standard", {"Start": [10, 0]}, stamp(5))  # inclusive start
        self.report("discount", {"Alpha": [1, 0]}, stamp(5, 23, 59, 57))  # < 1 billed byte
        self.report("discount", {"Alpha": [3, 0]}, stamp(5, 23, 59, 59))
        self.report("premium", {"Bravo": [0, 1024]}, stamp(6))  # exclusive end
        texts = []
        for hour in (0, 1):
            self.assertEqual(self.configure(stamp(6), send_time=f"{hour:02d}:00")["tracking_since"], since)
            with patch.object(tg, "send_message") as send:
                if hour:
                    tg.publish_due(self.base, stamp(6, hour) - 1)
                    send.assert_not_called()
                tg.publish_due(self.base, stamp(6, hour))
                send.assert_called_once()
                texts.append(send.call_args.args[2])
            self.assertEqual(tg.read_state(self.base)["report_date"], "2026-12-05")
            Path(self.base, tg.STATE_FILE).unlink()
        text = texts[0]
        self.assertEqual(texts, [text, text])
        self.assertIn("日期：2026-12-05（UTC+8）", text)
        self.assertIn("A｜计费 1 B · 实际 4 B", text)
        self.assertIn("S｜计费 10 B · 实际 10 B", text)
        self.assertNotIn("部分数据", text)
        self.assertNotIn("B｜", text)
        self.assertNotIn("O｜", text)
        self.report("standard", {"Charlie": [1, 0]}, stamp(7, 16))
        self.assertEqual(set(sbtool.load_traffic(self.base)["telegram_daily"]["calendar"]), {"2026-12-06", "2026-12-07"})

    def test_only_reenabling_restarts_tracking(self):
        since = stamp(4)
        self.enable(since)
        self.report("standard", {"Alpha": [6000, 0]}, stamp(4, 1))
        changed = self.configure(stamp(4, 8), timezone="Asia/Shanghai", user_rank_limit=3, node_rank_limit=5)
        self.assertEqual(changed["tracking_since"], since)
        self.configure(stamp(4, 9), enabled=False)
        self.report("standard", {"Bravo": [70, 0]}, stamp(4, 10))
        self.assertEqual(sbtool.load_traffic(self.base)["telegram_daily"]["since"], since)
        self.configure(stamp(4, 11), enabled=True)
        self.report("standard", {"Charlie": [80, 0]}, stamp(4, 12))
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 9))
        text = send.call_args.args[2]
        self.assertIn("部分数据", text)
        self.assertIn("C｜计费 80 B · 实际 80 B", text)
        self.assertNotIn("A｜", text)
        self.assertNotIn("B｜", text)

    def test_global_reset_removes_daily_totals_and_rejects_old_epoch(self):
        self.enable(stamp(4))
        self.report("standard", {"Alpha": [800, 0]}, stamp(4, 10))
        with patch.object(sbtool.time, "time", return_value=stamp(4, 12)):
            result = sbtool.reset_all_traffic(self.base)
        self.assertIn("telegram_daily", json.loads(Path(self.base, result["backup"]).read_text()))
        self.assertNotIn("telegram_daily", sbtool.load_traffic(self.base))
        with self.assertRaises(sbtool.TrafficEpochChanged):
            self.report("premium", {"Bravo": [0, 20]}, stamp(4, 13))
        epoch = sbtool.load_traffic(self.base)["traffic_epoch"]
        self.report("premium", {"Charlie": [0, 30]}, stamp(4, 14), epoch=epoch)
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 9))
        msg = send.call_args.args[2]
        self.assertIn("部分数据", msg)
        self.assertIn("C｜计费 60 B · 实际 30 B", msg)
        self.assertNotIn("A｜", msg)

    def test_confirmed_rejection_retries_but_uncertain_delivery_does_not(self):
        self.enable(stamp(4))
        with patch.object(tg, "send_message", side_effect=[tg.DeliveryError("limited", 900),
                                                          tg.DeliveryError("unconfirmed"), None]) as send:
            tg.publish_due(self.base, stamp(5, 9))
            self.assertEqual(tg.read_state(self.base)["status"], "retry")
            self.report("standard", {"Alpha": [90, 0]}, stamp(5, 9, 5))
            tg.publish_due(self.base, stamp(5, 9, 14))
            self.assertEqual(send.call_count, 1)
            tg.publish_due(self.base, stamp(5, 9, 15))
            self.assertEqual(tg.read_state(self.base)["status"], "unknown")
            self.assertEqual(send.call_args_list[0].args[2], send.call_args_list[1].args[2])
            tg.publish_due(self.base, stamp(5, 12))
            self.assertEqual(send.call_count, 2)
            tg.publish_due(self.base, stamp(6, 14))
            self.assertEqual(send.call_count, 3)
            self.assertEqual(tg.read_state(self.base)["date"], "2026-12-06")
            self.assertEqual(tg.read_state(self.base)["status"], "sent")

    def test_in_flight_record_survives_restart_without_resending(self):
        self.enable(stamp(4))
        for legacy in (False, True):
            record = {"date": "2026-12-04" if legacy else "2026-12-05", "at": stamp(5, 9), "status": "sending"}
            if not legacy:
                record["window_end"] = stamp(5, 9)
            sbtool.save_json(str(Path(self.base, tg.STATE_FILE)), record)
            with patch.object(tg, "send_message") as send:
                tg.publish_due(self.base, stamp(5, 10))
                send.assert_not_called()

    def test_legacy_report_totals_are_not_guessed_and_ledger_is_preserved(self):
        old_since = stamp(4)
        settings = self.enable(old_since)
        del settings["calendar_tracking"]
        settings["window_tracking"] = True
        sbtool.save_json(self.paths["settings"], {"telegram_report": settings, "panel_secret": "remain"})
        ledger_path = Path(self.paths["traffic"])
        sbtool.save_json(ledger_path, {
            "users": {"Alpha": {"up": 1234, "down": 0}}, "telegram_daily": {
                "since": old_since, "timezone": "UTC", "send_time": "09:00", "windows": {
                    "2026-12-04": {"legacy:Alpha:0": {"initial": "A", "billed": 1234}},
                },
            },
        })
        original = ledger_path.read_bytes()
        tg.prepare_daily_tracking(self.base, now=stamp(4, 8))
        tg.prepare_daily_tracking(self.base, now=stamp(4, 8, 15))  # restart preserves the new coverage
        self.assertEqual(ledger_path.read_bytes(), original)
        raw = sbtool.get_settings(self.base)
        self.assertEqual(raw["panel_secret"], "remain")
        self.assertEqual(raw["telegram_report"]["tracking_since"], stamp(4, 8))
        self.assertEqual(raw["telegram_report"]["chat_id"], CHAT)
        self.report("standard", {"Bravo": [20, 0]}, stamp(4, 8, 30))
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 9))
        text = send.call_args.args[2]
        self.assertIn("B｜计费 20 B · 实际 20 B", text)
        self.assertIn("部分数据", text)
        self.assertNotIn("A｜", text)
        self.assertEqual(sbtool.load_traffic(self.base)["users"]["Alpha"]["up"], 1234)

    def test_node_ranking_merges_dual_stack_and_limits_do_not_hide_summary_traffic(self):
        self.enable(stamp(5))
        self.configure(stamp(5, 1), user_rank_limit=1, node_rank_limit=2, send_time="01:00")
        self.report("standard", {"Bravo": [60, 60]}, stamp(5, 12))
        self.report("premium", {"Alpha": [40, 0]}, stamp(5, 13), "v4")
        self.report("premium", {"Alpha": [0, 35]}, stamp(5, 14), "v6")
        self.report("discount", {"Zed": [1, 0]}, stamp(5, 15))  # actual traffic even though billed is zero
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(6, 2))  # delayed dispatch
        text = send.call_args.args[2]
        self.assertIn("总流量（实际）：196 B\n上行（实际）：101 B\n下行（实际）：95 B", text)
        self.assertIn("用户流量排名 · 前 1 名", text)
        self.assertIn("1. A｜计费 150 B · 实际 75 B", text)
        self.assertNotIn("B｜", text)
        self.assertIn("节点流量排名 · 前 2 名", text)
        self.assertIn("1. Standard｜120 B · ↑ 60 B · ↓ 60 B", text)
        self.assertIn("2. Dual Stack｜75 B · ↑ 40 B · ↓ 35 B", text)
        self.assertEqual(text.count("Dual Stack"), 1)
        self.assertNotIn("Discount", text)


class TelegramTransportTests(unittest.TestCase):
    @patch.object(tg.http.client, "HTTPSConnection")
    def test_uses_official_https_api_and_plain_text(self, connect):
        conn = connect.return_value
        resp = conn.getresponse.return_value.__enter__.return_value
        resp.status, resp.read.return_value = 200, b'{"ok":true}'
        tg.send_message(TOKEN, CHAT, "测试")
        connect.assert_called_once_with("api.telegram.org", timeout=8)
        conn.connect.assert_called_once()
        args, request = conn.request.call_args
        self.assertEqual(args, ("POST", "/bot" + TOKEN + "/sendMessage"))
        self.assertEqual(json.loads(request["body"]), {
            "chat_id": int(CHAT), "text": "测试", "link_preview_options": {"is_disabled": True},
        })
        conn.close.assert_called_once()

    @patch.object(tg.http.client, "HTTPSConnection")
    def test_transport_errors_and_upstream_details_do_not_disclose_token(self, connect):
        conn = connect.return_value
        resp = conn.getresponse.return_value.__enter__.return_value
        resp.status = 429
        resp.read.return_value = json.dumps({
            "ok": False, "error_code": 429, "description": TOKEN, "parameters": {"retry_after": 900},
        }).encode()
        with self.assertRaises(tg.DeliveryError) as limited:
            tg.send_message(TOKEN, "@public_channel", "test")
        self.assertEqual(limited.exception.retry_in, 900)
        self.assertNotIn(TOKEN, str(limited.exception))
        conn.request.side_effect = TimeoutError(TOKEN)
        with self.assertRaises(tg.DeliveryError) as timed_out:
            tg.send_message(TOKEN, CHAT, "test")
        self.assertEqual(timed_out.exception.retry_in, 0)
        self.assertNotIn(TOKEN, str(timed_out.exception))
        conn.connect.side_effect = OSError(TOKEN)
        with self.assertRaises(tg.DeliveryError) as unreachable:
            tg.send_message(TOKEN, CHAT, "test")
        self.assertGreater(unreachable.exception.retry_in, 0)
        self.assertNotIn(TOKEN, str(unreachable.exception))

    @patch.object(tg.http.client, "HTTPSConnection")
    def test_distinguishes_network_bot_token_chat_permissions_and_group_migration(self, connect):
        conn = connect.return_value
        resp = conn.getresponse.return_value.__enter__.return_value
        for exc, expected in ((socket.gaierror(TOKEN), "dns"), (ssl.SSLError(TOKEN), "tls"), (OSError(TOKEN), "connect")):
            conn.connect.side_effect = exc
            with self.assertRaises(tg.DeliveryError) as bounced:
                tg.get_bot_username(TOKEN)
            self.assertEqual(bounced.exception.code, expected)
            self.assertEqual(bounced.exception.step, "getMe")
            self.assertNotIn(TOKEN, str(bounced.exception))
        conn.connect.side_effect = None
        cases = [
            ("getMe", 401, "Unauthorized", "invalid_token", {}),
            ("sendMessage", 400, "Bad Request: chat not found", "chat_not_found", {}),
            ("sendMessage", 403, "Forbidden: bot is not a member", "chat_permission", {}),
            ("sendMessage", 403, "Forbidden: bot was blocked by the user", "private_chat_unavailable", {}),
            ("sendMessage", 400, "group migrated", "chat_migrated", {"migrate_to_chat_id": int(CHAT)}),
            ("getUpdates", 409, "Conflict: can't use getUpdates method while webhook is active", "updates_conflict", {}),
            ("getChatMember", 400, "Bad Request: member list is inaccessible", "channel_membership_unavailable", {}),
        ]
        for method, status, message, expected, parameters in cases:
            resp.status = status
            resp.read.return_value = json.dumps({
                "ok": False, "error_code": status, "description": message + " " + TOKEN, "parameters": parameters,
            }).encode()
            with self.assertRaises(tg.DeliveryError) as rejected:
                tg.bot_api(TOKEN, method, {})
            view = rejected.exception.view()
            self.assertEqual(view["code"], expected)
            self.assertEqual(view["step"], method)
            self.assertNotIn(TOKEN, view["error"])
            self.assertEqual(view.get("migrate_to_chat_id"), str(CHAT) if expected == "chat_migrated" else None)
        resp.status, resp.read.return_value = 502, b"<html>Error</html>"
        with self.assertRaises(tg.DeliveryError) as upstream:
            tg.send_message(TOKEN, CHAT, "test")
        self.assertEqual(upstream.exception.code, "upstream")
        self.assertEqual(upstream.exception.retry_in, 0)
