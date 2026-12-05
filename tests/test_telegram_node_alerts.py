import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

import sbtool
import telegram_node_alerts as alerts
import telegram_reports as tg


TOKEN = "123456789:unit-test-bot-token-abcd123"
CHAT = "-1001234567890"
AT = 1796432400


class TelegramNodeAlertTests(unittest.TestCase):
    def setUp(self):
        d = tempfile.TemporaryDirectory()
        self.addCleanup(d.cleanup)
        self.base = d.name
        self.settings = sbtool.paths(d.name)["settings"]
        self.primary = {"name": "HK\n南区", "token_hash": "a" * 64, "enabled": True}
        p = patch.object(tg, "send_message")
        self.send = p.start()
        self.addCleanup(p.stop)

    def configure(self, at=AT, **edits):
        existing = sbtool.load_json_strict(self.settings, {})
        with patch.object(tg.time, "time", return_value=at):
            cfg = tg.updated_config(tg.config(existing), edits)
        sbtool.save_json(self.settings, {"telegram_report": cfg})
        return cfg

    def enable(self):
        return self.configure(alerts_enabled=True, bot_token=TOKEN, admin_id="123456", chat_id=CHAT, timezone="UTC")

    def poll(self, now, **servers):
        sbtool.save_servers(self.base, servers)
        alerts.publish_alerts(self.base, now)

    def messages(self):
        return [call.args[2] for call in self.send.call_args_list]

    def test_offline_and_recovery_transitions_only_once_and_never_for_unmanaged_nodes(self):
        self.poll(AT, hk={**self.primary, "last_seen": AT})
        self.assertFalse(Path(self.base, alerts.STATE_FILE).exists())
        self.assertFalse(self.enable()["enabled"])  # 告警独立于日报
        unmanaged = {
            "uninstalled": {"name": "UNINSTALLED", "last_seen": AT},
            "disabled": {**self.primary, "name": "DISABLED", "enabled": False, "last_seen": AT},
            "new": {**self.primary, "name": "NEW"},
            "already_lost": {**self.primary, "name": "OLD", "last_seen": AT - 500},
        }
        hk = {**self.primary, "last_seen": AT}
        self.poll(AT, hk=hk, **unmanaged)
        self.poll(AT + 119, hk=hk, **unmanaged)
        self.send.assert_not_called()
        self.poll(AT + 120, hk=hk, **unmanaged)
        self.poll(AT + 135, hk=hk, **unmanaged)
        self.assertEqual(len(self.messages()), 1)
        unmanaged["new"]["last_seen"] = AT + 150  # 首次心跳只建立基准
        self.poll(AT + 150, hk={**hk, "last_seen": AT + 150}, **unmanaged)
        self.poll(AT + 165, hk={**hk, "last_seen": AT + 165}, **unmanaged)
        down, up = self.messages()
        self.assertIn("节点离线：HK 南区", down)
        self.assertIn("节点恢复在线：HK 南区", up)
        for text in (down, up):
            for private in ("UNINSTALLED", "DISABLED", "NEW", "OLD", self.primary["token_hash"]):
                self.assertNotIn(private, text)
        self.assertEqual(alerts.last_attempt(self.base)["status"], "sent")
        self.assertEqual(Path(self.base, alerts.STATE_FILE).stat().st_mode & 0o777, 0o600)

    def test_core_requires_sustained_fresh_samples_and_offline_is_not_core_failure(self):
        self.enable()

        def sample(at, running, since, core_at=None):
            self.poll(AT + at, hk={**self.primary, "last_seen": AT + at, "sb_running": running,
                                   "sb_running_since": AT + since,
                                   "sb_running_at": AT + (at if core_at is None else core_at)})

        sample(0, True, -40)
        sample(15, False, 15)
        sample(45, False, 15, core_at=15)  # 只有一次失败报告，拉配置/心跳仍在线
        sample(60, True, 55)
        sample(90, False, 85)
        self.send.assert_not_called()
        sample(115, False, 85)
        sample(130, False, 85)
        sample(145, True, 140)
        sample(170, True, 140)
        self.assertEqual(len(self.messages()), 2)
        self.assertIn("核心停止", self.messages()[0])
        self.assertIn("核心恢复", self.messages()[1])
        self.poll(AT + 290, hk={**self.primary, "last_seen": AT + 170, "sb_running": False,
                              "sb_running_since": AT + 50, "sb_running_at": AT + 165})
        self.assertIn("节点离线", self.messages()[2])
        self.assertNotIn("核心停止", self.messages()[2])

    def test_failed_batches_can_retry_outcomes_unknown_are_not_duplicated(self):
        self.enable()
        a = {**self.primary, "last_seen": AT}
        b = {**a, "name": "东京"}
        self.poll(AT, hk=a, jp=b)
        self.send.side_effect = [tg.DeliveryError("limited", 300), tg.DeliveryError("uncertain"), None]
        self.poll(AT + 120, hk=a, jp=b)
        self.assertEqual(alerts.last_attempt(self.base)["count"], 2)
        self.assertEqual(alerts.last_attempt(self.base)["status"], "retry")
        self.poll(AT + 270, hk=a, jp=b)
        self.assertEqual(len(self.messages()), 1)
        self.poll(AT + 420, hk=a, jp=b)
        self.assertEqual(alerts.last_attempt(self.base)["status"], "unknown")
        self.assertEqual(self.messages()[0], self.messages()[1])
        self.poll(AT + 435, hk=a, jp=b)
        self.assertEqual(len(self.messages()), 2)
        self.poll(AT + 450, hk={**a, "last_seen": AT + 450}, jp=b)
        self.assertEqual(len(self.messages()), 3)
        self.assertIn("节点恢复在线", self.messages()[2])
        self.assertNotIn("节点离线", self.messages()[2])

    def test_pending_is_dropped_for_disabled_deleted_or_reinstalled_nodes(self):
        self.enable()
        a = {**self.primary, "last_seen": AT}
        self.poll(AT, hk=a, jp=a, us=a)
        self.send.side_effect = tg.DeliveryError("limited", 300)
        self.poll(AT + 120, hk=a, jp=a, us=a)
        self.assertEqual(alerts.last_attempt(self.base)["count"], 3)
        self.poll(AT + 420, hk={**a, "enabled": False}, jp={**a, "token_hash": "b" * 64})
        self.assertEqual(len(self.messages()), 1)
        self.assertEqual(alerts.last_attempt(self.base)["status"], "discarded")

    def test_changing_chat_clears_pending_without_announcing_initial_state(self):
        self.enable()
        a = {**self.primary, "last_seen": AT}
        self.poll(AT, hk=a)
        self.send.side_effect = [tg.DeliveryError("limited", 300), None]
        self.poll(AT + 120, hk=a)
        self.configure(AT + 200, chat_id="@new_channel")
        self.poll(AT + 420, hk=a)
        self.assertEqual(len(self.messages()), 1)
        self.poll(AT + 435, hk={**a, "last_seen": AT + 435})
        self.assertEqual(self.send.call_args.args[1], "@new_channel")
        self.assertIn("节点恢复在线", self.messages()[1])

    def test_expired_alerts_are_not_delivered(self):
        self.enable()
        a = {**self.primary, "last_seen": AT}
        self.poll(AT, hk=a)
        self.send.side_effect = tg.DeliveryError("limited", alerts.QUEUE_TTL)
        self.poll(AT + 120, hk=a)
        self.poll(AT + 120 + alerts.QUEUE_TTL, hk=a)
        self.assertEqual(alerts.last_attempt(self.base)["status"], "discarded")
        self.send.assert_called_once()
