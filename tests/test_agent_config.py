"""配置首次落盘与已有流量保护：只在临时节点目录运行。"""
import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


class ConfigApplyTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.dir = Path(tmp.name)
        script = self.dir / "agent.py"
        shutil.copyfile(Path(__file__).resolve().parents[1] / "agent.py", script)
        (self.dir / "agent.json").write_text(json.dumps({
            "panel": "https://example.invalid", "token": "fixture", "dir": tmp.name,
        }))
        spec = importlib.util.spec_from_file_location("_node_config_test", script)
        self.agent = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(self.agent)
        self.live = self.dir / "config.json"
        self.cfg = {"inbounds": [], "outbounds": [{"type": "direct"}]}
        self.bundle = {"hash": "new", "config": self.cfg}
        self.get = self.enter_patch("api_json", return_value=self.bundle)
        self.restart = self.enter_patch("restart_singbox")
        self.enter_patch("wait_stats_ready", return_value=True)
        self.running = self.enter_patch("singbox_running", return_value=False)
        self.sample = self.enter_patch("_sample_traffic", side_effect=ConnectionRefusedError("core stopped"))

    def enter_patch(self, name, **kwargs):
        p = patch.object(self.agent, name, **kwargs)
        self.addCleanup(p.stop)
        return p.start()

    def test_fresh_install_activates_valid_config_before_start(self):
        state = {"hash": "stale"}  # 即使旧状态文件仍在，配置缺失也须请求完整配置
        observed = []
        self.restart.side_effect = lambda: observed.append(json.loads(self.live.read_bytes()))
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            self.assertTrue(self.agent.pull_config(state))
        self.assertEqual(observed, [self.cfg])
        self.assertEqual(self.live.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.agent.load_state(), {"hash": "new"})
        self.get.assert_called_once_with("GET", "/agent/config?hash=&wait=0", timeout=45)
        self.sample.assert_not_called()
        self.assertEqual(self.agent._build_traffic_snapshot({"alice": [1000, 0]}, "first-core")["stats"],
                         {"alice": [1000, 0]})

    def test_certificate_regeneration_uses_target_domain_script_and_reports_failure(self):
        cfg = {"inbounds": [{"tls": {"certificate_path": str(self.dir / "cert.pem"),
                                     "key_path": str(self.dir / "key.pem")}}]}
        self.get.return_value = {"cert_mode": "selfip", "self_cert_domain": "Example.COM"}
        (self.dir / "faketls.sh").write_text("#!/bin/sh\n")
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "DNS lookup failed")) as run:
            with self.assertRaisesRegex(RuntimeError, "DNS lookup failed"):
                self.agent.ensure_cert_files(cfg)
            cmd = run.call_args.args[0]
            self.assertEqual(cmd[:2], ["bash", str(self.dir / "faketls.sh")])
            self.assertEqual(cmd[2:], ["Example.COM", str(self.dir)])
            self.assertEqual(run.call_args.kwargs["timeout"], 90)
        (self.dir / "faketls.sh").unlink()
        with patch.object(self.agent.os.path, "isfile", side_effect=lambda p: p not in
                          (str(self.dir / "faketls.sh"), str(self.dir / "cert.pem"), str(self.dir / "key.pem"))), \
                patch.object(self.agent, "api", return_value=b"#!/bin/sh\n") as download, \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)) as run:
            self.agent.ensure_cert_files(cfg)
            download.assert_called_once_with("GET", "/agent/faketls.sh", max_bytes=1024 * 1024)
            self.assertEqual((self.dir / "faketls.sh").stat().st_mode & 0o777, 0o700)
            self.assertEqual(run.call_args.args[0][2:], ["Example.COM", str(self.dir)])
        with open(self.dir / "faketls.json", "w") as f:
            json.dump({"domain": "example.com", "dns": ["192.0.2.1"], "spki_pin": "A" * 43 + "=",
                       "fetched_serial": "01ABCDEF", "fetched_sans": ["example.com", "*.example.com"]}, f)
        info = self.agent.cert_info()
        self.assertEqual(info["self_cert"]["status"], "ready")
        self.assertEqual(info["self_cert"]["dns"], ["192.0.2.1"])
        self.assertEqual(info["self_cert"]["fetched_serial"], "01ABCDEF")
        self.assertEqual(info["self_cert"]["fetched_sans"], ["example.com", "*.example.com"])
        self.assertIsNone(info["cert"])
        with open(self.dir / "faketls.json", "w") as f:
            f.write("{")
        self.assertEqual(self.agent.cert_info()["self_cert"]["status"], "failed")

    def test_first_report_sends_public_ip_without_a_stats_listener(self):
        self.enter_patch("cached_public_ips", return_value={"ipv4": "192.0.2.10", "ipv6": ""})
        self.agent.report({})
        method, path, body = self.get.call_args.args
        self.assertEqual((method, path), ("POST", "/agent/report"))
        self.assertEqual(body["public_ipv4"], "192.0.2.10")
        self.assertEqual(body["stats"], {})
        self.assertFalse(body["traffic_sample_ok"])
        self.assertFalse(body["sb_running"])
        self.sample.assert_not_called()

    def test_global_reset_rebases_and_drops_pending_only_after_successful_sampling(self):
        self.running.return_value = True
        self.enter_patch("cached_public_ips", return_value={"ipv4": "", "ipv6": ""})
        self.enter_patch("query_user_connections", return_value={})
        self.agent.save_baseline({"alice": [100, 20]}, "core")
        pending = {"id": "a" * 32, "stats": {"alice": [50, 0]}, "target": {"alice": [150, 20]}, "epoch": "core"}
        self.agent.save_pending(pending)
        epoch = "b" * 32
        self.get.return_value = {"ok": True, "accounted": False, "traffic_epoch": epoch}
        with self.assertRaises(ConnectionRefusedError):
            self.agent.report({})
        self.assertEqual(self.agent.load_pending(), pending)
        self.assertEqual(self.agent.load_baseline()["counters"], {"alice": [100, 20]})
        self.sample.side_effect = None
        self.sample.return_value = ({"alice": [200, 30]}, "core")
        self.agent.report({})
        self.assertIsNone(self.agent.load_pending())
        self.assertEqual(self.agent.load_baseline()["traffic_epoch"], epoch)
        self.assertEqual(self.agent.load_baseline()["counters"], {"alice": [200, 30]})

        # 模拟保存新基线后、删除旧批次前进程退出。再次采样不能跳过新账期的增量。
        self.agent.save_pending(pending)
        self.get.return_value = {"ok": True, "accounted": True}
        self.sample.return_value = ({"alice": [207, 34]}, "core")
        self.agent.report({})
        body = self.get.call_args.args[2]
        self.assertEqual(body["traffic_epoch"], epoch)
        self.assertEqual(body["stats"], {"alice": [7, 4]})
        self.assertNotEqual(body["report_id"], pending["id"])
        self.assertEqual(self.agent.load_baseline()["traffic_epoch"], epoch)
        self.assertIsNone(self.agent.load_pending())
        self.restart.assert_not_called()

    def test_connection_snapshot_keeps_only_distinct_client_ips_from_anytls(self):
        self.live.write_text(json.dumps({"services": [{"tag": "ksing-presence", "listen": "127.0.0.1",
                                                      "listen_port": 18900, "secret": "fixture"}]}))
        output = "\n".join([
            "anytls/anytls-in\talice\t192.0.2.3:2586",
            "anytls/anytls-in\talice\t[::ffff:192.0.2.3]:2587",
            "anytls/anytls-in\talice\t[2001:db8::1]:2588",
            "anytls/anytls-in\tbob\tbad.example:2589",
            "anytls/anytls-in\tunknown/user\t192.0.2.4:2590",
            "direct/other\tunrelated\t192.0.2.5:2591",
        ])
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)) as run:
            self.assertEqual(self.agent.query_user_connections(),
                             {"alice": ["192.0.2.3", "2001:db8::1"], "bob": []})
            self.assertIn("inbound,user,source", run.call_args.args[0])
        with patch.object(self.agent, "IS_HTTPS", False), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0, output)) as run:
            self.assertEqual(self.agent.query_user_connections(), {"alice": [], "bob": []})
            self.assertIn("inbound,user", run.call_args.args[0])

    def test_user_rates_use_only_fresh_core_samples_and_not_pending_batches(self):
        self.running.return_value = True
        self.enter_patch("cached_public_ips", return_value={"ipv4": "", "ipv6": ""})
        self.enter_patch("query_user_connections", return_value={"alice": ["192.0.2.3"], "idle": []})
        self.sample.side_effect = None
        self.sample.return_value = ({"alice": [100, 200]}, "core")
        with patch.object(self.agent.time, "monotonic", return_value=100):
            self.agent.report({})
        first = self.get.call_args.args[2]
        self.assertEqual(first["online_users"], ["alice", "idle"])
        self.assertEqual(first["client_ips"], {"alice": ["192.0.2.3"]})
        self.assertNotIn("user_rates", first)

        self.agent.save_pending({"id": "a" * 32, "stats": {"alice": [900, 900]},
                                 "target": {"alice": [100, 200]}, "epoch": "core"})
        with patch.object(self.agent.time, "monotonic", return_value=105):
            self.agent.report({})
        retry = self.get.call_args.args[2]
        self.assertEqual(retry["stats"], {"alice": [900, 900]})
        self.assertNotIn("user_rates", retry)
        self.assertEqual(self.sample.call_count, 1)

        self.sample.return_value = ({"alice": [250, 250]}, "core")
        with patch.object(self.agent.time, "monotonic", return_value=110):
            self.agent.report({})
        next_report = self.get.call_args.args[2]
        self.assertEqual(next_report["stats"], {"alice": [150, 50]})
        self.assertEqual(next_report["user_rates"], {"alice": [15, 5], "idle": [0, 0]})
        self.sample.return_value = ({"alice": [260, 300]}, "new-core")
        with patch.object(self.agent.time, "monotonic", return_value=115):
            self.agent.report({})
        self.assertNotIn("user_rates", self.get.call_args.args[2])  # 没有同一代际的两次样本
        self.assertEqual(self.agent._sample_user_rates((155, "new-core", {"alice": [400, 500]}), ["alice"]), {})

    def test_live_connections_use_raw_core_counters_exclude_closed_rows_and_bound_the_snapshot(self):
        def uint(key, value):
            return self.agent.pb_varint(key << 3) + self.agent.pb_varint(value)

        def text(key, value):
            data = value.encode() if isinstance(value, str) else value
            return self.agent.pb_varint((key << 3) | 2) + self.agent.pb_varint(len(data)) + data

        cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        other = "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb"

        def connection(ident, name, source, target, domain="", closed=0):
            data = (text(1, ident) + text(2, "anytls-in") + text(3, "anytls") + text(5, "tcp")
                    + text(6, source) + text(7, target) + text(8, domain) + text(10, name)
                    + uint(12, 1796440000000) + uint(13, closed) + uint(16, 70) + uint(17, 90))
            return text(1, text(3, data))

        encoded = (connection(cid, "alice", "[::ffff:192.0.2.3]:1000", "192.0.2.44:443", "Example.Test.")
                   + connection(other, "alice", "[2001:db8::4]:2000", "[2001:db8::99]:80")
                   + connection("cccccccc-cccc-4ccc-8ccc-cccccccccccc", "closed", "192.0.2.6:3000", "closed.test:80", closed=1)
                   + uint(2, 1))
        users, rows, truncated = self.agent._decode_live_connections(encoded)
        self.assertEqual(users, {"alice": ["192.0.2.3", "2001:db8::4"]})
        self.assertEqual(truncated, [])
        self.assertEqual(rows[cid]["site"], "example.test")
        self.assertEqual(rows[other]["site"], "2001:db8::99")
        self.assertEqual(rows[other]["port"], 80)
        with patch.object(self.agent, "MAX_USER_CONNECTIONS", 1):
            names, limited, truncated = self.agent._decode_live_connections(encoded)
        self.assertEqual(names, users)  # 明细截断不影响在线及来源识别
        self.assertEqual(list(limited), [cid])
        self.assertEqual(truncated, ["alice"])
        with patch.object(self.agent.time, "monotonic", return_value=100):
            self.assertEqual(self.agent.connection_rates(rows), {})
        rows[cid]["counters"] = (110, 150)
        rows[other]["counters"] = (1, 2)  # 计数器回退不能算速度
        with patch.object(self.agent.time, "monotonic", return_value=105):
            self.assertEqual(self.agent.connection_rates(rows), {cid: [8, 12]})
        with patch.object(self.agent.time, "monotonic", return_value=200):
            self.assertEqual(self.agent.connection_rates(rows), {})

    def test_close_uses_the_current_local_snapshot_exact_id_and_user_and_returns_only_results(self):
        self.agent.apply_agent_settings({"live_connections": True})
        self.enter_patch("presence_service", return_value={"listen_port": 18900, "secret": "fixture"})
        cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        rows = {cid: {"user": "alice"}}
        actions = [
            {"request": "a" * 32, "connection": cid, "user": "other"},
            {"request": "b" * 32, "connection": "--all", "user": "alice"},
            {"request": "c" * 32, "connection": cid, "user": "alice"},
            {"request": "d" * 32, "connection": "bbbbbbbb-bbbb-4bbb-8bbb-bbbbbbbbbbbb", "user": "alice"},
        ]
        with patch.object(subprocess, "run") as run:
            self.agent.close_live_connections(actions, rows, [])
            run.assert_called_once()
            self.assertEqual(run.call_args.args[0][1:], [
                "api", "connection", "close", cid, "--url", "http://127.0.0.1:18900",
            ])
            self.assertEqual(run.call_args.kwargs["env"]["BOX_API_SECRET"], "fixture")
            self.get.assert_called_once_with("POST", "/agent/connection-results", {
                "results": [["a" * 32, "failed"], ["c" * 32, "closed"], ["d" * 32, "gone"]],
            }, timeout=5)
            run.reset_mock()
            self.get.reset_mock()
            with patch.object(self.agent, "IS_HTTPS", False):
                self.agent.close_live_connections(actions, rows, [])
            run.assert_not_called()
            self.get.assert_not_called()

    def test_live_connections_advance_during_pending_billing_and_never_upload_over_http(self):
        self.running.return_value = True
        self.sample.side_effect = None
        self.sample.return_value = ({"alice": [100, 200]}, "core")
        self.enter_patch("cached_public_ips", return_value={"ipv4": "", "ipv6": ""})
        self.enter_patch("query_user_connections", return_value={"alice": []})
        self.agent.apply_agent_settings({"live_connections": True})
        cid = "aaaaaaaa-aaaa-4aaa-8aaa-aaaaaaaaaaaa"
        row = {"id": cid, "user": "alice", "client_ip": "192.0.2.3", "site": "active.test",
               "port": 443, "network": "tcp", "created_at": 1796440000000, "counters": (100, 200)}
        snapshot = self.enter_patch("query_live_connections", return_value=({"alice": ["192.0.2.3"]}, {cid: row}, []))
        self.get.return_value = {"accounted": True}
        with patch.object(self.agent.time, "monotonic", return_value=100):
            self.agent.report({})
        self.assertIsNone(self.get.call_args.args[2]["live_connections"]["rows"][0]["rate"])
        self.agent.save_pending({"id": "a" * 32, "stats": {"alice": [999, 999]},
                                 "target": {"alice": [100, 200]}, "epoch": "core"})
        row["counters"] = (125, 260)
        with patch.object(self.agent.time, "monotonic", return_value=105):
            self.agent.report({})
        details = self.get.call_args.args[2]["live_connections"]["rows"][0]
        self.assertNotIn("counters", details)
        self.assertEqual(details["rate"], [5, 12])
        self.assertEqual(self.get.call_args.args[2]["stats"], {"alice": [999, 999]})
        snapshot.reset_mock()
        with patch.object(self.agent, "IS_HTTPS", False):
            self.agent.report({})
        snapshot.assert_not_called()
        self.assertNotIn("live_connections", self.get.call_args.args[2])
        self.assertNotIn("client_ips", self.get.call_args.args[2])

    def test_access_event_stream_decodes_only_destinations_and_buffers_in_memory(self):
        def var(n):
            return self.agent.pb_varint(n)
        def field(k, value):
            value = value if isinstance(value, bytes) else value.encode()
            return var((k << 3) | 2) + var(len(value)) + value
        def uint(k, v):
            return var(k << 3) + var(v)
        def msg(conn_id, *, domain="", target="192.0.2.100:443", kind=0, inbound="anytls"):
            conn = (field(1, conn_id) + field(2, "anytls-in") + field(3, inbound) +
                    field(6, "192.0.2.200:33209") + field(7, target) + field(8, domain) +
                    field(10, "alice") + uint(12, 1500))
            return field(1, uint(1, kind) + field(3, conn))
        data = (msg("a" * 32, domain="Example.Test.") + msg("b" * 32, target="[2001:0db8::5]:443", kind=2)
                + msg("c" * 32, domain="other.test", kind=1) + msg("d" * 32, inbound="socks")
                + msg("e" * 32, domain="https://secret.example/path", target="invalid/path:80"))
        entries = list(self.agent._decode_access_events(data))
        self.assertEqual(entries, [["a" * 32, "alice", "example.test", 1500],
                                   ["b" * 32, "alice", "2001:db8::5", 1500]])
        self.agent.apply_agent_settings({"access_log_since": 1200})
        with patch.object(self.agent, "ACCESS_BUFFER", 1):
            self.assertTrue(self.agent.queue_access_event(1200, ["d" * 32, "alice", "old.example", 1000]))
            self.assertEqual(len(self.agent._ACCESS_QUEUE), 0)
            for event in entries + entries:  # 新建、关闭及重连快照只计一次
                self.assertTrue(self.agent.queue_access_event(1200, event))
            self.assertEqual(list(self.agent._ACCESS_QUEUE.values()), [entries[-1]])
        self.assertEqual(sorted(p.name for p in self.dir.iterdir()), ["agent.json", "agent.py"])
        self.agent.apply_agent_settings({"access_log_since": 0})
        self.assertEqual(len(self.agent._ACCESS_QUEUE), 0)
        self.assertFalse(self.agent.queue_access_event(1200, entries[0]))
        with patch.object(self.agent, "IS_HTTPS", False):
            self.agent.apply_agent_settings({"access_log_since": 1500})
        self.assertEqual(self.agent._ACCESS_POLICY, 0)

    def test_failed_snapshot_only_blocks_replacement_while_core_is_running(self):
        self.live.write_text('{"old": true}')
        state = {"hash": "old"}
        self.running.return_value = True
        with patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 0)):
            self.assertIsNone(self.agent.pull_config(state))
            self.restart.assert_not_called()
            self.assertEqual(json.loads(self.live.read_bytes()), {"old": True})
            self.assertEqual(state, {"hash": "old"})
            self.running.return_value = False
            self.assertTrue(self.agent.pull_config(state))
        self.assertEqual(json.loads(self.live.read_bytes()), self.cfg)
        self.restart.assert_called_once()

    def test_once_check_failure_does_not_start_core_or_write_hash(self):
        self.enter_patch("report")
        self.enter_patch("acquire_instance_lock")
        with patch.object(self.agent.sys, "argv", ["agent.py", "--once"]), \
                patch.object(subprocess, "run", return_value=subprocess.CompletedProcess([], 1, "", "bad config")):
            with self.assertRaises(RuntimeError):
                self.agent.main()
        self.restart.assert_not_called()
        self.assertFalse(self.live.exists())
        self.assertEqual(self.agent.load_state(), {})
        self.assertEqual(list(self.dir.glob(".config-*.json")), [])
