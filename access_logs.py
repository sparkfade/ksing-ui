"""Central, bounded storage for connection metadata; no node-side spool."""

from contextlib import closing
import ipaddress
import os
from pathlib import Path
import re
import sqlite3


MAX_BATCH = 512
MAX_ROWS = 500_000
PAGE_SIZE = 50
DAY_MS = 86_400_000
FILENAME = "access-logs.sqlite3"
_SCHEMA = """
CREATE TABLE IF NOT EXISTS events (
    seq INTEGER PRIMARY KEY,
    node TEXT NOT NULL,
    event TEXT NOT NULL,
    account TEXT NOT NULL,
    site TEXT NOT NULL,
    at INTEGER NOT NULL,
    UNIQUE(node, event)
);
CREATE INDEX IF NOT EXISTS events_account_at ON events(account, at DESC, seq DESC);
CREATE INDEX IF NOT EXISTS events_at ON events(at);
"""


def site_name(value):
    if not isinstance(value, str) or not 0 < len(value) <= 253 or "%" in value:
        return None
    try:
        return str(ipaddress.ip_address(value))
    except ValueError:
        pass
    value = value.rstrip(".").lower()
    if value and all(re.fullmatch(r"[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?", label)
                     for label in value.split(".")):
        return value
    return None


def account_key(name, user):
    return user.get("access_log_id") or "legacy:%s:%d" % (name, user.get("created_at") or 0)


def _open(base, create=False):
    path = os.path.join(base, FILENAME)
    if create:
        fd = os.open(path, os.O_WRONLY | os.O_CREAT, 0o600)
        os.close(fd)
    # Never recreate a deleted DB on a read or maintenance call.
    conn = sqlite3.connect(Path(path).absolute().as_uri() + "?mode=rw", uri=True, timeout=2)
    try:
        conn.execute("PRAGMA secure_delete = ON")
        if create:
            conn.execute("PRAGMA auto_vacuum = FULL")
            conn.executescript(_SCHEMA)
    except Exception:
        conn.close()
        raise
    return conn


def write(base, rows):
    if not rows:
        return 0
    with closing(_open(base, create=True)) as db, db:
        db.executemany("INSERT OR IGNORE INTO events(node,event,account,site,at) VALUES (?,?,?,?,?)", rows)
        added = db.total_changes
        db.execute("DELETE FROM events WHERE seq <= (SELECT MAX(seq) FROM events) - ?", (MAX_ROWS,))
    return added


def prune(base, cutoff):
    if not os.path.isfile(os.path.join(base, FILENAME)):
        return
    with closing(_open(base)) as db, db:
        db.execute("DELETE FROM events WHERE at < ?", (cutoff,))


def query(base, account, cutoff, node, site, view, page):
    if not os.path.isfile(os.path.join(base, FILENAME)):
        return [], [], False
    where = "account = ? AND at >= ?"
    args = [account, cutoff]
    if node:
        where += " AND node = ?"
        args.append(node)
    if site:
        where += " AND site = ?"
        args.append(site)
    columns = ("node, site, COUNT(*) AS count, MAX(at) AS at" if view == "sites"
               else "node, site, at")
    order = (" GROUP BY node, site ORDER BY count DESC, at DESC, node, site" if view == "sites"
             else " ORDER BY at DESC, seq DESC")
    with closing(_open(base)) as db:
        db.row_factory = sqlite3.Row
        nodes = [row[0] for row in db.execute(
            "SELECT DISTINCT node FROM events WHERE account = ? AND at >= ? ORDER BY node", (account, cutoff))]
        rows = [dict(row) for row in db.execute(
            f"SELECT {columns} FROM events WHERE {where}{order} LIMIT ? OFFSET ?",
            (*args, PAGE_SIZE + 1, (page - 1) * PAGE_SIZE))]
    return rows[:PAGE_SIZE], nodes, len(rows) > PAGE_SIZE
