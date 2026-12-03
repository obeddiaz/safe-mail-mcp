"""Índice local en SQLite: solo metadatos, nunca cuerpos."""

import functools
import json
import os
import re
import sqlite3
import time

from . import config
from .config import ensure_dir

SCHEMA = """
CREATE TABLE IF NOT EXISTS messages(
    account TEXT NOT NULL,
    id TEXT NOT NULL,
    thread_id TEXT,
    date INTEGER,
    from_name TEXT,
    from_addr TEXT,
    from_domain TEXT,
    reply_to TEXT,
    to_addrs TEXT,
    subject TEXT,
    labels TEXT,              -- formato ",ID1,ID2," para buscar con instr()
    size INTEGER,
    list_unsubscribe INTEGER,
    list_id TEXT,
    bulk INTEGER,
    spf TEXT, dkim TEXT, dmarc TEXT,
    PRIMARY KEY(account, id)
);
CREATE INDEX IF NOT EXISTS ix_msg_domain ON messages(account, from_domain);
CREATE INDEX IF NOT EXISTS ix_msg_addr ON messages(account, from_addr);
CREATE INDEX IF NOT EXISTS ix_msg_date ON messages(account, date);

CREATE TABLE IF NOT EXISTS labels(
    account TEXT, id TEXT, name TEXT, type TEXT,
    PRIMARY KEY(account, id)
);
CREATE TABLE IF NOT EXISTS state(key TEXT PRIMARY KEY, value TEXT);
CREATE TABLE IF NOT EXISTS plans(
    id TEXT PRIMARY KEY, created INTEGER, account TEXT, description TEXT,
    ids TEXT, add_labels TEXT, remove_labels TEXT, applied INTEGER DEFAULT 0
);
CREATE TABLE IF NOT EXISTS rules(
    id TEXT PRIMARY KEY, name TEXT NOT NULL UNIQUE COLLATE NOCASE, priority INTEGER NOT NULL,
    enabled INTEGER NOT NULL DEFAULT 1, spec TEXT NOT NULL, created INTEGER, updated INTEGER
);
CREATE TABLE IF NOT EXISTS digest_seen(
    account TEXT NOT NULL, id TEXT NOT NULL, ts INTEGER NOT NULL,
    PRIMARY KEY(account, id)
);
CREATE TABLE IF NOT EXISTS actions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT, ts INTEGER, account TEXT,
    description TEXT, changes TEXT, undone INTEGER DEFAULT 0
);
"""

COLUMNS = [
    "account", "id", "thread_id", "date", "from_name", "from_addr", "from_domain",
    "reply_to", "to_addrs", "subject", "labels", "size", "list_unsubscribe",
    "list_id", "bulk", "spf", "dkim", "dmarc", "web_link", "folder_id",
]


def connect() -> sqlite3.Connection:
    ensure_dir()
    con = sqlite3.connect(config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    # WAL: Claude puede leer el índice mientras el sync de la terminal escribe.
    con.execute("PRAGMA journal_mode=WAL")
    con.create_function("regexp", 2, _regexp, deterministic=True)
    con.executescript(SCHEMA)
    _migrate(con)
    os.chmod(config.DB_PATH, 0o600)
    return con


# Columns added after the first release: (table, column, SQL definition).
MIGRATIONS = [
    # kind: what apply_action does with the plan ('labels' for now).
    # groups: JSON list of {"ids": [...], "add": [...], "remove": [...]}; lets one plan give
    # different messages different changes (rules engine). Legacy plans use ids/add_labels/remove_labels.
    ("plans", "kind", "TEXT NOT NULL DEFAULT 'labels'"),
    ("plans", "groups", "TEXT"),
    # meta: JSON with extra data for apply_action (e.g. the rules cursor to advance).
    ("plans", "meta", "TEXT"),
    # indexed_at: when this server first stored the message; run_rules(since='last_sync') uses it,
    # so mail that arrives late with an old date is still caught. NULL for rows from before this column.
    ("messages", "indexed_at", "INTEGER"),
    # Outlook: the message's webLink (its ItemID is not the immutable id, so it is stored, not built)
    # and the folder it is in (moves are tracked by it; undo of a move in M4 needs it). NULL for Gmail.
    ("messages", "web_link", "TEXT"),
    ("messages", "folder_id", "TEXT"),
]


def _migrate(con) -> None:
    for table, col, ddl in MIGRATIONS:
        have = {r[1] for r in con.execute(f"PRAGMA table_info({table})")}
        if col not in have:
            con.execute(f"ALTER TABLE {table} ADD COLUMN {col} {ddl}")
    con.commit()


def get_state(con, key, default=None):
    r = con.execute("SELECT value FROM state WHERE key=?", (key,)).fetchone()
    return r[0] if r else default


def set_state(con, key, value):
    if value is None:
        con.execute("DELETE FROM state WHERE key=?", (key,))
    else:
        con.execute("INSERT OR REPLACE INTO state(key,value) VALUES(?,?)", (key, str(value)))
    con.commit()


def upsert_message(con, row: dict):
    # Keeps the first indexed_at when a message is fetched again.
    con.execute(
        f"INSERT OR REPLACE INTO messages({','.join(COLUMNS)}, indexed_at) "
        f"VALUES({','.join('?' * len(COLUMNS))}, COALESCE("
        "(SELECT indexed_at FROM messages WHERE account=? AND id=?), ?))",
        [*(row.get(c) for c in COLUMNS), row["account"], row["id"], row.get("indexed_at") or int(time.time())],
    )


@functools.lru_cache(maxsize=256)
def _compiled(pattern: str) -> re.Pattern:
    return re.compile(pattern, re.IGNORECASE)


def check_regex(pattern: str) -> None:
    try:
        _compiled(pattern)
    except re.error as e:
        raise ValueError(f"Invalid regular expression {pattern!r}: {e}") from None


def _regexp(pattern, value) -> int:
    return int(bool(value) and _compiled(pattern).search(value) is not None)


def delete_messages(con, account, ids) -> int:
    """Deletes from the index; returns how many rows were really there (not how many ids were given)."""
    cur = con.executemany("DELETE FROM messages WHERE account=? AND id=?", [(account, i) for i in ids])
    return max(cur.rowcount, 0)


def get_labels_of(con, account, ids) -> dict[str, set[str]]:
    out = {}
    for chunk in _chunks(list(ids), 900):
        q = f"SELECT id, labels FROM messages WHERE account=? AND id IN ({','.join('?' * len(chunk))})"
        for r in con.execute(q, [account, *chunk]):
            out[r["id"]] = {x for x in r["labels"].split(",") if x}
    return out


def set_labels(con, account, msg_id, labels: set[str]):
    con.execute(
        "UPDATE messages SET labels=? WHERE account=? AND id=?",
        ("," + ",".join(sorted(labels)) + ",", account, msg_id),
    )


def _chunks(seq, n):
    for i in range(0, len(seq), n):
        yield seq[i : i + n]


chunks = _chunks
dumps = json.dumps
loads = json.loads
