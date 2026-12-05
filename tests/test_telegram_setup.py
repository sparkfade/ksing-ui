import unittest
from unittest.mock import patch

import telegram_reports as tg
import telegram_setup as setup


TOKEN = "987654321:fakeBotSecret_0123456789"
ADMIN = "7134567890"
GROUP = "-1001234567890"
AT = 1796440000
SECRET = "fixture-panel-secret"


def message(command, user_id, chat_id, kind, **extra):
    return {"message": {
        "text": command, "date": AT + 2, "from": {"id": user_id, "is_bot": False},
        "chat": {"id": chat_id, "type": kind}, **extra,
    }}


def channel_post(command, **extra):
    return {"channel_post": {
        "text": command, "date": AT + 2, "chat": {"id": int(GROUP), "type": "channel"},
        "sender_chat": {"id": int(GROUP), "type": "channel"}, **extra,
    }}


class TelegramSetupTests(unittest.TestCase):
    def setUp(self):
        self.settings = tg.config({"telegram_report": {"bot_token": TOKEN, "admin_id": ADMIN}})

    def issue(self, scope, **edits):
        with patch.object(tg, "get_bot_username", return_value="fixture_bot"):
            return setup.issue(SECRET, self.settings, {"scope": scope, **edits}, AT)

    def test_recognizes_private_sender_without_requiring_preconfigured_id(self):
        ticket = self.issue("admin", bot_token=TOKEN)
        self.assertTrue(ticket["command"].startswith("/ksing_setup@fixture_bot "))
        self.assertNotIn(TOKEN, str(ticket))
        updates = [
            message(ticket["command"], int(ADMIN), int(GROUP), "supergroup"),
            message(ticket["command"], int(ADMIN), int(ADMIN) + 1, "private"),
            message(ticket["command"], int(ADMIN), int(ADMIN), "private", date=AT - 60),
            message(ticket["command"], int(ADMIN), int(ADMIN), "private"),
        ]
        with patch.object(tg, "bot_api", return_value=updates) as api:
            result = setup.check(SECRET, self.settings, {"ticket": ticket["ticket"]}, AT + 3)
        self.assertEqual(result, {"ok": True, "admin_id": ADMIN})
        api.assert_called_once_with(TOKEN, "getUpdates", {"limit": 100, "timeout": 0})

    def test_only_the_configured_human_admin_can_identify_private_group(self):
        ticket = self.issue("group")
        code = ticket["command"]
        other = [
            message("/ksing_setup@fixture_bot wrong", int(ADMIN), int(GROUP), "group"),
            channel_post(code),
            message(code, int(ADMIN) + 1, int(GROUP), "supergroup"),
            message(code, int(ADMIN), int(GROUP), "channel"),
            message(code, int(ADMIN), int(ADMIN), "private"),
            message(code, int(ADMIN), int(GROUP), "supergroup", sender_chat={"id": int(GROUP)}),
            message(code, int(ADMIN), int(GROUP), "supergroup", forward_origin={"type": "hidden_user"}),
            message(code, int(ADMIN), int(GROUP), "supergroup", **{"from": {"id": int(ADMIN), "is_bot": True}}),
        ]
        body = {"ticket": ticket["ticket"]}
        with patch.object(tg, "bot_api", return_value=other):
            result = setup.check(SECRET, self.settings, body, AT + 3)
            self.assertEqual(result["code"], "not_found")
            self.assertNotIn("chat_id", result)
        for chat_id, kind in ((int(GROUP), "supergroup"), (-76543210, "group")):
            other.append(message(code, int(ADMIN), chat_id, kind))
            with patch.object(tg, "bot_api", return_value=other):
                result = setup.check(SECRET, self.settings, body, AT + 3)
                self.assertEqual(result, {"ok": True, "chat_id": str(chat_id)})
            other.pop()

    def test_channel_post_without_from_is_verified_by_channel_membership(self):
        pair = self.issue("channel")
        code = pair["command"]
        actual = channel_post(code, author_signature="custom signature")
        updates = [
            message(code, int(ADMIN), int(GROUP), "supergroup"),
            {"edited_channel_post": actual["channel_post"]},
            channel_post(code, forward_origin={"type": "channel"}),
            channel_post(code, date=AT - 60),
            channel_post(code, chat={"id": int(GROUP), "type": "supergroup"}),
            actual,
        ]
        for status in ("creator", "administrator"):
            member = {"status": status, "user": {"id": int(ADMIN), "is_bot": False}}
            with patch.object(tg, "bot_api", side_effect=[updates, member]) as api:
                result = setup.check(SECRET, self.settings, {"ticket": pair["ticket"]}, AT + 3)
            self.assertEqual(result, {"ok": True, "chat_id": GROUP})
            self.assertEqual([call.args for call in api.call_args_list], [
                (TOKEN, "getUpdates", {"limit": 100, "timeout": 0}),
                (TOKEN, "getChatMember", {"chat_id": int(GROUP), "user_id": int(ADMIN)}),
            ])

    def test_channel_signature_does_not_replace_membership_check(self):
        pair = self.issue("channel")
        post = channel_post(pair["command"], author_signature=ADMIN, **{
            "from": {"id": int(ADMIN), "is_bot": False},
        })
        body = {"ticket": pair["ticket"]}
        member = {"status": "member", "user": {"id": int(ADMIN), "is_bot": False}}
        with patch.object(tg, "bot_api", side_effect=[[post], member]):
            result = setup.check(SECRET, self.settings, body, AT + 3)
        self.assertEqual(result["code"], "channel_admin_required")
        self.assertNotIn("chat_id", result)
        with patch.object(tg, "bot_api", side_effect=[[post], {}]):
            with self.assertRaises(tg.DeliveryError) as error:
                setup.check(SECRET, self.settings, body, AT + 3)
        self.assertEqual(error.exception.step, "getChatMember")

    def test_channel_pairing_requires_the_configured_administrator(self):
        with self.assertRaises(ValueError):
            self.issue("channel", admin_id="")
        pair = self.issue("channel")
        with patch.object(tg, "bot_api") as api:
            with self.assertRaises(ValueError):
                setup.check(SECRET, self.settings, {"ticket": pair["ticket"], "admin_id": "42"}, AT + 3)
        api.assert_not_called()

    def test_private_post_links_are_normalized_without_fetching(self):
        link = "https://t.me/c/1234567890/42?single"
        with patch.object(tg, "bot_api") as api:
            cfg = tg.updated_config(self.settings, {"chat_id": link})
            self.assertEqual(cfg["chat_id"], GROUP)
            self.assertEqual(tg._chat("https://t.me/c/42/31"), "-1000000000042")
            for invalid in ("https://t.me/+invite", "https://t.me.example/c/1234/5",
                            "https://t.me@evil.example/c/1234/5", "https://t.me/c/997852516353/5"):
                with self.assertRaises(ValueError):
                    tg.updated_config(self.settings, {"chat_id": invalid})
            api.assert_not_called()
        with patch.object(tg, "get_bot_username", return_value="fixture_bot"), patch.object(tg, "send_message") as send:
            self.assertTrue(tg.send_test(self.settings, {"chat_id": link})["ok"])
            send.assert_called_once_with(TOKEN, GROUP, tg.TEST_MESSAGE)

    def test_rejects_expired_tampered_wrong_admin_and_wrong_bot_before_contacting_telegram(self):
        ticket = self.issue("group")["ticket"]
        with patch.object(tg, "bot_api") as bot:
            for value, now, secret in (
                ({"ticket": ticket}, AT + setup.TTL, SECRET),
                ({"ticket": "x" + ticket}, AT + 1, SECRET),
                ({"ticket": ticket + "\udcff"}, AT + 1, SECRET),
                ({"ticket": ticket}, AT + 1, "other-panel"),
                ({"ticket": ticket, "admin_id": str(int(ADMIN) + 1)}, AT + 1, SECRET),
                ({"ticket": ticket, "bot_token": "12345:someOtherFakeToken12345"}, AT + 1, SECRET),
            ):
                with self.assertRaises(ValueError):
                    setup.check(secret, self.settings, value, now)
            bot.assert_not_called()

    def test_config_uses_one_positive_admin_id_and_accepts_negative_recipients(self):
        legacy = tg.config({"telegram_report": {"bot_token": TOKEN, "chat_id": GROUP, "enabled": True}})
        self.assertTrue(legacy["enabled"])
        self.assertEqual(legacy["chat_id"], GROUP)
        for value in ("", GROUP, "+123", "01", "@admin", 123, [ADMIN], str(1 << 52)):
            with self.assertRaises(ValueError):
                tg.updated_config(legacy, {"admin_id": value})
        cfg = tg.updated_config(legacy, {"admin_id": ADMIN, "timezone": "UTC"})
        self.assertEqual(cfg["admin_id"], ADMIN)
        self.assertEqual(cfg["chat_id"], GROUP)
