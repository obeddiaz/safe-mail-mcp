"""Digest: what is new in the labels that matter, since the last check. Read-only for the mailbox.

"New" means "not shown in a digest before", not "arrived after the last check": a message often
gets its label later (when rules are applied), and it must still show up once it has it.
"""

import re
import time
from datetime import datetime

from . import providers, query, store
from .sanitize import clean

DEFAULT_LABELS = ["Jobs/Recruiters", "Security", "Finance", "Review"]
FIRST_RUN_WINDOW = 24 * 3600      # first digest ever: the last day, not the whole mailbox
LATE_LABEL_WINDOW = 30 * 24 * 3600  # how far back a late-labelled message can still be "new"
SEEN_KEEP = 90 * 24 * 3600


def _window(con, since: str, now: int, account: str = "gmail") -> tuple[int, bool]:
    """(oldest message date to consider, whether already-shown messages are skipped)."""
    if since == "last_check":
        last = store.get_state(con, providers.account_key(account, "digest.last_check"))
        if last is None:
            return now - FIRST_RUN_WINDOW, True
        # Never earlier than what the first digest covered, or the second one would bring back a month.
        floor = int(store.get_state(con, providers.account_key(account, "digest.floor"), 0))
        return max(floor, min(int(last), now) - LATE_LABEL_WINDOW), True
    m = re.fullmatch(r"(\d+)\s*([hd])", since.strip().lower())
    if m:
        n, unit = int(m.group(1)), m.group(2)
        return now - n * (3600 if unit == "h" else 86400), False
    try:
        return int(datetime.strptime(since, "%Y-%m-%d").timestamp()), False
    except ValueError:
        raise ValueError("since must be 'last_check', a duration like '24h' or '7d', or a date YYYY-MM-DD.") from None


def build(con, prov: providers.Provider, since: str, labels: list[str], per_label: int, advance: bool) -> dict:
    account = prov.account
    key_last, key_floor = (providers.account_key(account, k) for k in ("digest.last_check", "digest.floor"))
    link = prov.linker(con)
    now = int(time.time())
    start, skip_seen = _window(con, since, now, account)
    previous = store.get_state(con, key_last)
    if since != "last_check":
        covers = f"messages dated in the last {since}" if since[-1] in "hd" else f"messages dated since {since}"
    elif previous is None:
        covers = "first digest: messages from the last 24 h"
    else:
        covers = f"not shown before; last check {datetime.fromtimestamp(int(previous)):%Y-%m-%d %H:%M}"
    by_id, by_name = query.label_maps(con, account)
    wanted, missing = [], []
    for name in labels:
        lid = by_name.get(name.strip().lower()) or (name if name in by_id else None)
        (wanted.append((lid, by_id[lid])) if lid else missing.append(name))

    shown: set[str] = set()
    sections, total = [], 0
    for lid, name in wanted:
        rows = con.execute(
            """SELECT m.id, m.thread_id, m.date, m.from_name, m.from_addr, m.subject, m.labels, m.web_link
               FROM messages m
               WHERE m.account=? AND instr(m.labels, ?)>0
                 AND instr(m.labels, ',SPAM,')=0 AND instr(m.labels, ',TRASH,')=0
                 AND instr(m.labels, ',SENT,')=0 AND instr(m.labels, ',DRAFT,')=0
                 AND m.date>=?
                 AND (? = 0 OR m.id NOT IN (SELECT id FROM digest_seen WHERE account=?))
               ORDER BY m.date DESC""",
            (account, f",{lid},", start, int(skip_seen), account),
        ).fetchall()
        rows = [r for r in rows if r["id"] not in shown]  # a message with two of these labels appears once
        shown.update(r["id"] for r in rows)
        total += len(rows)
        section = {"label": name, "new": len(rows)}
        if rows:
            section["items"] = [_line(r, link) for r in rows[:per_label]]
            if len(rows) > per_label:
                section["more"] = len(rows) - per_label
        sections.append(section)

    if advance:
        con.executemany("INSERT OR IGNORE INTO digest_seen(account,id,ts) VALUES(?,?,?)",
                        [(account, i, now) for i in shown])
        con.execute("DELETE FROM digest_seen WHERE account=? AND ts<?", (account, now - SEEN_KEEP))
        if since == "last_check":
            if previous is None:
                store.set_state(con, key_floor, start)
            store.set_state(con, key_last, now)
        con.commit()

    out = {"covers": covers, "total_new": total, "labels": sections}
    if not advance:
        out["covers"] += " (peek: not marked as seen)"
    if missing:
        out["missing_labels"] = missing
    return out


def _line(r, link) -> str:
    lbls = [x for x in r["labels"].split(",") if x]
    who = clean(r["from_name"], 40) or r["from_addr"]
    unread = "● " if "UNREAD" in lbls else ""
    when = datetime.fromtimestamp(r["date"]).strftime("%m-%d %H:%M")
    return f"{unread}{when} | {who} <{r['from_addr']}> | {clean(r['subject'], 90)} | {link(r['thread_id'] or r['id'], lbls, r)}"
