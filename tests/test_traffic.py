import tempfile
import unittest
from pathlib import Path
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from unittest.mock import patch

import sbtool


class TrafficBillingTests(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.base = tmp.name
        sbtool.save_servers(self.base, {"standard": {}, "discount": {"traffic_multiplier_pct": 33},
                                        "premium": {"traffic_multiplier_pct": 205}})

    def test_existing_totals_and_offsets_are_not_repriced(self):
        legacy = {"users": {"alice": {"up": 150, "down": 300}},
                  "servers": {"standard": {"up": 150, "down": 300, "users": {"alice": {"up": 150, "down": 300}}}},
                  "offsets": {"alice": {"up": 100, "down": 120, "since": 1}}}
        sbtool.save_json(sbtool.paths(self.base)["traffic"], legacy)
        sbtool.add_traffic(self.base, "standard", {"alice": [100, 200]})
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), {"up": 150, "down": 380})
        # 超过浮点可精确表示的整数范围也不得丢字节。
        big = (1 << 60) - 1
        sbtool.add_traffic(self.base, "premium", {"alice": [big, 100]})
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), {"up": 150 + big * 205 // 100, "down": 585})
        node_user = sbtool.load_traffic(self.base)["servers"]["premium"]["users"]["alice"]
        self.assertEqual(node_user, {"up": big, "down": 100, "billed": {
            "up": big * 205 // 100, "down": 205, "tracked_up": big, "tracked_down": 100}})

    def test_concurrent_nodes_small_reports_and_duplicate_retries(self):
        # 同一用户在两个节点的余数分别相加；每笔取整或节点间并发覆盖都会少记。
        def report(node):
            for i in range(12):
                stats = {"alice": [2, 1], "bob": [1, 3]}
                self.assertTrue(sbtool.add_traffic(self.base, node, stats, str(i)))
                self.assertFalse(sbtool.add_traffic(self.base, node, stats, str(i)))
        with ThreadPoolExecutor(max_workers=2) as pool:
            list(pool.map(report, ("discount", "premium")))
        sums = sbtool.load_traffic(self.base)
        self.assertEqual(sums["users"]["alice"], {"up": 57, "down": 28})
        self.assertEqual(sums["users"]["bob"], {"up": 28, "down": 85})
        for node in ("discount", "premium"):
            self.assertEqual(sums["servers"][node]["up"], 36)
            self.assertEqual(sums["servers"][node]["down"], 48)
        for name, total in sums["users"].items():
            for direction in ("up", "down"):
                self.assertEqual(sum(node["users"][name]["billed"][direction] for node in sums["servers"].values()),
                                 total[direction])

    def test_manual_and_monthly_resets_clear_fraction_before_next_report(self):
        sbtool.save_users(self.base, {"alice": {"reset_day": 31}})
        stats = {"alice": [3, 7]}  # 0.99 上传，2.31 下载
        before = datetime(2026, 2, 27, 23, 59).timestamp()
        after = datetime(2026, 2, 28, 0, 1).timestamp()  # 短月在月末重置
        sbtool.add_traffic(self.base, "discount", stats, "1", before)
        sbtool.add_traffic(self.base, "discount", stats, "2", after)
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), {"up": 0, "down": 2})
        self.assertEqual(sbtool.load_traffic(self.base)["offsets"]["alice"]["actual"], {"up": 3, "down": 7})
        sbtool.add_traffic(self.base, "discount", stats, "3", after + 10)
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), {"up": 1, "down": 4})
        sbtool.reset_user_usage(self.base, "alice")
        sbtool.add_traffic(self.base, "discount", stats, "4")
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), {"up": 0, "down": 2})
        server = sbtool.load_traffic(self.base)["servers"]["discount"]
        self.assertEqual((server["up"], server["down"]), (12, 28))
        self.assertEqual(server["users"]["alice"]["billed"],
                         {"up": 1, "down": 8, "tracked_up": 12, "tracked_down": 28})

    def test_unreadable_ledger_is_not_zero_and_can_be_rebuilt_from_backup(self):
        fp = Path(sbtool.paths(self.base)["traffic"])
        original = b'{"users":'
        fp.write_bytes(original)
        with self.assertRaises(RuntimeError):
            sbtool.effective_usage(self.base, "alice")
        with patch.object(sbtool.shutil, "copyfileobj", side_effect=OSError("no space")):
            with self.assertRaises(OSError):
                sbtool.reset_all_traffic(self.base)
        self.assertEqual(fp.read_bytes(), original)
        self.assertEqual(list(fp.parent.glob("traffic-backup-*")), [])
        reset = sbtool.reset_all_traffic(self.base)
        self.assertEqual(Path(self.base, reset["backup"]).read_bytes(), original)
        self.assertEqual(sbtool.effective_usage(self.base, "alice"), {"up": 0, "down": 0})
