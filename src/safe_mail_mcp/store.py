"""Índice local en SQLite: solo metadatos, nunca cuerpos."""

import json
import os
import sqlite3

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
CREATE TABLE IF NOT EXISTS actions(
    id INTEGER PRIMARY KEY AUTOINCREMENT, plan_id TEXT, ts INTEGER, account TEXT,
    description TEXT, changes TEXT, undone INTEGER DEFAULT 0
);
"""

COLUMNS = [
    "account", "id", "thread_id", "date", "from_name", "from_addr", "from_domain",
    "reply_to", "to_addrs", "subject", "labels", "size", "list_unsubscribe",
    "list_id", "bulk", "spf", "dkim", "dmarc",
]


def connect() -> sqlite3.Connection:
    ensure_dir()
    con = sqlite3.connect(config.DB_PATH, timeout=30)
    con.row_factory = sqlite3.Row
    # WAL: Claude puede leer el índice mientras el sync de la terminal escribe.
    con.execute("PRAGMA journal_mode=WAL")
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
    con.execute(
        f"INSERT OR REPLACE INTO messages({','.join(COLUMNS)}) VALUES({','.join('?' * len(COLUMNS))})",
        [row[c] for c in COLUMNS],
    )


def delete_messages(con, account, ids):
    con.executemany("DELETE FROM messages WHERE account=? AND id=?", [(account, i) for i in ids])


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
