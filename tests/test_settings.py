import base64
import copy
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import tempfile
import threading
import unittest
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import patch

import access_logs
import sbtool
import server
import subscription_templates
import telegram_node_alerts
import telegram_reports


class SettingsHTTPTests(unittest.TestCase):
    SID = "abcd1234"
    NODE_TOKEN = "a" * 64
    SUB_TOKEN = "test-subscription-token"

    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = tmp.name
        self.addCleanup(patch.stopall)
        patch.object(server, "BASE", tmp.name).start()
        patch.object(server, "_BUNDLE_CACHE", {}).start()
        patch.object(server, "_KEY_CACHE", {"at": 0.0, "key": None}).start()
        patch.object(server, "LOGIN_FAILS", {}).start()
        patch.object(server, "_LIVE_USERS", {}).start()
        patch.object(server, "_CONNECTION_JOBS", {}).start()
        paths = sbtool.paths(self.base)
        sbtool.save_json(paths["settings"], {
            "admin_pass_hash": sbtool.hash_password("a-strong-test-password"),
            "panel_secret": "unit-test-secret",
        })
        user = self.user_record()
        sbtool.save_users(self.base, {"alice": user})
        sbtool.save_servers(self.base, {self.SID: {
            "name": "selector", "token_hash": sbtool.hash_server_token(self.NODE_TOKEN),
            "port": 443, "ip_mode": "ipv4", "cert_mode": "selfip",
            "reported_ipv4": "192.0.2.10",
        }})
        s = sbtool.get_settings(self.base)
        self.admin = server.make_token("admin", "admin", server.admin_ver(s))
        self.user = server.make_token("user", "alice", server.user_ver(user))
        self.sub = "/sub/" + self.SUB_TOKEN
        self.httpd = server.LimitedHTTPServer(("127.0.0.1", 0), server.Handler)
        self.addCleanup(self.httpd.server_close)
        t = threading.Thread(target=self.httpd.serve_forever, kwargs={"poll_interval": 0.01}, daemon=True)
        t.start()
        self.addCleanup(t.join, 5)
        self.addCleanup(self.httpd.shutdown)

    def user_record(self):
        return {"password": "test-proxy-password", "token": self.SUB_TOKEN,
                "panel_password_hash": sbtool.hash_password("test-user-password")}

    def request(self, method, path, *, token=None, body=None, headers=None):
        headers = dict(headers or {})
        if token:
            headers["Authorization"] = "Bearer " + token
        if body is not None:
            headers["Content-Type"] = "application/json"
            body = json.dumps(body)
        conn = http.client.HTTPConnection(*self.httpd.server_address, timeout=5)
        try:
            conn.request(method, path, body, headers)
            resp = conn.getresponse()
            return resp.status, dict(resp.getheaders()), resp.read().decode("utf-8")
        finally:
            conn.close()

    def save_settings(self, **values):
        return self.request("PUT", "/api/settings", body=values, token=self.admin)

    def presence_report(self, token, **fields):
        status, _, data = self.request("POST", "/agent/report", token=token, body={"stats": {}, **fields})
        self.assertEqual(status, 200)
        self.assertTrue(json.loads(data)["accounted"])

    def status_of_alice(self):
        status, _, data = self.request("GET", "/api/users/status", token=self.admin)
        self.assertEqual(status, 200)
        return json.loads(data)["alice"]["status"]

    def test_online_requires_a_fresh_open_connection_on_an_assigned_node(self):
        second = "b" * 64
        nodes = sbtool.load_servers(self.base)
        nodes["abcd5678"] = {**nodes[self.SID], "token_hash": sbtool.hash_server_token(second),
                             "users_mode": "none"}
        sbtool.save_servers(self.base, nodes)
        self.presence_report(self.NODE_TOKEN, stats={"alice": [13, 0]})  # 流量或面板登录不能证明在线
        self.presence_report(second, online_users=["alice"])
        self.assertEqual(self.status_of_alice(), "offline")
        self.presence_report(self.NODE_TOKEN, online_users=["alice", "alice"])
        self.assertEqual(self.status_of_alice(), "online")
        self.assertEqual(self.request("PUT", "/api/servers/abcd5678", token=self.admin,
                                      body={"users_mode": "selected", "users": ["alice"]})[0], 200)
        self.presence_report(self.NODE_TOKEN, online_users=[])
        self.assertEqual(self.status_of_alice(), "offline")  # 新分配不能沿用节点未获授权时的上报
        self.presence_report(self.NODE_TOKEN, online_users=["alice"])
        self.presence_report(second, online_users=["alice"])
        self.presence_report(self.NODE_TOKEN, online_users=[])
        self.assertEqual(self.status_of_alice(), "online")
        self.presence_report(second, sb_running=False)
        self.assertEqual(self.status_of_alice(), "offline")
        self.presence_report(self.NODE_TOKEN, online_users=["alice"])
        self.presence_report(self.NODE_TOKEN, online_users=[])
        self.assertEqual(self.status_of_alice(), "offline")

        now = server.time.time()
        self.presence_report(self.NODE_TOKEN, online_users=["alice"])
        with patch.object(server.time, "time", return_value=now + 31):
            self.presence_report(self.NODE_TOKEN)  # 普通心跳不续期连接快照
            self.assertEqual(self.status_of_alice(), "offline")

    def test_admin_list_status_precedence_and_recovery(self):
        self.assertEqual(self.request("GET", "/api/users/status")[0], 401)
        self.assertEqual(self.request("GET", "/api/users/status", token=self.user)[0], 403)
        self.presence_report(self.NODE_TOKEN, online_users=["alice"], stats={"alice": [40, 60]})
        def check(expected, **edits):
            if edits:
                self.assertEqual(self.request("PUT", "/api/users/alice", token=self.admin, body=edits)[0], 200)
            listed = json.loads(self.request("GET", "/api/users", token=self.admin)[2])
            self.assertEqual(listed[0]["status"], expected)
            self.assertEqual(self.status_of_alice(), expected)
        check("online")
        check("exhausted", traffic_limit=100)
        check("expired", expire_at=1)
        check("disabled", enable=False)
        check("expired", enable=True)
        check("exhausted", expire_at=0)
        self.assertEqual(self.request("POST", "/api/users/alice/reset_usage", token=self.admin)[0], 200)
        self.presence_report(self.NODE_TOKEN, online_users=[])
        check("offline")

    def test_admin_user_rates_sum_connected_nodes_without_billing_and_ips_stay_in_detail(self):
        tok, sid = "b" * 64, "abcd5678"
        nodes = sbtool.load_servers(self.base)
        nodes[self.SID]["traffic_multiplier_pct"] = 200
        nodes[sid] = {**nodes[self.SID], "name": "second", "token_hash": sbtool.hash_server_token(tok),
                      "traffic_multiplier_pct": 100}
        sbtool.save_servers(self.base, nodes)
        path = "/api/users/alice/usage"
        self.presence_report(self.NODE_TOKEN, stats={"alice": [70, 120]}, online_users=["alice"],
                             user_rates={"alice": [7.5, 12], "notAssigned": [100, 100]},
                             agent_update_https=True, client_ips={"alice": [
                                 "192.0.2.3", "::ffff:192.0.2.3", "2001:0db8::1", "invalid",
                             ], "notAssigned": ["192.0.2.99"]})
        self.presence_report(tok, online_users=["alice"])  # 老 Agent 只上报存在连接
        def read(url):
            code, headers, data = self.request("GET", url, token=self.admin)
            self.assertEqual(code, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            return json.loads(data)
        out = read("/api/users/status")["alice"]
        self.assertEqual(out["rate"], {"up": 7.5, "down": 12})
        self.assertTrue(out["rate_partial"])
        self.assertEqual(out["traffic"], {"up": 140, "down": 240})
        self.presence_report(tok, online_users=["alice"], user_rates={"alice": [2.5, 18]},
                             agent_update_https=False, client_ips={"alice": ["192.0.2.4"]})
        for out in (read("/api/users/status")["alice"], read("/api/users")[0]):
            self.assertEqual(out["rate"], {"up": 10, "down": 30})
            self.assertFalse(out["rate_partial"])
            self.assertNotIn("client_ips", out)
            self.assertNotIn("192.0.2.3", str(out))
        for token, expected in ((None, 401), (self.user, 403), (tok, 401)):
            self.assertEqual(self.request("GET", path, token=token)[0], expected)
        detail = {n["sid"]: n for n in read(path)["connected"]}
        self.assertEqual(detail[self.SID]["client_ips"], ["192.0.2.3", "2001:db8::1"])
        self.assertEqual(detail[self.SID]["rate"], {"up": 7.5, "down": 12})
        self.assertEqual(detail[sid]["client_ips"], [])
        self.assertEqual(detail[sid]["rate"], {"up": 2.5, "down": 18})
        self.assertNotIn("192.0.2.3", self.request("GET", "/api/me", token=self.user)[2])
        for file in ("servers", "traffic"):
            self.assertNotRegex(Path(sbtool.paths(self.base)[file]).read_text(), r"192\.0\.2\.3|2001:db8::1|client_ips")
        self.assertNotIn("notAssigned", server._LIVE_USERS[self.SID][1])

        self.presence_report(self.NODE_TOKEN, online_users=[], user_rates={"alice": [100, 100]},
                             agent_update_https=True, client_ips={"alice": ["192.0.2.3"]})
        self.assertEqual([n["sid"] for n in read(path)["connected"]], [sid])
        self.assertEqual(read("/api/users/status")["alice"]["rate"], {"up": 2.5, "down": 18})
        with patch.object(server.time, "time", return_value=server.time.time() + 45):
            self.assertEqual(read(path)["connected"], [])
            self.assertIsNone(read("/api/users/status")["alice"]["rate"])

    def test_live_ip_does_not_reappear_after_unassigning_or_recreating_an_account(self):
        path = "/api/users/alice/usage"
        def connections():
            return json.loads(self.request("GET", path, token=self.admin)[2])["connected"]
        def sample():
            self.presence_report(self.NODE_TOKEN, online_users=["alice"], agent_update_https=True,
                                 user_rates={"alice": [True, -1]}, client_ips={"alice": ["192.0.2.3"]})
        sample()
        self.assertEqual(connections()[0]["client_ips"], ["192.0.2.3"])
        self.assertIsNone(connections()[0]["rate"])
        for choice in ([], [self.SID]):
            self.assertEqual(self.request("PUT", "/api/users/alice/servers", token=self.admin,
                                          body={"servers": choice})[0], 200)
            self.assertEqual(connections(), [])
        sample()
        self.assertEqual(self.request("DELETE", "/api/users/alice", token=self.admin)[0], 200)
        self.assertEqual(self.request("POST", "/api/users", token=self.admin,
                                      body={"name": "alice"})[0], 200)
        self.assertEqual(connections(), [])

    def live_connection_row(self, letter="a", **fields):
        return {"id": f"{letter * 8}-{letter * 4}-4{letter * 3}-8{letter * 3}-{letter * 12}",
                "user": "alice", "site": "active.example", "client_ip": "192.0.2.3",
                "network": "tcp", "port": 443, "created_at": int(server.time.time() * 1000), "rate": [2.5, 7],
                **fields}

    def live_connection_report(self, token, rows, **fields):
        code, _, data = self.request("POST", "/agent/report", token=token, body={
            "stats": {}, "online_users": ["alice"], "agent_update_https": True, "sb_running": True,
            "live_connections": {"rows": rows, "truncated": []}, **fields,
        })
        self.assertEqual(code, 200)
        return json.loads(data)

    def test_live_connections_are_admin_only_transient_and_group_distinct_ip_rates_per_node(self):
        path = "/api/users/alice/connections"
        second, sid = "b" * 64, "abcd5678"
        nodes = sbtool.load_servers(self.base)
        nodes[sid] = {**nodes[self.SID], "name": "南区", "token_hash": sbtool.hash_server_token(second)}
        sbtool.save_servers(self.base, nodes)
        primary = [
            self.live_connection_row(),
            self.live_connection_row("b", client_ip="::ffff:192.0.2.3", site="another.example", rate=[3, 5]),
            self.live_connection_row("c", client_ip="2001:0db8::1", site="2001:db8::2", network="udp", rate=[0, 0]),
            self.live_connection_row("d", client_ip="2001:db8::1", site="https://bad.example/path", rate=None),
            self.live_connection_row("e", user="notAssigned", site="private.example"),
        ]
        self.live_connection_report(self.NODE_TOKEN, primary, stats={"alice": [1, 1]})
        self.live_connection_report(second, [primary[0]], agent_update_https=False)
        for token, expected in ((None, 401), (self.user, 403), (second, 401)):
            self.assertEqual(self.request("GET", path, token=token)[0], expected)
            self.assertEqual(self.request("POST", path + "/close", token=token, body={})[0], expected)
        code, headers, response = self.request("GET", path, token=self.admin)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        result = {node["sid"]: node for node in json.loads(response)["nodes"]}
        detail = result[self.SID]
        self.assertEqual(detail["sources"], [
            {"ip": "192.0.2.3", "count": 2, "partial": False, "rate": {"up": 5.5, "down": 12}},
            {"ip": "2001:db8::1", "count": 2, "partial": True, "rate": {"up": 0, "down": 0}},
        ])
        self.assertEqual(len(detail["connections"]), 4)
        self.assertIsNone(result[sid]["connections"])
        self.assertNotIn("bad.example", response)
        self.assertNotIn("private.example", response)
        for url in ("/api/users", "/api/users/status", "/api/users/alice/usage"):
            self.assertNotIn("active.example", self.request("GET", url, token=self.admin)[2])
        for key in ("traffic", "users", "servers", "settings"):
            self.assertNotIn("active.example", Path(sbtool.paths(self.base)[key]).read_text())
        self.assertFalse(Path(self.base, "access-logs.sqlite3").exists())
        with patch.object(server.time, "time", return_value=server.time.time() + 31):
            self.assertEqual(json.loads(self.request("GET", path, token=self.admin)[2])["nodes"], [])

    def test_close_jobs_reach_only_the_right_node_require_confirmation_and_expire(self):
        path = "/api/users/alice/connections"
        other, other_sid = "b" * 64, "abcd5678"
        nodes = sbtool.load_servers(self.base)
        nodes[other_sid] = {**nodes[self.SID], "token_hash": sbtool.hash_server_token(other)}
        sbtool.save_servers(self.base, nodes)
        row, remaining = self.live_connection_row(), self.live_connection_row("b")
        self.live_connection_report(self.NODE_TOKEN, [row, remaining])

        def close(sid, ident):
            return self.request("POST", path + "/close", token=self.admin, body={"sid": sid, "connection": ident})

        self.assertEqual(close(self.SID, "--all")[0], 400)
        self.assertEqual(close(other_sid, row["id"])[0], 409)
        status, _, data = close(self.SID, row["id"])
        self.assertEqual(status, 202)
        job = json.loads(data)
        self.assertEqual(job["status"], "queued")
        self.assertEqual(json.loads(close(self.SID, row["id"])[2])["request"], job["request"])
        self.assertNotIn("connection_actions", self.live_connection_report(other, [remaining]))
        self.assertNotIn("connection_actions", self.live_connection_report(self.NODE_TOKEN, [row, remaining],
                                                                           agent_update_https=False))
        out = self.live_connection_report(self.NODE_TOKEN, [row, remaining])
        self.assertEqual(out["connection_actions"],
                         [{"request": job["request"], "connection": row["id"], "user": "alice"}])
        self.assertNotIn("connection_actions", self.live_connection_report(self.NODE_TOKEN, [row, remaining]))
        for tok, expected in ((other, 200), (self.NODE_TOKEN, 200)):
            self.assertEqual(self.request("POST", "/agent/connection-results", token=tok,
                                          body={"results": [[job["request"], "closed"]]})[0], expected)
            result = json.loads(self.request("GET", path, token=self.admin)[2])
            self.assertEqual(result["actions"][0]["status"], "sent" if tok == other else "closed")
        live = next(node for node in result["nodes"] if node["sid"] == self.SID)
        self.assertEqual([c["id"] for c in live["connections"]], [remaining["id"]])
        self.assertEqual(close(self.SID, row["id"])[0], 409)

        status, _, _ = close(self.SID, remaining["id"])
        self.assertEqual(status, 202)
        self.live_connection_report(self.NODE_TOKEN, [remaining])
        with patch.object(server.time, "time", return_value=server.time.time() + 31):
            result = json.loads(self.request("GET", path, token=self.admin)[2])
            self.assertEqual(result["actions"][0]["status"], "unknown")
        self.assertEqual(self.request("PUT", "/api/users/alice/servers", token=self.admin,
                                      body={"servers": []})[0], 200)
        self.assertNotIn("connection_actions", self.live_connection_report(self.NODE_TOKEN, [remaining]))
        self.assertEqual(json.loads(self.request("GET", path, token=self.admin)[2]), {"nodes": [], "actions": []})

    def test_same_name_new_account_does_not_expose_or_manipulate_old_connection(self):
        path = "/api/users/alice/connections"
        old = self.live_connection_row(created_at=int(server.time.time() * 1000) - 1000)
        self.live_connection_report(self.NODE_TOKEN, [old])
        self.assertEqual(self.request("POST", path + "/close", token=self.admin,
                                      body={"sid": self.SID, "connection": old["id"]})[0], 202)
        self.assertEqual(self.request("DELETE", "/api/users/alice", token=self.admin)[0], 200)
        self.assertEqual(self.request("POST", "/api/users", token=self.admin, body={"name": "alice"})[0], 200)
        self.assertNotIn("connection_actions", self.live_connection_report(self.NODE_TOKEN, [old]))
        self.assertNotIn("active.example", self.request("GET", path, token=self.admin)[2])
        self.assertEqual(self.request("POST", path + "/close", token=self.admin,
                                      body={"sid": self.SID, "connection": old["id"]})[0], 409)

    def test_telegram_settings_and_delivery_test_are_admin_only_and_write_only(self):
        path = "/api/telegram"
        for method, url, body in (("GET", path, None), ("PUT", path, {}), ("POST", path + "/test", {}),
                                  ("POST", path + "/pair", {})):
            self.assertEqual(self.request(method, url, body=body)[0], 401)
            self.assertEqual(self.request(method, url, body=body, token=self.user)[0], 403)
        token = "987654321:" + "testBotSecret_0123456789"
        chat = "-1001234567890"
        admin_id = "7134567890"
        cfg = {"enabled": True, "bot_token": token, "admin_id": admin_id, "chat_id": chat,
               "timezone": "UTC", "send_time": "00:10", "user_rank_limit": 3, "node_rank_limit": 12}
        initial = json.loads(self.request("GET", path, token=self.admin)[2])
        self.assertFalse(initial["enabled"])
        self.assertFalse(initial["alerts_enabled"])
        self.assertEqual((initial["user_rank_limit"], initial["node_rank_limit"]), (8, 8))
        self.assertEqual(self.request("PUT", path, body={"alerts_enabled": True}, token=self.admin)[0], 400)
        for change in ({"chat_id": ""}, {"bot_token": "fake"}, {"timezone": "Not_A_Timezone"},
                       {"send_time": "24:30"}, {"enabled": "false"}, {"alerts_enabled": "false"},
                       {"admin_id": chat}, {"admin_id": "@fake_admin"}, {"admin_id": ""},
                       {"user_rank_limit": 0}, {"node_rank_limit": 21}, {"user_rank_limit": True},
                       {"node_rank_limit": "8"}, {"node_rank_limit": 1.5}):
            code, _, payload = self.request("PUT", path, body={**cfg, **change}, token=self.admin)
            self.assertEqual(code, 400)
            self.assertNotIn(token, payload)

        code, headers, payload = self.request("PUT", path, body=cfg, token=self.admin)
        self.assertEqual(code, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn(token, payload)
        self.assertTrue(json.loads(payload)["bot_token_set"])
        self.assertEqual(json.loads(payload)["send_time"], "00:10")
        self.assertEqual((json.loads(payload)["user_rank_limit"], json.loads(payload)["node_rank_limit"]), (3, 12))
        self.assertNotIn(token, self.request("GET", "/api/settings", token=self.admin)[2])
        self.assertNotIn(token, self.request("GET", path, token=self.admin)[2])
        self.assertNotIn(token, self.request("GET", "/agent/config", token=self.NODE_TOKEN)[2])
        cfg_path = Path(sbtool.paths(self.base)["settings"])
        original = cfg_path.read_bytes()
        self.assertEqual(cfg_path.stat().st_mode & 0o777, 0o600)
        with patch.object(telegram_reports, "get_bot_username", return_value="fixture_bot"), \
                patch.object(telegram_reports, "send_message") as send:
            self.assertEqual(self.request("POST", path + "/test", body={}, token=self.admin)[0], 200)
            send.assert_called_once_with(token, chat, telegram_reports.TEST_MESSAGE)
            send.reset_mock()
            self.assertEqual(self.request("POST", path + "/test", body={"chat_id": "@sample_channel"},
                                          token=self.admin)[0], 200)
            send.assert_called_once_with(token, "@sample_channel", telegram_reports.TEST_MESSAGE)
            send.reset_mock()
            status, _, response = self.request("POST", path + "/test", body={"target": "admin"}, token=self.admin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(response), {"ok": True, "bot_username": "fixture_bot", "target": "admin"})
            send.assert_called_once_with(token, admin_id, telegram_reports.TEST_MESSAGE)
            send.side_effect = telegram_reports.DeliveryError("找不到聊天", 300, code="chat_not_found")
            status, _, response = self.request("POST", path + "/test", body={}, token=self.admin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(response), {"ok": False, "error": "找不到聊天",
                                                    "step": "sendMessage", "code": "chat_not_found"})
        with patch.object(telegram_reports, "get_bot_username", side_effect=telegram_reports.DeliveryError(
                "中控无法连接", 300, step="getMe", code="connect")), patch.object(telegram_reports, "send_message") as send:
            status, _, response = self.request("POST", path + "/test", body={}, token=self.admin)
            self.assertEqual(status, 200)
            self.assertEqual(json.loads(response)["step"], "getMe")
            send.assert_not_called()
        self.assertEqual(cfg_path.read_bytes(), original)
        self.assertIsNone(json.loads(self.request("GET", path, token=self.admin)[2])["last_attempt"])

        self.presence_report(self.NODE_TOKEN, stats={"alice": [1, 2]})
        self.assertIn("telegram_daily", sbtool.load_traffic(self.base))
        self.assertNotIn("telegram_daily", json.loads(self.request("GET", "/api/traffic", token=self.admin)[2]))
        code, _, payload = self.request("PUT", path, body={"enabled": False, "bot_token": ""}, token=self.admin)
        self.assertEqual(code, 200)
        self.assertFalse(json.loads(payload)["bot_token_set"])

    def test_alerts_only_use_fresh_bool_core_reports_without_starting_daily_tracking(self):
        cfg = {"alerts_enabled": True, "bot_token": "123456789:testBotSecret0123456789",
               "admin_id": "123456", "chat_id": "-1001234567890"}
        path = "/api/telegram"
        code, _, payload = self.request("PUT", path, body=cfg, token=self.admin)
        self.assertEqual(code, 200)
        self.assertTrue(json.loads(payload)["alerts_enabled"])
        self.assertFalse(json.loads(payload)["enabled"])
        at = server.time.time()
        with patch.object(telegram_reports, "send_message") as send:
            def report(elapsed, state):
                with patch.object(server.time, "time", return_value=at + elapsed):
                    self.presence_report(self.NODE_TOKEN, stats={"alice": [1, 0]}, sb_running=state)
                telegram_node_alerts.publish_alerts(self.base, at + elapsed)

            report(0, True)
            report(30, True)  # baseline
            report(45, False)
            report(75, "false")  # a malformed value cannot be the confirming sample
            send.assert_not_called()
            srv = sbtool.load_servers(self.base)[self.SID]
            self.assertEqual(srv["sb_running_at"], at + 45)
            report(90, False)
            send.assert_called_once()
            self.assertIn("核心停止：selector", send.call_args.args[2])
            report(105, True)
            report(135, True)
            self.assertEqual(send.call_count, 2)
            self.assertIn("核心恢复：selector", send.call_args.args[2])
        status = json.loads(self.request("GET", path, token=self.admin)[2])
        self.assertIsNone(status["last_attempt"])
        self.assertEqual(status["last_alert_attempt"]["status"], "sent")
        self.assertNotIn("telegram_daily", sbtool.load_traffic(self.base))

    def test_access_logs_are_opt_in_admin_only_and_count_separately_by_node(self):
        path, upload = "/api/users/alice/access", "/agent/access"
        def view(**filters):
            code, headers, data = self.request("POST", path, token=self.admin, body=filters)
            self.assertEqual(code, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            return json.loads(data)
        def send(token, policy, entries):
            code, _, data = self.request("POST", upload, token=token, body={"policy": policy, "events": entries})
            self.assertEqual(code, 200)
            return json.loads(data)
        for token, code in ((None, 401), (self.user, 403), (self.NODE_TOKEN, 401)):
            self.assertEqual(self.request("POST", path, token=token, body={})[0], code)
        self.assertEqual(self.request("POST", upload, token=self.user, body={"policy": 0, "events": []})[0], 401)
        self.assertFalse(view()["enabled"])
        self.assertEqual(view()["retention_days"], 7)
        self.assertEqual(send(self.NODE_TOKEN, 0, []), {"stored": 0, "active": False})
        for settings in ({"access_log_enabled": "yes"}, {"access_log_retention_days": True},
                         {"access_log_retention_days": 0}, {"access_log_retention_days": 91}):
            self.assertEqual(self.save_settings(**settings)[0], 400)

        users = sbtool.load_users(self.base)
        users["bob"] = {"password": "fixture-second"}
        sbtool.save_users(self.base, users)
        nodes = sbtool.load_servers(self.base)
        sid, token = "dead2345", "b" * 64
        nodes[self.SID].update(users_mode="selected", users=["alice"])
        nodes[sid] = {**nodes[self.SID], "name": "second", "token_hash": sbtool.hash_server_token(token)}
        sbtool.save_servers(self.base, nodes)
        self.assertEqual(self.save_settings(access_log_enabled=True, access_log_retention_days=3)[0], 200)
        policy = sbtool.get_settings(self.base)["access_log_since"]
        cfg = json.loads(self.request("GET", "/agent/config", token=self.NODE_TOKEN)[2])
        self.assertEqual(cfg["access_log_since"], policy)
        self.assertNotIn("access_log_since", json.loads(self.request("GET", "/api/settings", token=self.admin)[2]))
        first = [["a" * 32, "alice", "Example.Test.", policy], ["b" * 32, "alice", "example.test", policy + 1]]
        invalid = [["c" * 32, "bob", "example.test", policy], ["d" * 32, "alice", "https://example.test/private", policy],
                   ["e" * 32, "alice", "example.test", policy - 1]]
        self.assertEqual(send(self.NODE_TOKEN, policy, first + invalid)["stored"], 2)
        self.assertEqual(send(self.NODE_TOKEN, policy, first)["stored"], 0)
        self.assertEqual(send(token, policy, first[:1])["stored"], 1)
        self.assertEqual(view()["rows"], [{"node": self.SID, "site": "example.test", "count": 2, "at": policy + 1},
                                         {"node": sid, "site": "example.test", "count": 1, "at": policy}])
        self.assertEqual(len(view(view="events", node=self.SID, site="Example.Test")["rows"]), 2)
        self.assertNotIn("example.test", self.request("GET", "/api/me", token=self.user)[2])
        self.assertTrue((Path(self.base) / access_logs.FILENAME).is_file())
        self.assertEqual(self.save_settings(access_log_enabled=False)[0], 200)
        self.assertFalse(send(self.NODE_TOKEN, policy, first)["active"])
        self.assertEqual(len(view()["rows"]), 2)  # 暂停收集不清空尚未过期的历史
        self.assertEqual(self.save_settings(access_log_enabled=True, access_log_retention_days=1)[0], 200)
        self.assertFalse(send(self.NODE_TOKEN, policy, first)["active"])
        with patch.object(server.time, "time", return_value=(policy + 2 * access_logs.DAY_MS) / 1000):
            self.assertEqual(view()["rows"], [])
        self.assertEqual(self.request("DELETE", "/api/users/alice", token=self.admin)[0], 200)
        self.assertEqual(self.request("POST", "/api/users", token=self.admin, body={"name": "alice"})[0], 200)
        self.assertEqual(view()["rows"], [])  # 同名新账号不继承日志

    def test_self_signed_domain_is_required_validated_and_reported_with_dns_pin(self):
        path = f"/api/servers/{self.SID}"
        def detail():
            code, _, data = self.request("GET", "/api/servers", token=self.admin)
            self.assertEqual(code, 200)
            return next(node for node in json.loads(data) if node["sid"] == self.SID)
        # Legacy IP self-signed records stay editable; a new mode must supply a domain.
        self.assertEqual(self.request("PUT", path, token=self.admin, body={"traffic_multiplier": 2})[0], 200)
        for bad in ("https://example.com/path", "example.com:443", "-bad.example", "example..com", ""):
            self.assertEqual(self.request("PUT", path, token=self.admin,
                                          body={"cert_mode": "selfip", "self_cert_domain": bad})[0], 400)
        self.assertEqual(detail()["self_cert_status"], "")
        self.assertEqual(self.request("POST", "/api/servers", token=self.admin, body={
            "name": "new-selfip", "port": 443, "cert_mode": "selfip", "self_cert_domain": "new.example.com",
        })[0], 200)
        self.assertEqual(detail()["self_cert_status"], "")
        self.assertEqual(self.request("PUT", path, token=self.admin, body={
            "cert_mode": "selfip", "self_cert_domain": "Example.COM.",
        })[0], 200)
        self.assertEqual(detail()["self_cert_domain"], "example.com")
        self.assertEqual(detail()["self_cert_status"], "pending")
        meta = json.loads(self.request("GET", "/agent/node-meta", token=self.NODE_TOKEN)[2])
        self.assertEqual(meta["self_cert_domain"], "example.com")
        self.assertEqual(sbtool.server_sni(sbtool.get_settings(self.base), sbtool.load_servers(self.base)[self.SID]), "example.com")
        code, _, script = self.request("GET", "/agent/faketls.sh")
        self.assertEqual(code, 200)
        self.assertEqual(script, Path("tools/faketls.sh").read_text())
        pin = "A" * 43 + "="
        self.presence_report(self.NODE_TOKEN, self_cert={"status": "ready", "domain": "example.com",
                             "dns": ["192.0.2.1", "::ffff:192.0.2.1", "2001:0db8::1", "bad"], "spki_pin": pin,
                             "fetched_serial": "01ABCDEF", "fetched_sans": ["example.com", "*.example.com", "example.com", "bad/san"]})
        node = detail()
        self.assertEqual(node["self_cert_status"], "ready")
        self.assertEqual(node["self_cert_dns"], ["192.0.2.1", "2001:db8::1"])
        self.assertEqual(node["self_cert_fetched_serial"], "01ABCDEF")
        self.assertEqual(node["self_cert_fetched_sans"], ["example.com", "*.example.com"])
        self.assertEqual(node["self_cert_pin"], "sha256//" + pin)
        self.assertGreater(node["self_cert_at"], 0)
        self.presence_report(self.NODE_TOKEN, self_cert={"status": "failed", "domain": "example.com", "error": "DNS 解析失败"})
        self.assertEqual(detail()["self_cert_status"], "failed")
        self.assertIn("DNS", detail()["self_cert_error"])
        self.assertEqual(self.request("PUT", path, token=self.admin, body={
            "cert_mode": "selfip", "self_cert_domain": "new.example.com",
        })[0], 200)
        self.assertEqual(detail()["self_cert_status"], "pending")
        self.assertEqual(detail()["self_cert_pin"], "")
        self.assertEqual(detail()["self_cert_fetched_serial"], "")
        self.assertEqual(detail()["self_cert_fetched_sans"], [])

    def test_outbound_probe_has_no_tcp_only_success_path(self):
        sbtool.save_json(sbtool.paths(self.base)["nodes"], {"sample": {
            "type": "anytls", "server": "192.0.2.10", "server_port": 443,
            "password": "fixture-password", "sni": "example.test"}})
        path = "/api/nodes/sample/test"
        self.assertEqual(self.request("POST", path, token=self.user, body={})[0], 403)
        with patch.object(server, "find_singbox", return_value=""), \
                patch.object(server, "socket") as net:
            status, _, data = self.request("POST", path, token=self.admin, body={})
            net.create_connection.assert_not_called()
            net.socket.assert_not_called()
        self.assertEqual(status, 200)
        result = json.loads(data)
        self.assertFalse(result["ok"])
        self.assertIn("缺少 sing-box", result["error"])

    def test_outbound_probe_requires_exact_microsoft_response_over_the_local_tunnel(self):
        self.assertEqual(server.PROBE_URL, "http://www.msftconnecttest.com/connecttest.txt")
        cases = ((200, b"Microsoft Connect Test", True), (200, b"captive portal", False),
                 (200, b"Microsoft Connect Test!", False), (302, b"Microsoft Connect Test", False),
                 (204, b"", False))
        for status, body, ok in cases:
            with self.subTest(status=status, body=body), patch.object(server.http.client, "HTTPConnection") as connect:
                client = connect.return_value
                reply = client.getresponse.return_value.__enter__.return_value
                reply.status, reply.read.return_value = status, body
                self.assertEqual(server._probe_through_local(23456, "local-only")["ok"], ok)
                connect.assert_called_once_with("127.0.0.1", 23456, timeout=12)
                client.set_tunnel.assert_called_once_with("www.msftconnecttest.com", 80, headers={
                    "Proxy-Authorization": "Basic " + base64.b64encode(b"test-ksing:local-only").decode("ascii"),
                })
                client.request.assert_called_once_with("GET", "/connecttest.txt", headers={
                    "Host": "www.msftconnecttest.com", "Connection": "close",
                })
                client.close.assert_called_once()
                if status == 200:
                    reply.read.assert_called_once_with(len(server.PROBE_TEXT) + 1)
                else:
                    reply.read.assert_not_called()

    def test_throughput_endpoint_is_admin_only_and_skips_ledger(self):
        url = "/api/traffic/rates"
        with patch.object(sbtool, "load_traffic", side_effect=AssertionError("实时查询不应读取账本")):
            for token, status in ((None, 401), (self.user, 403)):
                self.assertEqual(self.request("GET", url, token=token)[0], status)
            status, headers, body = self.request("GET", url, token=self.admin)
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            self.assertEqual(set(json.loads(body)), {"as_of", "last_sample_at", "total", "servers", "history"})

    def test_anytls_password_cannot_be_shared_by_different_users(self):
        original = sbtool.load_users(self.base)["alice"]["password"]
        self.assertEqual(self.request("POST", "/api/users", token=self.admin,
                                      body={"name": "bob", "password": original})[0], 400)
        self.assertEqual(self.request("POST", "/api/users", token=self.admin,
                                      body={"name": "bob", "password": "different"})[0], 200)
        self.assertEqual(self.request("PUT", "/api/users/bob", token=self.admin,
                                      body={"password": original})[0], 400)
        self.assertEqual(sbtool.load_users(self.base)["bob"]["password"], "different")

    def test_traffic_heartbeat_without_a_sample_does_not_replace_live_rate_with_zero(self):
        with patch.object(server, "_RATES", {"servers": {}}):
            now = int(server.time.time())
            with patch.object(server.time, "time", return_value=now):
                self.presence_report(self.NODE_TOKEN, sb_running=True, traffic_sample_ok=True)
            with patch.object(server.time, "time", return_value=now + 10):
                self.presence_report(self.NODE_TOKEN, stats={"alice": [100, 200]},
                                     sb_running=True, traffic_sample_ok=True)
            with patch.object(server.time, "time", return_value=now + 20):
                self.presence_report(self.NODE_TOKEN, sb_running=True, traffic_sample_ok=False)
                self.assertEqual(server.current_rates()["total"],
                                 {"rate_up": 10, "rate_down": 20, "sampled_at": (now + 10) * 1000})
                self.presence_report(self.NODE_TOKEN, sb_running=False, traffic_sample_ok=False)
                self.assertNotIn(self.SID, server.current_rates()["servers"])

    def test_global_traffic_reset_preserves_accounts_and_rejects_old_accounting_epoch(self):
        reset = "/api/traffic/reset"
        confirm = {"confirm": "RESET_ALL_TRAFFIC"}
        for token, status in ((None, 401), (self.user, 403), (self.NODE_TOKEN, 401)):
            self.assertEqual(self.request("POST", reset, token=token, body=confirm)[0], status)
        self.assertEqual(self.request("POST", reset, token=self.admin, body={})[0], 400)
        self.assertEqual(self.request("PUT", "/api/users/alice", token=self.admin,
                                      body={"traffic_limit": 30})[0], 200)
        self.assertEqual(self.request("POST", "/api/users/alice/reset_usage", token=self.admin)[0], 200)
        old_report = {"stats": {"alice": [20, 10]}, "report_id": "f" * 32}
        self.presence_report(self.NODE_TOKEN, **old_report, online_users=["alice"],
                             user_rates={"alice": [2, 1]}, agent_update_https=True,
                             client_ips={"alice": ["192.0.2.3"]})
        self.assertEqual(self.status_of_alice(), "exhausted")
        fp = Path(sbtool.paths(self.base)["traffic"])
        original = fp.read_bytes()
        prior_user = sbtool.load_users(self.base)["alice"]
        prior_sid = sbtool.load_servers(self.base)[self.SID]
        with patch.object(server, "_RATES", {"servers": {self.SID: {}}, "history": [{}]}):
            status, _, body = self.request("POST", reset, token=self.admin, body=confirm)
            self.assertEqual(status, 200)
            self.assertEqual(server._RATES, {"servers": {}})
        backup = Path(self.base, json.loads(body)["backup"])
        self.assertEqual(backup.read_bytes(), original)
        self.assertEqual(backup.stat().st_mode & 0o777, 0o600)
        self.assertEqual(sbtool.load_users(self.base)["alice"], prior_user)
        self.assertEqual(sbtool.load_servers(self.base)[self.SID], prior_sid)
        self.assertTrue(sbtool.user_active(self.base, "alice", prior_user))
        detail = json.loads(self.request("GET", "/api/users/alice/usage", token=self.admin)[2])
        self.assertIsNone(detail["connected"][0]["rate"])
        self.assertEqual(detail["connected"][0]["client_ips"], ["192.0.2.3"])
        cleared = sbtool.load_traffic(self.base)
        self.assertTrue(all(not cleared[k] for k in ("users", "servers", "offsets")))
        epoch = cleared["traffic_epoch"]
        self.assertRegex(epoch, r"^[a-f0-9]{32}$")
        def post_report(body):
            status, _, response = self.request("POST", "/agent/report", token=self.NODE_TOKEN, body=body)
            self.assertEqual(status, 200)
            return json.loads(response)
        old = post_report(old_report)
        self.assertFalse(old["accounted"])
        self.assertEqual(old["traffic_epoch"], epoch)
        self.assertEqual(sbtool.load_traffic(self.base), cleared)
        fresh = {"stats": {"alice": [3, 4]}, "report_id": "b" * 32, "traffic_epoch": epoch}
        self.assertTrue(post_report(fresh)["accounted"])
        self.assertTrue(post_report(fresh)["accounted"])  # 网络重试不重复计费
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), {"up": 3, "down": 4})

    def test_node_multiplier_controls_quota_and_subscriptions_not_bandwidth(self):
        gib = 1024 ** 3
        path = "/api/servers/" + self.SID
        core_hash = sbtool.server_bundle(self.base, self.SID)["hash"]
        self.assertEqual(self.request("PUT", "/api/users/alice", token=self.admin,
                                      body={"traffic_limit": 200 * gib})[0], 200)
        self.assertEqual(self.request("PUT", path, token=self.admin, body={"traffic_multiplier": 2})[0], 200)
        self.assertEqual(sbtool.server_bundle(self.base, self.SID)["hash"], core_hash)
        for query in ("?type=singbox", "?type=clash", "?format=raw"):
            self.assertIn("2.0x", self.request("GET", self.sub + query)[2])

        # 真实上报走 HTTP；倍率字段即使被节点夹带也不参与计费。
        body = {"stats": {"alice": [40 * gib, 60 * gib]}, "report_id": "a" * 32, "traffic_multiplier": 0.01}
        with patch.object(server, "_RATES", {"servers": {self.SID: {
            "at": 990, "pending_up": 0, "pending_down": 0}}}), patch.object(server.time, "time", return_value=1000):
            status, _, result = self.request("POST", "/agent/report", token=self.NODE_TOKEN, body=body)
            self.assertEqual((status, json.loads(result)["accounted"]), (200, True))
            rates = server.current_rates()["total"]
            self.assertEqual((rates["rate_up"], rates["rate_down"]), (4 * gib, 6 * gib))
        me = json.loads(self.request("GET", "/api/me", token=self.user)[2])
        self.assertEqual(me["traffic"], {"up": 80 * gib, "down": 120 * gib})
        self.assertFalse(me["active"])
        self.assertEqual(me["links"], [])
        config = json.loads(self.request("GET", "/agent/config", token=self.NODE_TOKEN)[2])["config"]
        self.assertNotIn("alice", [u["name"] for u in config["inbounds"][0]["users"]])
        status, headers, sub = self.request("GET", self.sub + "?type=singbox")
        self.assertEqual(status, 200)
        self.assertEqual(headers["Subscription-Userinfo"],
                         f"upload={80*gib}; download={120*gib}; total={200*gib}; expire=0")
        self.assertIn("流量已耗尽", sub)

        self.assertEqual(self.request("PUT", path, token=self.admin, body={"traffic_multiplier": 0.5})[0], 200)
        self.assertTrue(json.loads(self.request("POST", "/agent/report", token=self.NODE_TOKEN, body=body)[2])["accounted"])
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), me["traffic"])
        node = json.loads(self.request("GET", "/api/servers", token=self.admin)[2])[0]
        self.assertEqual(node["traffic"], {"up": 40 * gib, "down": 60 * gib})
        self.assertEqual(node["traffic_multiplier"], 0.5)
        self.assertEqual(self.request("POST", "/api/users/alice/reset_usage", token=self.admin)[0], 200)
        body["report_id"] = "b" * 32
        self.assertTrue(json.loads(self.request("POST", "/agent/report", token=self.NODE_TOKEN, body=body)[2])["accounted"])
        me = json.loads(self.request("GET", "/api/me", token=self.user)[2])
        self.assertTrue(me["active"])
        self.assertIn("0.5x", me["links"][0])
        self.assertEqual(me["traffic"], {"up": 20 * gib, "down": 30 * gib})

    def test_multiplier_admin_validation_and_legacy_default(self):
        path = "/api/servers/" + self.SID
        def nodes():
            return {n["sid"]: n for n in json.loads(self.request("GET", "/api/servers", token=self.admin)[2])}
        self.assertEqual(nodes()[self.SID]["traffic_multiplier"], 1)
        self.assertEqual(self.request("PUT", path, token=self.user, body={"traffic_multiplier": 3})[0], 403)
        with patch.object(server, "agent_cert_fingerprint", return_value="test"):
            status, _, body = self.request("POST", "/api/servers", token=self.admin, body={
                "name": "test", "port": 443, "cert_mode": "selfip", "traffic_multiplier": 1.25})
        self.assertEqual(status, 200)
        sid = json.loads(body)["sid"]
        for bad in (0, -1, True, None, "", [], "NaN", "Infinity", 100.01, 1.234):
            with self.subTest(value=bad):
                self.assertEqual(self.request("PUT", "/api/servers/" + sid, token=self.admin,
                                              body={"traffic_multiplier": bad})[0], 400)
        self.assertEqual(self.request("PUT", "/api/servers/" + sid, token=self.admin, body={"note": "hello"})[0], 200)
        self.assertEqual(nodes()[sid]["traffic_multiplier"], 1.25)

    def routes(self):
        status, _, body = self.request("GET", "/api/routes", token=self.admin)
        self.assertEqual(status, 200)
        return json.loads(body)

    def add_route(self, **rule):
        status, _, body = self.request("POST", "/api/routes", token=self.admin, body=rule)
        self.assertEqual(status, 200)
        return json.loads(body)["index"]

    def test_route_edit_keeps_priority_and_replaces_conditions(self):
        self.add_route(domain=["first.example"], outbound="direct")
        index = self.add_route(domain=["old.example"], port=[80], users=["alice"], nodes=[self.SID],
                               outbound="direct", dns="remote")
        self.add_route(domain=["last.example"], outbound="direct")
        before = self.routes()
        path = f"/api/routes/{index}"
        updated = {"domain_regex": [r"^a{1,3}\.example$"], "action": "reject"}
        status, _, body = self.request("PUT", path, token=self.admin, body={
            **updated, "version": before["rule_versions"][index],
        })
        self.assertEqual(status, 200)
        self.assertEqual(json.loads(body)["index"], index)
        after = self.routes()
        self.assertEqual(after["rules"], [before["rules"][0], updated, before["rules"][2]])
        self.assertNotEqual(after["rule_versions"][index], before["rule_versions"][index])

        config = json.loads(self.request("GET", "/agent/config", token=self.NODE_TOKEN)[2])["config"]
        route_rules = config["route"]["rules"]
        self.assertEqual(route_rules[-3]["domain"], "first.example")
        self.assertEqual(route_rules[-2], {"domain_regex": updated["domain_regex"][0], "action": "reject"})
        self.assertEqual(route_rules[-1]["domain"], "last.example")
        self.assertEqual(config["dns"]["rules"], [])

    def test_route_edit_rejects_stale_version_after_move_or_edit(self):
        self.add_route(domain=["first.example"], outbound="direct")
        self.add_route(domain=["second.example"], outbound="direct")
        before = self.routes()
        update = {"domain": ["new.example"], "outbound": "direct", "version": before["rule_versions"][0]}
        self.assertEqual(self.request("POST", "/api/routes/move", token=self.admin,
                                      body={"index": 0, "dir": 1})[0], 200)
        self.assertEqual(self.request("PUT", "/api/routes/0", token=self.admin, body=update)[0], 409)
        self.assertEqual(self.routes()["rules"], list(reversed(before["rules"])))
        self.assertEqual(self.request("PUT", "/api/routes/1", token=self.admin, body=update)[0], 200)
        after = self.routes()
        self.assertEqual(self.request("PUT", "/api/routes/1", token=self.admin, body=update)[0], 409)
        self.assertEqual(self.routes(), after)

    def test_route_edit_permissions_and_validation_leave_original_intact(self):
        self.add_route(domain=["first.example"], outbound="direct")
        before = self.routes()
        data = {"domain": ["new.example"], "outbound": "direct", "version": before["rule_versions"][0]}
        self.assertEqual(self.request("PUT", "/api/routes/0", body=data)[0], 401)
        self.assertEqual(self.request("PUT", "/api/routes/0", token=self.user, body=data)[0], 403)
        self.assertEqual(self.request("PUT", "/api/routes/5", token=self.admin, body=data)[0], 404)
        for invalid in ({"domian": ["typo"]}, {"domain": "example.com"}, {"port": [0]}, {"port": [True]},
                        {"rule_set": ["missing"]}, {"users": ["missing"]}, {"nodes": ["missing"]},
                        {"outbound": "missing"}, {"dns": "missing"}, {"action": "unknown"}):
            with self.subTest(invalid=invalid):
                self.assertEqual(self.request("PUT", "/api/routes/0", token=self.admin, body={**data, **invalid})[0], 400)
        self.assertEqual(self.routes(), before)

    def test_node_order_is_independent_and_catchall_keeps_scope(self):
        other = "dddd1234"
        nodes = sbtool.load_servers(self.base)
        nodes[other] = {**nodes[self.SID], "name": "second"}
        sbtool.save_servers(self.base, nodes)
        first = self.add_route(domain=["first.example"], outbound="direct")
        other_only = self.add_route(nodes=[other], domain=["other.example"], action="reject")
        shared = self.add_route(action="route", outbound="direct", dns="remote")
        local = self.add_route(nodes=[self.SID], users=["alice"], action="reject")
        before = self.routes()
        move = {"node": self.SID, "index": shared, "dir": -1, "order_version": before["order_version"]}
        change = lambda b, token: self.request("POST", "/api/routes/move", token=token, body=b)[0]
        self.assertEqual(change(move, self.user), 403)
        self.assertEqual(change({**move, "index": other_only}, self.admin), 400)
        self.assertEqual(change(move, self.admin), 200)
        self.assertEqual(change(move, self.admin), 409)
        after = self.routes()
        self.assertEqual(after["node_orders"], {self.SID: [shared, first, local]})
        self.assertEqual(after["rules"], before["rules"])
        self.assertNotEqual(after["order_version"], before["order_version"])
        def configs(sid):
            return sbtool.build_server_config(self.base, sid)[0]
        catchall = {"action": "route", "outbound": "direct"}
        self.assertEqual(configs(self.SID)["route"]["rules"][-3:],
                         [catchall, {"domain": "first.example", **catchall}, {"auth_user": "alice", "action": "reject"}])
        self.assertEqual(configs(other)["route"]["rules"][-3:],
                         [{"domain": "first.example", **catchall}, {"domain": "other.example", "action": "reject"}, catchall])
        self.assertEqual(configs(self.SID)["dns"]["rules"], [{"action": "route", "server": "remote"}])
        self.assertEqual(self.request("PUT", f"/api/routes/{shared}", token=self.admin,
                                      body={"action": "reject", "version": after["rule_versions"][shared]})[0], 200)
        self.assertEqual(configs(self.SID)["route"]["rules"][-3], {"action": "reject"})
        self.assertEqual(self.request("DELETE", f"/api/routes/{other_only}", token=self.admin)[0], 200)
        self.assertEqual(self.routes()["node_orders"][self.SID], [1, 0, 2])
        self.assertEqual(change({"node": self.SID, "reset": True}, self.admin), 200)
        self.assertEqual(self.routes()["node_orders"], {})
        self.assertEqual(self.request("DELETE", f"/api/servers/{self.SID}", token=self.admin)[0], 200)
        self.assertFalse(any(r.get("auth_user") for r in configs(other)["route"]["rules"]))
        self.assertEqual(len(self.routes()["rules"]), 2)

    def test_removing_a_users_rule_from_one_node_keeps_the_other_node_and_its_priority(self):
        second = "dddd1234"
        nodes = sbtool.load_servers(self.base)
        nodes[second] = {**nodes[self.SID], "name": "second"}
        sbtool.save_servers(self.base, nodes)
        all_nodes = self.add_route(users=["alice"], domain=["all.example"], outbound="direct")
        both = self.add_route(users=["alice"], nodes=[self.SID, second], domain=["both.example"], action="reject")
        only_second = self.add_route(users=["alice"], nodes=[second], domain=["second.example"], outbound="direct")
        for sid, index in ((self.SID, both), (second, only_second)):
            self.assertEqual(self.request("POST", "/api/routes/move", token=self.admin, body={
                "index": index, "dir": -1, "node": sid, "order_version": self.routes()["order_version"],
            })[0], 200)
        before = self.routes()
        self.assertEqual(before["node_orders"], {self.SID: [both, all_nodes], second: [all_nodes, only_second, both]})
        # 用户抽屉从一个节点移除共享规则，用已有版本保护的更新接口缩窄范围。
        payload = {**before["rules"][both], "nodes": [second], "version": before["rule_versions"][both]}
        path = f"/api/routes/{both}"
        self.assertEqual(self.request("PUT", path, token=self.admin, body=payload)[0], 200)
        self.assertEqual(self.request("PUT", path, token=self.admin, body=payload)[0], 409)
        after = self.routes()
        self.assertEqual(after["node_orders"], {self.SID: [all_nodes], second: [all_nodes, only_second, both]})
        self.assertEqual(after["rules"][both], {**before["rules"][both], "nodes": [second]})
        def user_domains(sid):
            return [r["domain"] for r in sbtool.build_server_config(self.base, sid)[0]["route"]["rules"] if r.get("auth_user") == "alice"]
        self.assertEqual(user_domains(self.SID), ["all.example"])
        self.assertEqual(user_domains(second), ["all.example", "second.example", "both.example"])

    def test_user_usage_details_mix_billing_history_and_live_nodes_without_credentials(self):
        path = "/api/users/alice/usage"
        self.assertEqual(self.request("GET", path)[0], 401)
        self.assertEqual(self.request("GET", path, token=self.user)[0], 403)
        self.assertEqual(self.request("GET", "/api/users/unknown/usage", token=self.admin)[0], 404)
        read = lambda: json.loads(self.request("GET", path, token=self.admin)[2])
        self.assertEqual(read()["nodes"], [])
        servers = sbtool.load_servers(self.base)
        second = "dddd1234"
        tok = "c" * 64
        servers[second] = {**servers[self.SID], "name": "discount", "token_hash": sbtool.hash_server_token(tok),
                           "traffic_multiplier_pct": 50}
        servers[self.SID]["traffic_multiplier_pct"] = 200
        sbtool.save_servers(self.base, servers)
        self.presence_report(self.NODE_TOKEN, stats={"alice": [60, 40]}, online_users=["alice"])
        first = read()
        self.assertEqual(first["actual"], {"up": 60, "down": 40})
        self.assertEqual(first["traffic"], {"up": 120, "down": 80})
        self.assertEqual(self.request("POST", "/api/users/alice/reset_usage", token=self.admin)[0], 200)
        self.presence_report(tok, stats={"alice": [20, 10]}, online_users=["alice"])
        detail = read()
        self.assertEqual(detail["traffic"], {"up": 10, "down": 5})
        self.assertEqual(detail["lifetime"], {"up": 130, "down": 85})
        self.assertEqual(detail["actual"], {"up": 20, "down": 10})
        self.assertEqual(detail["actual_lifetime"], {"up": 80, "down": 50})
        self.assertEqual([(n["sid"], n["up"], n["down"]) for n in detail["nodes"]],
                         [(self.SID, 60, 40), (second, 20, 10)])
        self.assertEqual([n["billed"] for n in detail["nodes"]], [{"up": 120, "down": 80}, {"up": 10, "down": 5}])
        self.assertFalse(any(n["billing_partial"] for n in detail["nodes"]))
        self.assertEqual(detail["unattributed_billing"], {"up": 0, "down": 0})
        self.assertEqual({n["sid"] for n in detail["connected"]}, {self.SID, second})
        self.assertNotRegex(json.dumps(detail), r'(?i)password|token|sub_url')
        self.presence_report(tok, online_users=[])
        self.assertEqual([n["sid"] for n in read()["connected"]], [self.SID])
        with patch.object(server.time, "time", return_value=server.time.time()+40):
            self.assertEqual(read()["connected"], [])
        self.assertEqual(self.request("DELETE", f"/api/servers/{second}", token=self.admin)[0], 200)
        self.assertEqual(read()["nodes"][1]["name"], "已删除节点")
        self.assertEqual(read()["nodes"][1]["billed"], {"up": 10, "down": 5})
        self.assertEqual(read()["actual_lifetime"], detail["actual_lifetime"])

    def test_legacy_billing_offset_does_not_imply_actual_bytes(self):
        t = {"users": {"alice": {"up": 120, "down": 80}},
             "servers": {self.SID: {"up": 60, "down": 40, "users": {"alice": {"up": 60, "down": 40}}}},
             "offsets": {"alice": {"up": 50, "down": 50, "since": 123}}}
        sbtool.save_json(sbtool.paths(self.base)["traffic"], t)
        def read():
            return json.loads(self.request("GET", "/api/users/alice/usage", token=self.admin)[2])
        detail = read()
        self.assertIsNone(detail["actual"])
        self.assertEqual(detail["actual_lifetime"], {"up": 60, "down": 40})
        self.assertEqual(detail["traffic"], {"up": 70, "down": 30})
        self.assertIsNone(detail["nodes"][0]["billed"])
        self.assertTrue(detail["nodes"][0]["billing_partial"])
        self.assertEqual(detail["unattributed_billing"], {"up": 120, "down": 80})
        sbtool.reset_user_usage(self.base, "alice")
        self.assertEqual(read()["actual"], {"up": 0, "down": 0})
        self.assertEqual(self.request("PUT", f"/api/servers/{self.SID}", token=self.admin,
                                      body={"traffic_multiplier": 1.5})[0], 200)
        self.presence_report(self.NODE_TOKEN, stats={"alice": [10, 20]}, report_id="f" * 32)
        self.assertEqual(self.request("PUT", f"/api/servers/{self.SID}", token=self.admin,
                                      body={"traffic_multiplier": 2})[0], 200)
        self.presence_report(self.NODE_TOKEN, stats={"alice": [10, 20]}, report_id="f" * 32)
        self.presence_report(self.NODE_TOKEN, stats={"alice": [10, 20]}, report_id="d" * 32)
        detail = read()
        self.assertEqual(detail["nodes"][0]["billed"], {"up": 35, "down": 70})
        self.assertTrue(detail["nodes"][0]["billing_partial"])
        self.assertEqual(detail["unattributed_billing"], {"up": 120, "down": 80})
        self.assertEqual(detail["lifetime"], {"up": 155, "down": 150})
        self.assertEqual(detail["actual_lifetime"], {"up": 80, "down": 80})

    def test_user_agent_covers_all_formats_and_landing_page_but_not_panel(self):
        self.assertEqual(self.save_settings(sub_user_agents=["mihomo/*", "ExactlyThis"])[0], 200)
        missing_status, missing_headers, missing_body = self.request(
            "GET", "/sub/invalid", headers={"User-Agent": "ExactlyThis"})
        self.assertEqual((missing_status, missing_body), (404, ""))
        self.assertEqual(missing_headers["Cache-Control"], "no-store")
        self.assertEqual(missing_headers["Content-Length"], "0")
        self.assertNotIn("Vary", missing_headers)
        for query in ("", "?type=singbox", "?type=mihomo", "?format=raw", "?type=v2ray"):
            for ua in (None, "unknown", "agent mihomo/1.0", "ExactlyThis/1"):
                headers = {"Accept": "text/html"}
                if ua is not None:
                    headers["User-Agent"] = ua
                for path in (self.sub, "/sub/invalid"):
                    status, h, body = self.request("GET", path + query, headers=headers)
                    self.assertEqual((status, body), (missing_status, missing_body))
                    self.assertEqual({k: v for k, v in h.items() if k != "Date"},
                                     {k: v for k, v in missing_headers.items() if k != "Date"})
        for path, suffix in ((self.sub + "?type=singbox", "json"),
                              (self.sub + "?type=mihomo", "yaml"),
                              (self.sub + "?format=raw", "plain")):
            status, h, _ = self.request("GET", path, headers={"User-Agent": "MiHoMo/1.0"})
            self.assertEqual(status, 200)
            self.assertIn(suffix, h["Content-Type"])
            self.assertEqual(h["Cache-Control"], "no-store")
            self.assertEqual(h["Vary"], "User-Agent, Accept")
        self.assertEqual(self.request("GET", self.sub, headers={"User-Agent": "exactlythis"})[0], 200)
        self.assertEqual(self.request("HEAD", self.sub)[::2], (404, ""))
        self.assertEqual(self.request("POST", self.sub, body={})[::2], (404, ""))
        self.assertEqual(self.request("HEAD", self.sub, headers={"User-Agent": "ExactlyThis"})[::2], (200, ""))
        for path, token in (("/", None), ("/api/meta", None), ("/api/me", self.user),
                            ("/api/settings", self.admin), ("/agent/config", self.NODE_TOKEN)):
            self.assertEqual(self.request("GET", path, token=token)[0], 200)

    def test_user_agent_works_on_custom_route_and_can_be_cleared(self):
        self.assertEqual(self.save_settings(sub_path="feed", sub_user_agents=["sing-box/*"])[0], 200)
        new_path = "/feed/" + self.SUB_TOKEN
        self.assertEqual(self.request("GET", new_path)[::2], (404, ""))
        self.assertEqual(self.request("GET", new_path, headers={"User-Agent": "sing-box/1.14"})[0], 200)
        self.assertEqual(self.save_settings(sub_user_agents=[])[0], 200)
        status, headers, body = self.request("GET", new_path, headers={"Accept": "text/html"})
        self.assertEqual(status, 200)
        self.assertIn("<!DOCTYPE html>", body)
        self.assertEqual(headers["Cache-Control"], "no-store")

    def test_templates_admin_only_save_render_persist_and_reset(self):
        for kind in ("singbox", "mihomo"):
            api = "/api/settings/templates/" + kind
            for method in ("GET", "PUT"):
                body = {"template": None} if method == "PUT" else None
                self.assertEqual(self.request(method, api, body=body)[0], 401)
                self.assertEqual(self.request(method, api, token=self.user, body=body)[0], 403)
            default = json.loads(self.request("GET", api, token=self.admin)[2])
            self.assertFalse(default["custom"])
            template = default["template"]
            if kind == "singbox":
                template["log"]["level"] = "warn"
            else:
                template["log-level"] = "debug"
            path = self.sub + "?type=" + kind
            self.assertEqual(self.request("PUT", api, token=self.admin, body={"template": template})[0], 200)
            stored = json.loads(self.request("GET", api, token=self.admin)[2])
            self.assertTrue(stored["custom"])
            self.assertEqual(stored["template"], template)
            rendered = self.request("GET", path)[2]
            self.assertIn("test-proxy-password", rendered)
            self.assertNotIn("${KSING_", rendered)
            if kind == "singbox":
                cfg = json.loads(rendered)
                real = next(x for x in cfg["outbounds"] if x["type"] == "anytls")
                self.assertNotEqual(real["tag"], "selector")
                self.assertIn(real["tag"], cfg["outbounds"][1]["outbounds"])
                self.assertEqual(cfg["log"]["level"], "warn")
            else:
                self.assertIn('log-level: "debug"', rendered)
                self.assertIn("proxies:\n", rendered)
            self.assertEqual(self.request("PUT", api, token=self.admin, body={"template": None})[0], 200)
            self.assertFalse(json.loads(self.request("GET", api, token=self.admin)[2])["custom"])
        cfg = json.loads(self.request("GET", self.sub + "?type=singbox")[2])
        self.assertEqual(cfg["log"]["level"], "info")

    def test_invalid_updates_do_not_overwrite_settings(self):
        self.assertEqual(self.save_settings(sub_user_agents=["before"])[0], 200)
        for value in ("curl", ["*"], ["bad*rule"], ["newline\n"], ["x"] * 33):
            self.assertEqual(self.save_settings(sub_user_agents=value)[0], 400)
        for values in ({"node_padding_scheme": ["1=2-3"]}, {"node_padding_scheme": ["stop=2", "1=1-90000"]},
                       {"node_tcp_keep_alive": "20"}, {"node_tcp_keep_alive_interval": -1},
                       {"node_heartbeat_interval": True}, {"node_heartbeat_interval": 61}):
            self.assertEqual(self.save_settings(**values)[0], 400)
        api = "/api/settings/templates/singbox"
        for cfg in ({}, {"outbounds": ["${KSING_NODES}", "${KSING_NODES}"]},
                    {"outbounds": ["${KSING_NODES}"], "unrelated": ["${KSING_ALL_TAGS}"]},
                    {"outbounds": ["${KSING_NODES}"], "long": "x" * 132000}):
            self.assertEqual(self.request("PUT", api, token=self.admin, body={"template": cfg})[0], 400)
        st = json.loads(self.request("GET", "/api/settings", token=self.admin)[2])
        self.assertEqual(st["sub_user_agents"], ["before"])
        self.assertEqual(st["node_padding_scheme"], [])

    def test_node_defaults_change_the_bundle_but_heartbeat_alone_does_not(self):
        api = "/agent/config"
        self.assertEqual(self.request("GET", api)[0], 401)
        old = json.loads(self.request("GET", api, token=self.NODE_TOKEN)[2])
        self.assertEqual(old["config"]["inbounds"][0]["padding_scheme"], sbtool.PADDING_SCHEME)
        self.assertEqual(old["heartbeat_interval"], 10)
        self.assertEqual(self.save_settings(node_heartbeat_interval=20)[0], 200)
        same = json.loads(self.request("GET", api + "?hash=" + old["hash"], token=self.NODE_TOKEN)[2])
        self.assertTrue(same["unchanged"])
        self.assertEqual(same["heartbeat_interval"], 20)
        padding = ["stop=3", "1=25-45", "2=100-140,c,160-180"]
        self.assertEqual(self.save_settings(node_padding_scheme=padding, node_tcp_keep_alive=35,
                                            node_tcp_keep_alive_interval=12)[0], 200)
        new = json.loads(self.request("GET", api, token=self.NODE_TOKEN)[2])
        inbound = new["config"]["inbounds"][0]
        self.assertNotEqual(new["hash"], old["hash"])
        self.assertEqual(inbound["padding_scheme"], padding)
        self.assertEqual((inbound["tcp_keep_alive"], inbound["tcp_keep_alive_interval"]), ("35s", "12s"))

    def test_raw_and_legacy_subscription_still_work(self):
        status, _, body = self.request("GET", self.sub)
        self.assertEqual(status, 200)
        plain = base64.b64decode(body).decode("utf-8")
        self.assertIn("anytls://test-proxy-password@", plain)
        self.assertEqual(self.request("GET", self.sub + "?format=raw")[2], plain)

    def test_sessions_revoke_on_account_recreation(self):
        self.assertEqual(self.request("GET", "/api/me", token=self.user)[0], 200)
        self.assertEqual(self.request("DELETE", "/api/users/alice", token=self.admin)[0], 200)
        sbtool.save_users(self.base, {"alice": self.user_record()})
        self.assertEqual(self.request("GET", "/api/me", token=self.user)[0], 401)

    def login_with(self, identifier, password="test-user-password"):
        status, _, body = self.request("POST", "/api/login", body={"username": identifier, "password": password})
        return status, json.loads(body)

    def test_admin_optional_email_is_an_alias_not_an_identity(self):
        self.assertEqual(self.request("POST", "/api/users", token=self.admin, body={
            "name": "Bob", "email": " Bob+docs@Example.COM ", "panel_password": "bob-test-password",
        })[0], 200)
        self.assertEqual(self.request("POST", "/api/users", token=self.admin, body={"name": "no_email"})[0], 200)
        users = {u["name"]: u for u in json.loads(self.request("GET", "/api/users", token=self.admin)[2])}
        self.assertEqual(users["no_email"]["email"], "")
        self.assertEqual(users["alice"]["email"], "")  # existing user with no stored email
        self.assertEqual(users["Bob"]["email"], "bob+docs@example.com")
        for identifier in ("Bob", " BOB+docs@EXAMPLE.COM "):
            status, login = self.login_with(identifier, "bob-test-password")
            self.assertEqual((status, login["name"], login["role"]), (200, "Bob", "user"))
            self.assertEqual(self.request("GET", "/api/me", token=login["token"])[0], 200)
            profile = json.loads(self.request("GET", "/api/me", token=login["token"])[2])
            self.assertEqual(profile["sub_url"], users["Bob"]["sub_url"])
            self.assertEqual(profile["email"], users["Bob"]["email"])
            self.assertEqual(self.request("GET", "/api/users", token=login["token"])[0], 403)

    def test_user_binds_replaces_and_clears_own_email(self):
        path = "/api/me/email"
        self.assertEqual(self.request("PUT", path, body={"email": "alice@example.com"})[0], 401)
        for value in ("missing-at", "a..b@example.com", "x@-bad.test", "x@example.com\n", 123, None):
            self.assertEqual(self.request("PUT", path, token=self.user, body={"email": value})[0], 400)
        self.assertEqual(self.request("PUT", path, token=self.user, body={"email": "ALICE@example.com"})[0], 200)
        self.assertEqual(self.login_with("alice@example.com")[0], 200)
        for url in ("", "?type=singbox", "?type=clash", "?format=raw"):
            self.assertNotIn("alice@example.com", self.request("GET", self.sub + url)[2])
        self.assertNotIn("alice@example.com", self.request("GET", "/agent/config", token=self.NODE_TOKEN)[2])
        self.assertEqual(self.request("PUT", path, token=self.user, body={"email": "new@example.com"})[0], 200)
        self.assertEqual(self.login_with("alice@example.com")[0], 401)
        self.assertEqual(self.login_with("new@example.com")[0], 200)
        self.assertEqual(self.request("PUT", path, token=self.user, body={})[0], 400)
        self.assertEqual(self.request("PUT", path, token=self.user, body={"email": ""})[0], 200)
        self.assertEqual(self.login_with("new@example.com")[0], 401)
        self.assertEqual(self.login_with("alice")[0], 200)
        self.assertEqual(sbtool.load_users(self.base)["alice"]["token"], self.SUB_TOKEN)

    def test_email_login_requires_enabled_account_and_panel_password(self):
        path = "/api/users/alice"
        email = "alias@example.com"
        self.assertEqual(self.request("PUT", path, token=self.admin, body={"email": email})[0], 200)
        unknown = self.login_with("unknown@example.com")
        self.assertEqual(unknown[0], 401)
        self.assertEqual(self.login_with(email, "test-proxy-password"), unknown)
        self.assertEqual(self.request("POST", "/api/login", body={"username": email, "code": "123456"})[0], 401)
        self.assertEqual(self.request("PUT", path, token=self.admin, body={"enable": False})[0], 200)
        self.assertEqual(self.login_with(email), unknown)
        self.assertEqual(self.request("PUT", path, token=self.admin, body={"enable": True, "panel_password": ""})[0], 200)
        self.assertEqual(self.login_with(email), unknown)

    def test_email_unique_across_admin_and_user_writes(self):
        self.assertEqual(self.request("POST", "/api/users", token=self.admin, body={"name": "bob"})[0], 200)
        email = "shared@example.com"
        with ThreadPoolExecutor(max_workers=2) as executor:
            futures = [executor.submit(self.request, "PUT", path, token=token, body={"email": value})
                       for path, token, value in (("/api/users/bob", self.admin, email.upper()),
                                                  ("/api/me/email", self.user, email))]
        self.assertEqual(sorted(f.result()[0] for f in futures), [200, 409])
        bound = [u for u in sbtool.load_users(self.base).values() if u["email"] == email]
        self.assertEqual(len(bound), 1)
        self.assertEqual(self.request("POST", "/api/users", token=self.admin, body={"name": "other", "email": email})[0], 409)
        self.assertNotIn("other", sbtool.load_users(self.base))
    def test_old_admin_token_disallowed_after_credential_change(self):
        status, _, body = self.request("POST", "/api/settings/admin", token=self.admin,
                                       body={"old_password": "a-strong-test-password", "new_username": "new-admin"})
        self.assertEqual(status, 200)
        self.assertEqual(self.request("GET", "/api/settings", token=self.admin)[0], 401)
        self.assertEqual(self.request("GET", "/api/settings", token=json.loads(body)["token"])[0], 200)

    def test_announcement_dismissal_is_per_user_and_version(self):
        admin_path = "/api/content/announcement"
        user_path = "/api/me/announcement"
        dismiss = user_path + "/dismiss"

        def publish(text):
            status, headers, body = self.request("PUT", admin_path, token=self.admin, body={"content": text})
            self.assertEqual(status, 200)
            self.assertEqual(headers["Cache-Control"], "no-store")
            return json.loads(body)["announcement"]

        def read(token):
            status, _, body = self.request("GET", user_path, token=token)
            self.assertEqual(status, 200)
            return json.loads(body)["announcement"]

        other = self.user_record()
        users = sbtool.load_users(self.base)
        users["bob"] = other
        sbtool.save_users(self.base, users)
        bob = server.make_token("user", "bob", server.user_ver(other))
        self.assertIsNone(read(self.user))
        first = publish("第一条广播\n仍是纯文本")
        self.assertEqual(read(self.user), first)
        self.assertEqual(publish(first["content"]), first)
        self.assertEqual(self.request("POST", dismiss, token=self.user, body={"version": first["version"]})[0], 200)
        self.assertIsNone(read(self.user))
        self.assertEqual(read(bob), first)
        status, _, body = self.request("POST", "/api/login", body={
            "username": "alice", "password": "test-user-password",
        })
        self.assertEqual(status, 200)
        self.assertIsNone(read(json.loads(body)["token"]))

        second = publish("广播已更新")
        self.assertNotEqual(second["version"], first["version"])
        self.assertEqual(read(self.user), second)
        self.assertEqual(self.request("POST", dismiss, token=self.user, body={"version": first["version"]})[0], 409)
        self.assertEqual(read(self.user), second)
        self.assertIsNone(publish("   "))
        self.assertIsNone(read(self.user))
        self.assertNotEqual(publish(first["content"])["version"], first["version"])

    def test_content_api_checks_roles_and_validates_input(self):
        announcement = "/api/content/announcement"
        docs = "/api/content/docs"
        for method, path, body in (
            ("GET", announcement, None), ("PUT", announcement, {"content": "test"}),
            ("GET", docs, None), ("POST", docs, {"title": "title", "markdown": "content"}),
        ):
            self.assertEqual(self.request(method, path, body=body)[0], 401)
            self.assertEqual(self.request(method, path, token=self.user, body=body)[0], 403)
        for path in ("/api/me/announcement", "/api/me/docs"):
            self.assertEqual(self.request("GET", path)[0], 401)
        self.assertEqual(self.request("PUT", announcement, token=self.admin, body={"content": {"not": "text"}})[0], 400)
        self.assertEqual(self.request("PUT", announcement, token=self.admin, body={"content": "字" * 6000})[0], 413)
        self.assertEqual(self.request("POST", docs, token=self.admin, body={"title": "A\nB", "markdown": "content"})[0], 400)
        self.assertEqual(self.request("POST", docs, token=self.admin, body={"title": "A", "markdown": " "})[0], 400)
        self.assertEqual(self.request("POST", docs, token=self.admin, body={"title": "A", "markdown": "x" * 65537})[0], 413)

    def test_admin_can_publish_edit_and_delete_markdown_docs(self):
        docs = "/api/content/docs"
        user_docs = "/api/me/docs"
        body = {"title": "客户端指南", "markdown": "## 上手\n\n- 一步\n- 两步\n"}
        status, _, result = self.request("POST", docs, token=self.admin, body=body)
        self.assertEqual(status, 201)
        doc_id = json.loads(result)["id"]
        admin_doc = f"{docs}/{doc_id}"
        user_doc = f"{user_docs}/{doc_id}"
        self.assertEqual(json.loads(self.request("GET", user_docs, token=self.user)[2]),
                         {"documents": [{"id": doc_id, "title": body["title"]}]})
        self.assertEqual(json.loads(self.request("GET", user_doc, token=self.user)[2]), {"id": doc_id, **body})
        body["markdown"] += "\n**更新**"
        self.assertEqual(self.request("PUT", admin_doc, token=self.user, body=body)[0], 403)
        self.assertEqual(self.request("DELETE", admin_doc, token=self.user)[0], 403)
        self.assertEqual(self.request("PUT", admin_doc, token=self.admin, body=body)[0], 200)
        self.assertEqual(json.loads(self.request("GET", user_doc, token=self.user)[2]), {"id": doc_id, **body})
        self.assertEqual(self.request("DELETE", admin_doc, token=self.admin)[0], 200)
        self.assertEqual(self.request("GET", user_doc, token=self.user)[0], 404)

    def test_config_pull_checks_for_revocation_before_reply(self):
        def revoke(_sid):
            nodes = sbtool.load_servers(self.base)
            nodes[self.SID]["enabled"] = False
            sbtool.save_servers(self.base, nodes)
            return "before"

        with patch.object(server, "desired_hash", side_effect=revoke):
            status, headers, body = self.request("GET", "/agent/config?hash=before", token=self.NODE_TOKEN)
        self.assertEqual(status, 403)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertNotIn("test-proxy-password", body)

    def test_agent_release_auth_pause_and_config_sync_are_independent(self):
        config = "/agent/config"
        body = json.loads(self.request("GET", config, token=self.NODE_TOKEN)[2])
        digest = body["agent_sha256"]
        artifact = "/agent/agent.py?sha256=" + digest
        same = config + "?hash=" + body["hash"]
        for url in (same, artifact):
            for token in (None, self.user, self.admin):
                self.assertEqual(self.request("GET", url, token=token)[0], 401)
        advertised = json.loads(self.request("GET", same, token=self.NODE_TOKEN)[2])
        self.assertTrue(advertised["unchanged"])
        self.assertEqual(advertised["agent_sha256"], digest)
        status, headers, source = self.request("GET", artifact, token=self.NODE_TOKEN)
        self.assertEqual(status, 200)
        self.assertEqual(headers["Cache-Control"], "no-store")
        self.assertEqual(hashlib.sha256(source.encode()).hexdigest(), digest)
        self.assertIn(f'VERSION = "{advertised["agent_target_version"]}"', source)
        self.assertEqual(self.request("GET", "/agent/agent.py?sha256=" + "0"*64, token=self.NODE_TOKEN)[0], 409)
        path = "/api/servers/" + self.SID
        self.assertEqual(self.request("PUT", path, body={"agent_auto_update": False}, token=self.user)[0], 403)
        self.assertEqual(self.request("PUT", path, body={"agent_auto_update": "false"}, token=self.admin)[0], 400)
        self.assertEqual(self.request("PUT", path, body={"agent_auto_update": False}, token=self.admin)[0], 200)
        paused = json.loads(self.request("GET", same, token=self.NODE_TOKEN)[2])
        self.assertTrue(paused["unchanged"])
        self.assertNotIn("agent_sha256", paused)
        self.assertEqual(self.request("GET", artifact, token=self.NODE_TOKEN)[0], 403)
        self.assertEqual(self.request("PUT", path, body={"port": 10443}, token=self.admin)[0], 200)
        changed = json.loads(self.request("GET", same, token=self.NODE_TOKEN)[2])
        self.assertEqual(changed["config"]["inbounds"][0]["listen_port"], 10443)
        self.assertNotIn("agent_sha256", changed)
        self.assertEqual(self.request("PUT", path, body={"agent_auto_update": True}, token=self.admin)[0], 200)
        self.assertEqual(self.request("GET", artifact, token=self.NODE_TOKEN)[0], 200)
        self.assertEqual(self.request("PUT", path, body={"enabled": False}, token=self.admin)[0], 200)
        self.assertEqual(self.request("GET", artifact, token=self.NODE_TOKEN)[0], 403)

    def test_static_root_ignores_symlink_outside_dist(self):
        with tempfile.TemporaryDirectory(dir=self.base) as web:
            root = Path(web)
            (root / "index.html").write_text("public test index", encoding="utf-8")
            (root / "link.json").symlink_to(sbtool.paths(self.base)["settings"])
            with patch.object(server, "WEB_DIST", root):
                self.assertEqual(self.request("GET", "/link.json")[2], "public test index")

    def test_get_rejects_unsupported_body_framing(self):
        status, headers, _ = self.request("GET", "/api/meta", headers={"Content-Length": "1"}, body="x")
        self.assertEqual(status, 400)
        self.assertEqual(headers["Connection"], "close")
        self.assertEqual(self.request("GET", "/api/meta", headers={"Transfer-Encoding": "chunked"})[0], 400)


class RendererTests(unittest.TestCase):
    def test_no_usable_nodes_uses_builtin_status_only(self):
        status_node = {"name": "status", "server": "127.0.0.1", "port": 1, "socks": True}
        for kind, default in subscription_templates.DEFAULTS.items():
            subscription_templates.validate(kind, default)
            cfg = copy.deepcopy(default)
            cfg["test-custom"] = "custom content"
            status = subscription_templates.render(kind, [status_node], cfg)
            self.assertNotIn("custom content", status)
            self.assertNotIn("raw.githubusercontent.com", status)
            self.assertIn("status", status)

    def test_agent_consumes_heartbeat_even_when_core_hash_is_unchanged(self):
        with tempfile.TemporaryDirectory() as base:
            cfg = Path(base, "agent.json")
            cfg.write_text(json.dumps({"panel": "https://example.invalid", "token": "fake"}))
            spec = importlib.util.spec_from_file_location("_agent_under_test", Path(server.ROOT, "agent.py"))
            agent = importlib.util.module_from_spec(spec)
            with patch("builtins.open", side_effect=lambda file, *a, **kw: real_open(
                    cfg if os.fspath(file).endswith("/agent.json") else file, *a, **kw)), \
                    patch("os.path.exists", side_effect=lambda path: str(path).endswith("/agent.json")):
                spec.loader.exec_module(agent)
            with patch.object(agent, "api_json", return_value={"unchanged": True, "heartbeat_interval": 37}), \
                    patch.object(agent, "self_update"), patch.object(agent, "restart_singbox") as restart:
                self.assertFalse(agent.pull_config({"hash": "test"}))
                self.assertEqual(agent._report_interval, 37)
                restart.assert_not_called()
            agent.apply_agent_settings({"heartbeat_interval": -1})
            self.assertEqual(agent._report_interval, 37)


class ThroughputTests(unittest.TestCase):
    def test_history_keeps_real_multinode_samples_through_retries_and_stalls(self):
        with patch.object(server, "_RATES", {"servers": {}}):
            now = int(server.time.time())
            def report(sid, offset, up, down):
                with patch.object(server.time, "time", return_value=now + offset):
                    server.note_report_rates(sid, {"alice": [up, down]})
            report("a", -30, 500, 200)
            report("b", -30, 100, 40)
            report("a", -20, 200, 400)
            report("b", -20, 50, 20)  # 同秒只保留最终汇总
            report("a", -19, 40, 10)  # 短间隔先累计
            report("a", -10, 60, 90)
            for _ in range(2):
                snapshot = server.current_rates(include_history=True)
                self.assertEqual(snapshot["history"], [
                    {"rate_up": 25, "rate_down": 42, "sampled_at": (now - 20) * 1000},
                    {"rate_up": 15, "rate_down": 12, "sampled_at": (now - 10) * 1000},
                ])
                self.assertEqual(snapshot["total"], snapshot["history"][-1])
            with patch.object(server.time, "time", return_value=now + 91):
                stale = server.current_rates(include_history=True)
                self.assertEqual(stale["history"], [])
                self.assertEqual(stale["total"]["sampled_at"], 0)
                self.assertEqual(stale["last_sample_at"], (now - 10) * 1000)
            report("a", 92, 500000, 600000)  # 断流后只建基线，不将补报绘为尖峰
            report("a", 102, 0, 0)
            with patch.object(server.time, "time", return_value=now + 102):
                snapshot = server.current_rates(include_history=True)
                self.assertEqual(snapshot["history"], [
                    {"rate_up": 0, "rate_down": 0, "sampled_at": (now + 102) * 1000}])


real_open = open
