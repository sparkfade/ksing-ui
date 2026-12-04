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
        self.enter_patch("query_online_users", return_value=[])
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
