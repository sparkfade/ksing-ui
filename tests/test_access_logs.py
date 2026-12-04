from contextlib import closing
from pathlib import Path
import sqlite3
import tempfile
import unittest
from unittest.mock import patch

import access_logs


class AccessStoreTests(unittest.TestCase):
    def test_pagination_retention_and_retry_deduplication(self):
        with tempfile.TemporaryDirectory() as base:
            rows = [("node", f"{n:032x}", "owner", "example.test" if n < 54 else "192.0.2.1", n)
                    for n in range(55)]
            self.assertEqual(access_logs.query(base, "owner", 0, "", "", "events", 1), ([], [], False))
            self.assertFalse((Path(base) / access_logs.FILENAME).exists())
            self.assertEqual(access_logs.write(base, rows), 55)
            self.assertEqual(access_logs.write(base, rows), 0)
            self.assertEqual((Path(base) / access_logs.FILENAME).stat().st_mode & 0o777, 0o600)
            first, nodes, more = access_logs.query(base, "owner", 0, "", "", "events", 1)
            self.assertEqual((len(first), first[0]["at"], nodes, more), (50, 54, ["node"], True))
            last, _, more = access_logs.query(base, "owner", 0, "", "", "events", 2)
            self.assertEqual([r["at"] for r in last], [4, 3, 2, 1, 0])
            self.assertFalse(more)
            counts, _, _ = access_logs.query(base, "owner", 10, "node", "example.test", "sites", 1)
            self.assertEqual(counts, [{"node": "node", "site": "example.test", "count": 44, "at": 53}])
            access_logs.prune(base, 10)
            with closing(sqlite3.connect(Path(base) / access_logs.FILENAME)) as db:
                self.assertEqual(db.execute("SELECT MIN(at), COUNT(*) FROM events").fetchone(), (10, 45))

    def test_storage_cap_bounds_new_rows_and_does_not_share_between_accounts(self):
        with tempfile.TemporaryDirectory() as base, patch.object(access_logs, "MAX_ROWS", 3):
            rows = [("node", str(i), "first", "example.test", i) for i in range(4)]
            access_logs.write(base, rows)
            access_logs.write(base, [("node", "new", "second", "example.test", 5)])
            items, _, _ = access_logs.query(base, "first", 0, "", "", "events", 1)
            self.assertEqual([row["at"] for row in items], [3, 2])
            other, _, _ = access_logs.query(base, "second", 0, "", "", "sites", 1)
            self.assertEqual([row["count"] for row in other], [1])
