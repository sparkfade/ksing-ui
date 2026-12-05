import json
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
        return self.configure(at, enabled=True, chat_id=CHAT, bot_token=TOKEN, timezone="UTC")

    def report(self, node, stats, at, report_id="", epoch=""):
        return sbtool.add_traffic(self.base, node, stats, report_id, now=at, traffic_epoch=epoch)

    def test_top_eight_are_ranked_only_on_charged_bytes_and_anonymized(self):
        self.report("standard", {"LegacyLarge": [0, 999999]}, stamp(4, 1))
        self.assertNotIn("telegram_daily", sbtool.load_traffic(self.base))

        since = stamp(4, 8)
        self.enable(since)
        self.assertEqual(self.configure(stamp(4, 9), send_time="09:00")["tracking_since"], since)
        self.report("standard", {"AlicePrivate": [2, 8], "AllenPrivate": [0, 220], "BravoPrivate": [221, 0],
                                 "DeltaPrivate": [0, 219], "GammaPrivate": [0, 218], "HotelPrivate": [0, 217],
                                 "JonPrivate": [0, 216], "_ShadowPrivate": [0, 215], "KayPrivate": [0, 214],
                                 "LexPrivate": [0, 213]}, stamp(4, 10))
        self.assertTrue(self.report("premium", {"AlicePrivate": [40, 70]}, stamp(4, 23), "batch"))
        self.assertFalse(self.report("premium", {"AlicePrivate": [40, 70]}, stamp(5), "batch"))
        sbtool.reset_user_usage(self.base, "AlicePrivate")
        self.report("standard", {"TodayOnly": [1000, 1000]}, stamp(5))

        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 8, 59))
            send.assert_not_called()
            tg.publish_due(self.base, stamp(5, 9))
            tg.publish_due(self.base, stamp(5, 10))  # only persisted state guards repeat
            send.assert_called_once()
        bot, chat, text = send.call_args.args
        self.assertEqual((bot, chat), (TOKEN, CHAT))
        self.assertIn("2026-12-04（UTC）", text)
        self.assertIn("部分数据", text)
        self.assertEqual([line for line in text.splitlines() if "｜" in line], [
            "1. A｜230 B", "2. B｜221 B", "3. A｜220 B", "4. D｜219 B", "5. G｜218 B",
            "6. H｜217 B", "7. J｜216 B", "8. *｜215 B",
        ])
        for name in ("AlicePrivate", "LegacyLarge", "TodayOnly", TOKEN, CHAT, "原始流量"):
            self.assertNotIn(name, text)
        self.assertEqual(tg.read_state(self.base)["status"], "sent")
        self.assertEqual(Path(self.base, tg.STATE_FILE).stat().st_mode & 0o777, 0o600)

    def test_local_day_boundary_and_pruning_follow_configured_timezone(self):
        self.configure(stamp(3, 16), enabled=True, chat_id=CHAT, bot_token=TOKEN, timezone="Asia/Shanghai")
        self.report("discount", {"Alpha": [1, 0]}, stamp(4, 15, 59, 57))  # < 1 billed byte
        self.report("discount", {"Alpha": [3, 0]}, stamp(4, 15, 59, 59))
        self.report("premium", {"Bravo": [0, 1024]}, stamp(4, 16))  # next local day
        self.assertEqual(sbtool.load_traffic(self.base)["telegram_daily"]["days"], {
            "2026-12-04": {"legacy:Alpha:0": {"initial": "A", "billed": 1}},
            "2026-12-05": {"legacy:Bravo:0": {"initial": "B", "billed": 2048}},
        })
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 0, 59))
            send.assert_not_called()
            tg.publish_due(self.base, stamp(5, 1))
        text = send.call_args.args[2]
        self.assertIn("2026-12-04（Asia/Shanghai）", text)
        self.assertIn("A｜1 B", text)
        self.assertNotIn("部分数据", text)
        self.assertNotIn("B｜", text)
        self.report("standard", {"Charlie": [1, 0]}, stamp(5, 16))
        self.assertEqual(set(sbtool.load_traffic(self.base)["telegram_daily"]["days"]),
                         {"2026-12-05", "2026-12-06"})

    def test_timezone_change_and_reenable_start_fresh(self):
        self.enable(stamp(4))
        self.report("standard", {"Alpha": [6000, 0]}, stamp(4, 1))
        self.configure(stamp(4, 8), timezone="Asia/Shanghai")
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(4, 9))  # yesterday was not collected in the new timezone
            send.assert_not_called()
            tg.publish_due(self.base, stamp(5, 1))  # partial, excludes old timezone bucket
            self.assertIn("部分数据", send.call_args.args[2])
            self.assertIn("当日无计费流量", send.call_args.args[2])
        self.configure(stamp(5, 2), enabled=False)
        self.report("standard", {"Bravo": [70, 0]}, stamp(5, 3))
        self.assertEqual(sbtool.load_traffic(self.base)["telegram_daily"]["timezone"], "UTC")
        self.configure(stamp(5, 4), enabled=True)
        self.report("standard", {"Charlie": [80, 0]}, stamp(5, 5))
        days = sbtool.load_traffic(self.base)["telegram_daily"]["days"]
        self.assertEqual(days, {"2026-12-05": {"legacy:Charlie:0": {"initial": "C", "billed": 80}}})

    def test_global_reset_removes_daily_totals_and_rejects_old_epoch(self):
        self.enable(stamp(4))
        self.report("standard", {"Alpha": [800, 0]}, stamp(4, 2))
        with patch.object(sbtool.time, "time", return_value=stamp(4, 6)):
            result = sbtool.reset_all_traffic(self.base)
        self.assertIn("telegram_daily", json.loads(Path(self.base, result["backup"]).read_text()))
        self.assertNotIn("telegram_daily", sbtool.load_traffic(self.base))
        with self.assertRaises(sbtool.TrafficEpochChanged):
            self.report("premium", {"Bravo": [0, 20]}, stamp(4, 7))
        epoch = sbtool.load_traffic(self.base)["traffic_epoch"]
        self.report("premium", {"Charlie": [0, 30]}, stamp(4, 8), epoch=epoch)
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
            tg.publish_due(self.base, stamp(5, 9, 14))
            self.assertEqual(send.call_count, 1)
            tg.publish_due(self.base, stamp(5, 9, 15))
            self.assertEqual(tg.read_state(self.base)["status"], "unknown")
            tg.publish_due(self.base, stamp(5, 12))
            self.assertEqual(send.call_count, 2)
            tg.publish_due(self.base, stamp(6, 14))
            self.assertEqual(send.call_count, 3)
            self.assertEqual(tg.read_state(self.base)["date"], "2026-12-05")
            self.assertEqual(tg.read_state(self.base)["status"], "sent")

    def test_in_flight_record_survives_restart_without_resending(self):
        self.enable(stamp(4))
        sbtool.save_json(str(Path(self.base, tg.STATE_FILE)), {"date": "2026-12-04", "at": stamp(5, 9),
                                                           "status": "sending"})
        with patch.object(tg, "send_message") as send:
            tg.publish_due(self.base, stamp(5, 10))
            send.assert_not_called()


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
