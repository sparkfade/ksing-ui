import json
import socket
import ssl
import tempfile
import unittest
from datetime import datetime, timezone
from pathlib import Path
from unittest.mock import patch

import sbtool
import telegram_reports as tg


TOKEN = "123456789:" + "testBotSecret_ABCDef123"
CHAT = "-1001234567890"


def stamp(day, hour=0, minute=0, second=0):
    return datetime(2026, 12, day, hour, minute, second, tzinfo=timezone.utc).timestamp()


class TelegramReportTests(unittest.TestCase):
    def setUp(self):
        data = tempfile.TemporaryDirectory()
        self.addCleanup(data.cleanup)
        self.base = data.name
        self.paths = sbtool.paths(self.base)
        sbtool.save_servers(self.base, {"standard": {}, "premium": {"traffic_multiplier_pct": 200},
                                       "discount": {"traffic_multiplier_pct": 33}})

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

    def test_top_eight_are_ranked_only_on_charged_bytes_and_anonymized(self):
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
        self.assertIn("2026-12-04 09:00+00:00 → 2026-12-05 09:00+00:00", text)
        self.assertIn("部分数据", text)
        self.assertEqual([line for line in text.splitlines() if "｜" in line], [
            "1. A｜230 B", "2. B｜221 B", "3. A｜220 B", "4. D｜219 B", "5. G｜218 B",
            "6. H｜217 B", "7. J｜216 B", "8. *｜215 B",
        ])
        for name in ("AlicePrivate", "LegacyLarge", "TodayOnly", TOKEN, CHAT, "原始流量"):
            self.assertNotIn(name, text)
        self.assertEqual(tg.read_state(self.base)["status"], "sent")
        self.assertEqual(Path(self.base, tg.STATE_FILE).stat().st_mode & 0o777, 0o600)

    def test_previous_24h_uses_half_open_bounds_in_configured_timezone(self):
        self.configure(stamp(3, 16), enabled=True, chat_id=CHAT, admin_id="123456", bot_token=TOKEN, timezone="Asia/Shanghai")
        self.report("standard", {"Old": [999, 0]}, stamp(4, 0, 59, 59))
        self.report("standard", {"Start": [10, 0]}, stamp(4, 1))  # inclusive start
        self.report("discount", {"Alpha": [1, 0]}, stamp(5, 0, 59, 57))  # < 1 billed byte
        self.report("discount", {"Alpha": [3, 0]}, stamp(5, 0, 59, 59))
        self.report("premium", {"Bravo": [0, 1024]}, stamp(5, 1))  # exclusive end
        self.assertEqual(sbtool.load_traffic(self.base)["telegram_daily"]["windows"], {
            "2026-12-04": {"legacy:Old:0": {"initial": "O", "billed": 999}},
            "2026-12-05": {"legacy:Alpha:0": {"initial": "A", "billed": 1},
                           "legacy:Start:0": {"initial": "S", "billed": 10}},
            "2026-12-06": {"legacy:Bravo:0": {"initial": "B", "billed": 2048}},
        })
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 0, 59))
            send.assert_not_called()
            tg.publish_due(self.base, stamp(5, 3))  # the panel missed the scheduled time
        text = send.call_args.args[2]
        self.assertIn("2026-12-04 09:00+08:00 → 2026-12-05 09:00+08:00", text)
        self.assertIn("A｜1 B", text)
        self.assertIn("S｜10 B", text)
        self.assertNotIn("部分数据", text)
        self.assertNotIn("B｜", text)
        self.assertNotIn("O｜", text)
        self.report("standard", {"Charlie": [1, 0]}, stamp(6, 16))
        self.assertEqual(set(sbtool.load_traffic(self.base)["telegram_daily"]["windows"]), {"2026-12-06", "2026-12-07"})

    def test_timezone_change_and_reenable_start_fresh(self):
        self.enable(stamp(4))
        self.report("standard", {"Alpha": [6000, 0]}, stamp(4, 1))
        self.configure(stamp(4, 8), timezone="Asia/Shanghai")
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(4, 9))  # the window ended before the setting change
            send.assert_not_called()
            tg.publish_due(self.base, stamp(5, 1))  # partial, excludes old timezone bucket
            self.assertIn("部分数据", send.call_args.args[2])
            self.assertIn("该窗口内无计费流量", send.call_args.args[2])
        self.configure(stamp(5, 2), enabled=False)
        self.report("standard", {"Bravo": [70, 0]}, stamp(5, 3))
        self.assertEqual(sbtool.load_traffic(self.base)["telegram_daily"]["timezone"], "UTC")
        self.configure(stamp(5, 4), enabled=True)
        self.report("standard", {"Charlie": [80, 0]}, stamp(5, 5))
        windows = sbtool.load_traffic(self.base)["telegram_daily"]["windows"]
        self.assertEqual(windows, {"2026-12-06": {"legacy:Charlie:0": {"initial": "C", "billed": 80}}})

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
        self.assertIn("C｜60 B", msg)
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

    def test_old_natural_day_totals_are_not_guessed_or_overwrite_traffic(self):
        old_since = stamp(4)
        settings = self.enable(old_since)
        del settings["window_tracking"]
        sbtool.save_json(self.paths["settings"], {"telegram_report": settings, "panel_secret": "remain"})
        ledger_path = Path(self.paths["traffic"])
        sbtool.save_json(ledger_path, {
            "users": {"Alpha": {"up": 1234, "down": 0}}, "telegram_daily": {
                "since": old_since, "timezone": "UTC", "days": {
                    "2026-12-04": {"legacy:Alpha:0": {"initial": "A", "billed": 1234}},
                },
            },
        })
        original = ledger_path.read_bytes()
        tg.prepare_window_tracking(self.base, now=stamp(5, 8))
        tg.prepare_window_tracking(self.base, now=stamp(5, 8, 15))  # restart preserves the new coverage
        self.assertEqual(ledger_path.read_bytes(), original)
        raw = sbtool.get_settings(self.base)
        self.assertEqual(raw["panel_secret"], "remain")
        self.assertEqual(raw["telegram_report"]["tracking_since"], stamp(5, 8))
        self.assertEqual(raw["telegram_report"]["chat_id"], CHAT)
        self.report("standard", {"Bravo": [20, 0]}, stamp(5, 8, 30))
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 9))
        text = send.call_args.args[2]
        self.assertIn("B｜20 B", text)
        self.assertIn("部分数据", text)
        self.assertNotIn("A｜", text)
        self.assertEqual(sbtool.load_traffic(self.base)["users"]["Alpha"]["up"], 1234)

    def test_changing_send_time_starts_a_new_window_without_reusing_old_buckets(self):
        self.enable(stamp(4))
        self.report("standard", {"Alpha": [30, 0]}, stamp(5, 8))
        self.configure(stamp(5, 8, 30), send_time="10:25")
        self.report("standard", {"Bravo": [20, 0]}, stamp(5, 8, 45))
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 10, 24, 59))
            send.assert_not_called()
            tg.publish_due(self.base, stamp(5, 10, 25))
        text = send.call_args.args[2]
        self.assertIn("2026-12-04 10:25+00:00 → 2026-12-05 10:25+00:00", text)
        self.assertIn("部分数据", text)
        self.assertIn("B｜20 B", text)
        self.assertNotIn("A｜", text)

    def test_dst_shift_uses_exact_24_elapsed_hours(self):
        def march(day, hour, minute=0):
            return datetime(2026, 3, day, hour, minute, tzinfo=timezone.utc).timestamp()

        self.configure(march(6, 12), enabled=True, chat_id=CHAT, admin_id="123456",
                       bot_token=TOKEN, timezone="America/New_York")
        self.report("standard", {"Before": [5, 0]}, march(7, 12, 59))
        self.report("standard", {"Overlap": [10, 0]}, march(7, 13))
        self.report("standard", {"Today": [8, 0]}, march(7, 14))
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, march(7, 14))
            tg.publish_due(self.base, march(8, 13))
        first, second = (call.args[2] for call in send.call_args_list)
        self.assertIn("B｜5 B", first)
        self.assertIn("O｜10 B", first)
        self.assertNotIn("T｜", first)
        self.assertIn("2026-03-07 08:00-05:00 → 2026-03-08 09:00-04:00", second)
        self.assertIn("O｜10 B", second)
        self.assertIn("T｜8 B", second)
        self.assertNotIn("B｜", second)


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
