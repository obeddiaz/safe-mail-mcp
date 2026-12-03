"""Outlook (Microsoft Graph) into the shared index: metadata only, folders as labels.

Every Graph call goes through graph.GraphClient, which refuses any message request without an explicit
$select or with body/bodyPreview/uniqueBody/attachments, and always asks for immutable ids.

Mapping (docs/outlook-plan.md): a message is in exactly one folder. Well-known folders become the
canonical system labels (Inbox -> INBOX, Sent Items -> SENT, Drafts -> DRAFT, Junk Email -> SPAM,
Deleted Items -> TRASH, Archive -> ARCHIVE, ...); custom folders become `Folder:<folder id>`; anything
below Junk Email / Deleted Items also carries SPAM / TRASH. A custom folder's label name is its path,
and folders inside the Inbox are named from the Inbox down (Inbox/Finance is "Finance"), because that is
where this server creates folders; if a top-level folder has the same first name, the Inbox ones keep
the "Inbox/" prefix so every name points at one folder. isRead=false -> UNREAD, importance=high ->
IMPORTANT, categories -> `Cat:<name>`, Focused Inbox -> FOCUSED.

Changes (write_* functions): read state, importance, moving a message to a folder (never to Deleted
Items or Junk Email), creating and renaming folders, creating inbox rules (and deleting one this server
created, to undo it). Folders and messages are never deleted.

Sync: one delta query per folder. The first pass of a folder lists everything (resumable page by page);
later runs follow the stored deltaLink. A move shows up as "removed" in the old folder and "added" in
the new one, in any order, so a removal never deletes on its own: it makes the message a candidate,
and candidates are checked with Graph at the end of the run. A row leaves the index only when Graph
says the message is gone (404) or no longer in any tracked folder.
"""

import fcntl
import os
import time
from datetime import datetime
from urllib.parse import urlsplit

from . import config, graph, headers, store
from .errors import SyncBusy
from .sanitize import clean

ACCOUNT = "outlook"

# Well-known folder name -> the label its messages carry. Archive and the other ones are "not in INBOX".
WELL_KNOWN = {
    "inbox": "INBOX", "sentitems": "SENT", "drafts": "DRAFT", "junkemail": "SPAM", "deleteditems": "TRASH",
    "archive": "ARCHIVE", "outbox": "OUTBOX", "conversationhistory": "CONVERSATIONHISTORY",
    "scheduled": "SCHEDULED", "clutter": "CLUTTER",
}
# Never synced: Search Folders hold virtual copies of messages that live elsewhere; Recoverable Items
# is where mail emptied from Deleted Items waits before it is purged (a message there is gone).
SKIPPED_WELL_KNOWN = ("searchfolders", "recoverableitemsdeletions")
# Labels that are not folders.
FLAG_LABELS = ("UNREAD", "IMPORTANT", "FOCUSED")
FOLDER_PREFIX = "Folder:"
INBOX_PREFIX = "Inbox/"
CATEGORY_PREFIX = "Cat:"

FOLDER_FIELDS = ["id", "displayName", "parentFolderId", "childFolderCount", "totalItemCount", "isHidden"]
# Metadata only. Headers come in the delta query itself (M1 check: present in delta, ~60 per message).
MESSAGE_FIELDS = [
    "id", "conversationId", "parentFolderId", "receivedDateTime", "sentDateTime", "isRead", "importance",
    "categories", "inferenceClassification", "isDraft", "from", "replyTo", "toRecipients", "ccRecipients",
    "subject", "webLink", "internetMessageHeaders",
]
# Headers make pages heavy: a moderate page size.
PAGE_PREFER = ("odata.maxpagesize=50",)
LINK_HOSTS = {"outlook.live.com", "outlook.office.com", "outlook.office365.com"}
RESYNC_CODES = {"syncstatenotfound", "resyncrequired", "syncstateinvalid"}

DEFAULTS = dict(thread_id=None, date=0, from_name="", from_addr="", from_domain="", reply_to="", to_addrs="",
                subject="", labels=",", size=0, list_unsubscribe=0, list_id="", bulk=0, spf="", dkim="", dmarc="",
                web_link=None, folder_id=None)


# ---------------------------------------------------------------- folders

def list_folders(c: graph.GraphClient) -> tuple[dict[str, dict], set[str]]:
    """Every synced mail folder: id -> {name (path), wk, parent, total, labels}, and the ids of the
    folders that exist but are not synced (hidden folders, Search Folders, Recoverable Items)."""
    wk_ids: dict[str, str] = {}
    names = [*WELL_KNOWN, *SKIPPED_WELL_KNOWN]
    got = c.batch([{"id": wk, "url": f"me/mailFolders/{wk}", "select": ["id"]} for wk in names])
    for wk, r in got.items():
        if r["status"] == 200 and r["body"].get("id"):
            wk_ids[r["body"]["id"]] = wk

    folders: dict[str, dict] = {}
    skipped: set[str] = {fid for fid, wk in wk_ids.items() if wk in SKIPPED_WELL_KNOWN}

    inbox_tree: set[str] = set()

    def walk(path: str, parent_name: str | None, inherited: frozenset[str], in_inbox: bool = False):
        # parent_name None: inside a folder that is not synced, so only the ids are collected.
        for page in c.pages(path, select=FOLDER_FIELDS, params={"includeHiddenFolders": "true", "$top": "100"}):
            for f in page.get("value", []):
                fid = f.get("id")
                wk = wk_ids.get(fid)
                if not fid:
                    continue
                if f.get("isHidden") or wk in SKIPPED_WELL_KNOWN or parent_name is None:
                    skipped.add(fid)
                    if f.get("childFolderCount"):
                        walk(f"me/mailFolders/{fid}/childFolders", None, inherited)
                    continue
                name = clean(f.get("displayName", ""), 100).replace("/", "-") or "?"
                path_name = f"{parent_name}/{name}" if parent_name else name
                below = set(inherited)
                if wk == "junkemail":
                    below.add("SPAM")
                elif wk == "deleteditems":
                    below.add("TRASH")
                own = WELL_KNOWN[wk] if wk else FOLDER_PREFIX + fid
                folders[fid] = {"name": path_name, "wk": wk, "parent": f.get("parentFolderId"),
                                "total": int(f.get("totalItemCount") or 0), "labels": sorted({own} | below)}
                if in_inbox:
                    inbox_tree.add(fid)
                if f.get("childFolderCount"):
                    # Folders inside the Inbox are named from the Inbox down ("Finance", not "Inbox/Finance").
                    walk(f"me/mailFolders/{fid}/childFolders", "" if wk == "inbox" else path_name,
                         frozenset(below), in_inbox or wk == "inbox")

    walk("me/mailFolders", "", frozenset())
    # A top-level folder with the same first name keeps it; the Inbox ones get the "Inbox/" prefix.
    top = {f["name"].split("/")[0].lower() for fid, f in folders.items() if fid not in inbox_tree}
    for fid in inbox_tree:
        if folders[fid]["name"].split("/")[0].lower() in top:
            folders[fid]["name"] = INBOX_PREFIX + folders[fid]["name"]
    return folders, skipped


def _category_id(name: str) -> str:
    return CATEGORY_PREFIX + clean(name, 60).replace(",", " ").strip()


def _sync_labels(c: graph.GraphClient, con, folders: dict[str, dict]) -> None:
    rows = {lbl: (lbl, "system") for lbl in (*WELL_KNOWN.values(), *FLAG_LABELS)}
    for fid, f in folders.items():
        if not f["wk"]:
            rows[FOLDER_PREFIX + fid] = (f["name"], "user")
    try:
        for cat in c.get("me/outlook/masterCategories").get("value", []):
            if cat.get("displayName"):
                cid = _category_id(cat["displayName"])
                rows[cid] = (cid[len(CATEGORY_PREFIX):], "category")
    except graph.GraphError:
        pass  # categories are optional: a folder sync must not fail on them
    # Categories on messages that the master list does not have (still searchable by name).
    for (labels,) in con.execute("SELECT DISTINCT labels FROM messages WHERE account=? AND instr(labels, ',Cat:')>0",
                                 (ACCOUNT,)):
        for x in labels.split(","):
            if x.startswith(CATEGORY_PREFIX) and x not in rows:
                rows[x] = (x[len(CATEGORY_PREFIX):], "category")
    con.execute("DELETE FROM labels WHERE account=?", (ACCOUNT,))
    con.executemany("INSERT INTO labels(account,id,name,type) VALUES(?,?,?,?)",
                    [(ACCOUNT, lid, name, typ) for lid, (name, typ) in rows.items()])
    con.commit()


def _relabel_folder(con, fid: str, old: list[str], new: list[str]) -> None:
    """A folder moved (e.g. a deleted folder now lives under Deleted Items): its messages get the new
    folder labels without being fetched again."""
    for mid, labels in con.execute("SELECT id, labels FROM messages WHERE account=? AND folder_id=?",
                                   (ACCOUNT, fid)).fetchall():
        current = {x for x in labels.split(",") if x}
        store.set_labels(con, ACCOUNT, mid, (current - set(old)) | set(new))


# ---------------------------------------------------------------- parse

def _ts(value: str | None) -> int:
    if not value:
        return 0
    try:
        return int(datetime.fromisoformat(value.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _addr(obj) -> tuple[str, str]:
    ea = (obj or {}).get("emailAddress") or {}
    return clean(ea.get("name", ""), 100), clean(ea.get("address", ""), 200).lower()


def safe_link(link) -> str | None:
    """webLink only if it really points to Outlook on the web."""
    if not isinstance(link, str) or len(link) > 1000:
        return None
    u = urlsplit(link)
    return link if u.scheme == "https" and (u.hostname or "").lower() in LINK_HOSTS else None


def parse_message(item: dict, folders: dict[str, dict], folder_id: str | None = None, old: dict | None = None) -> dict:
    """Graph message -> index row. Fields missing from `item` keep their value in `old` (the stored row),
    so a delta update that carries only some properties never wipes headers or addresses."""
    row = dict(DEFAULTS)
    if old:
        row.update({k: old[k] for k in DEFAULTS if k in old.keys()})
    row.update(account=ACCOUNT, id=item["id"])
    has = item.__contains__
    if has("conversationId"):
        row["thread_id"] = item.get("conversationId")
    if has("receivedDateTime") or has("sentDateTime"):
        row["date"] = _ts(item.get("receivedDateTime") or item.get("sentDateTime"))
    if has("from"):
        name, addr = _addr(item.get("from"))
        row.update(from_name=name, from_addr=addr, from_domain=clean(addr.rsplit("@", 1)[1], 100) if "@" in addr else "")
    if has("replyTo"):
        row["reply_to"] = _addr((item.get("replyTo") or [None])[0])[1]
    if has("toRecipients") or has("ccRecipients"):
        rcpts = [_addr(r)[1] for r in (item.get("toRecipients") or []) + (item.get("ccRecipients") or [])]
        row["to_addrs"] = clean(",".join(a for a in rcpts if a), 1000)
    if has("subject"):
        row["subject"] = clean(item.get("subject") or "", 200)
    if has("internetMessageHeaders"):
        h: dict[str, list[str]] = {}
        for hdr in item.get("internetMessageHeaders") or []:
            h.setdefault(str(hdr.get("name", "")).lower(), []).append(str(hdr.get("value", "")))
        row.update(headers.signals(h))
    if has("webLink"):
        row["web_link"] = safe_link(item.get("webLink"))

    prev = {x for x in (row["labels"] or "").split(",") if x}
    parent = item.get("parentFolderId")
    folder = parent if parent in folders else folder_id if folder_id in folders else row["folder_id"]
    row["folder_id"] = folder
    if folder in folders:
        labels = set(folders[folder]["labels"])
    else:  # unknown folder: keep what the row had
        labels = {x for x in prev if x not in FLAG_LABELS and not x.startswith(CATEGORY_PREFIX)}
    unread = (item.get("isRead") is False) if has("isRead") else "UNREAD" in prev
    important = (str(item.get("importance", "")).lower() == "high") if has("importance") else "IMPORTANT" in prev
    focused = (str(item.get("inferenceClassification", "")).lower() == "focused") if has("inferenceClassification") \
        else "FOCUSED" in prev
    if has("categories"):
        cats = {_category_id(c) for c in item.get("categories") or [] if c and clean(c, 60).strip()}
    else:
        cats = {x for x in prev if x.startswith(CATEGORY_PREFIX)}
    labels |= cats | {lbl for lbl, on in (("UNREAD", unread), ("IMPORTANT", important), ("FOCUSED", focused)) if on}
    row["labels"] = "," + ",".join(sorted(labels)) + ","
    return row


def _store(con, item: dict, folders: dict[str, dict], folder_id: str | None) -> None:
    old = con.execute("SELECT * FROM messages WHERE account=? AND id=?", (ACCOUNT, item["id"])).fetchone()
    store.upsert_message(con, parse_message(item, folders, folder_id, old))


def _row_folder(con, mid: str) -> str | None:
    r = con.execute("SELECT folder_id FROM messages WHERE account=? AND id=?", (ACCOUNT, mid)).fetchone()
    return r[0] if r else None


# ---------------------------------------------------------------- changes

def refresh_labels(c: graph.GraphClient, con) -> dict[str, dict]:
    """Rebuilds the labels table from the live folder tree (after creating or renaming a folder).
    The folder snapshot used by the delta sync is left alone: the next sync compares against it."""
    folders, _ = list_folders(c)
    _sync_labels(c, con, folders)
    return folders


def write_create_folder(c: graph.GraphClient, name: str) -> str:
    """Creates the folder path `name` inside the Inbox ('A/B' = B inside A), reusing the parts that
    exist. Returns the id of the last part."""
    parts = [p.strip() for p in name.split("/")]
    if len(parts) > 1 and parts[0].lower() == "inbox":
        parts = parts[1:]
    parent = "inbox"
    for part in parts:
        found = None
        for page in c.pages(f"me/mailFolders/{parent}/childFolders", select=["id", "displayName"],
                            params={"includeHiddenFolders": "true", "$top": "100"}):
            found = next((f["id"] for f in page.get("value", [])
                          if str(f.get("displayName", "")).strip().lower() == part.lower()), None)
            if found:
                break
        if not found:
            found = c.write("POST", f"me/mailFolders/{parent}/childFolders", {"displayName": part}).get("id")
            if not found:
                raise graph.GraphError(500, "NoId", "Graph did not return the new folder's id.")
        parent = found
    return parent


def write_rename_folder(c: graph.GraphClient, folder_id: str, new_path: str) -> None:
    """Renames a folder in place: only the last part of the path changes (a folder is never moved)."""
    name = new_path.split("/")[-1].strip()
    current = c.get(f"me/mailFolders/{folder_id}", select=["displayName"]).get("displayName", "")
    if current != name:
        c.write("PATCH", f"me/mailFolders/{folder_id}", {"displayName": name})


def write_messages(c: graph.GraphClient, ids: list[str], destination: str | None = None,
                   is_read: bool | None = None, importance: str | None = None) -> dict[str, str]:
    """Sets read state / importance, then moves (each message one request per change, $batch of 20).
    Returns {message id: reason} for the ones that failed; a message that fails its property change
    is not moved."""
    failed: dict[str, str] = {}

    def run(items):
        res = c.write_batch(items)
        for it in items:
            r = res.get(it["id"])
            if r is None:
                failed[it["id"]] = "no answer from Graph"
            elif r["status"] >= 400:
                failed[it["id"]] = r.get("error", f"HTTP {r['status']}")

    props = {k: v for k, v in (("isRead", is_read), ("importance", importance)) if v is not None}
    if props:
        run([{"id": i, "method": "PATCH", "url": f"me/messages/{i}", "body": props} for i in ids])
    if destination:
        run([{"id": i, "method": "POST", "url": f"me/messages/{i}/move", "body": {"destinationId": destination}}
             for i in ids if i not in failed])
    return failed


RULES_PATH = "me/mailFolders/inbox/messageRules"
RULE_FIELDS = ["id", "displayName", "sequence", "isEnabled", "conditions", "exceptions", "actions"]


def list_inbox_rules(c: graph.GraphClient) -> list[dict]:
    out = []
    for page in c.pages(RULES_PATH, select=RULE_FIELDS):
        out += page.get("value", [])
    return out


def create_inbox_rule(c: graph.GraphClient, body: dict) -> str:
    rid = c.write("POST", RULES_PATH, body).get("id")
    if not rid:
        raise graph.GraphError(500, "NoId", "Graph did not return the new rule's id.")
    return rid


def delete_inbox_rule(c: graph.GraphClient, rule_id: str) -> None:
    """Only used to undo a rule this server created (the action records its id)."""
    c.write("DELETE", f"{RULES_PATH}/{rule_id}", None)


def set_folder(con, ids: list[str], folder_id: str) -> None:
    """Records in the index where moved messages are now (the next sync refreshes their web links)."""
    con.executemany("UPDATE messages SET folder_id=? WHERE account=? AND id=?",
                    [(folder_id, ACCOUNT, i) for i in ids])


# ---------------------------------------------------------------- sync

def full_sync_done(con) -> bool:
    return store.get_state(con, "outlook.full_done") == "1"


def sync(client: graph.GraphClient, con, max_fetch: int = 10**9, progress=None) -> dict:
    """One sync at a time (file lock shared by the CLI, the sync loop and the server)."""
    config.ensure_dir()
    fd = os.open(config.CONFIG_DIR / "outlook-sync.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncBusy("An Outlook sync is already running (probably the sync loop or a terminal).")
        return _sync(client, con, max_fetch, progress)
    finally:
        os.close(fd)


class _Run:
    """Counters and pending removals of one sync run."""

    def __init__(self):
        self.upserted = 0
        self.changed_events = 0
        self.removed_events = 0
        self.candidates: dict[str, str] = {}   # message id -> folder it left (to verify at the end)
        self.initial_folders = 0
        self.skipped_folders: set[str] = set()


def _is_resync(e: graph.GraphError) -> bool:
    return e.status == 410 or e.code.lower() in RESYNC_CODES


def _sync(c: graph.GraphClient, con, max_fetch: int, progress) -> dict:
    before = c.requests_made
    was_full = full_sync_done(con)
    folders, skipped = list_folders(c)
    old_folders = store.loads(store.get_state(con, "outlook.folders") or "{}")
    for fid, f in folders.items():
        if fid in old_folders and old_folders[fid]["labels"] != f["labels"]:
            _relabel_folder(con, fid, old_folders[fid]["labels"], f["labels"])
    store.set_state(con, "outlook.folders", store.dumps(folders))
    store.set_state(con, "outlook.mailbox_total", sum(f["total"] for f in folders.values()))
    _sync_labels(c, con, folders)

    run = _Run()
    run.skipped_folders = skipped
    state: dict[str, dict] = store.loads(store.get_state(con, "outlook.delta") or "{}")
    for fid in set(state) - set(folders):
        state.pop(fid)
    # Messages of folders that no longer exist (or are no longer synced): verify before removing.
    for mid, fid in con.execute("SELECT id, folder_id FROM messages WHERE account=?", (ACCOUNT,)).fetchall():
        if fid not in folders:
            run.candidates[mid] = fid
    _save_state(con, state)

    pending_total = sum(f["total"] for fid, f in folders.items() if "delta" not in state.get(fid, {}))
    done = {"n": 0}

    def tick(n):
        done["n"] += n
        if progress and pending_total:
            progress("outlook", min(done["n"], pending_total), pending_total)

    budget = max_fetch
    for fid in folders:
        for attempt in range(2):
            try:
                budget -= _sync_folder(c, con, fid, folders, state, run, budget, tick)
                break
            except graph.GraphError as e:
                if e.status == 404:
                    break   # the folder vanished after it was listed; the next run sees it gone
                if not _is_resync(e) or attempt:
                    raise
                state.pop(fid, None)   # the delta state expired: list the folder again
                _save_state(con, state)

    moved, removed, unverified = _verify(c, con, run, folders)
    remaining = [fid for fid in folders if "delta" not in state.get(fid, {})]
    if not remaining:
        store.set_state(con, "outlook.full_done", "1")
    store.set_state(con, "outlook.last_sync", int(time.time()))
    return {
        "mode": "incremental" if was_full else "full",
        "total_in_mailbox": sum(f["total"] for f in folders.values()),
        "folders": len(folders),
        "folders_initial_pass": run.initial_folders,
        "upserted": run.upserted,
        "delta_events": {"added_or_changed": run.changed_events, "removed": run.removed_events},
        "moved": moved,
        "removed_from_index": removed,
        "unverified": unverified,
        "remaining_folders": len(remaining),
        "graph_requests": c.requests_made - before,
    }


def _save_state(con, state: dict) -> None:
    store.set_state(con, "outlook.delta", store.dumps(state))


def _sync_folder(c, con, fid: str, folders, state: dict, run: _Run, budget: int, tick) -> int:
    """Runs one folder's delta. Returns how many messages were stored (counts against max_fetch on a
    first pass, which stops at a page boundary and resumes from its saved nextLink)."""
    st = state.get(fid, {})
    initial = "delta" not in st
    if initial and budget <= 0:
        return 0
    fresh = initial and "next" not in st   # a complete first pass in this run can reconcile the folder
    if initial:
        run.initial_folders += 1
    link = st.get("delta") or st.get("next")
    if link:
        page = c.get(link, prefer=PAGE_PREFER)
    else:
        page = c.get(f"me/mailFolders/{fid}/messages/delta", select=MESSAGE_FIELDS, prefer=PAGE_PREFER)
    seen: set[str] = set()
    stored = 0
    while True:
        n = 0
        for item in page.get("value", []):
            mid = item.get("id")
            if not mid:
                continue
            if "@removed" in item:
                run.removed_events += 1
                if _row_folder(con, mid) == fid:
                    run.candidates[mid] = fid
                continue
            run.changed_events += 1
            _store(con, item, folders, fid)
            run.candidates.pop(mid, None)
            seen.add(mid)
            n += 1
        con.commit()
        stored += n
        run.upserted += n
        if initial:
            tick(n)
        nxt, delta = page.get("@odata.nextLink"), page.get("@odata.deltaLink")
        if initial and nxt:
            state[fid] = {"next": nxt}
            _save_state(con, state)
        if not nxt:
            if delta:
                state[fid] = {"delta": delta}
                _save_state(con, state)
            break
        if initial and stored >= budget:
            return stored   # resumes from the saved nextLink next time
        page = c.get(nxt, prefer=PAGE_PREFER)

    if fresh and "delta" in state.get(fid, {}):
        # Listed the whole folder: rows still filed here that were not listed have left it.
        for (mid,) in con.execute("SELECT id FROM messages WHERE account=? AND folder_id=?", (ACCOUNT, fid)).fetchall():
            if mid not in seen:
                run.candidates[mid] = fid
    return stored


def _verify(c, con, run: _Run, folders) -> tuple[int, int, int]:
    """Asks Graph about every candidate: still in a synced folder -> stored again (a move);
    404, or in a folder that exists but is not synced (Recoverable Items, hidden, Search Folders) ->
    removed. Any other answer (an unknown folder id, an error) keeps the row: it is counted as
    unverified, never deleted on a guess. Returns (moved, removed, unverified)."""
    ids = sorted(m for m, f in run.candidates.items() if _row_folder(con, m) == f)
    if not ids:
        return 0, 0, 0
    got = c.batch([{"id": str(i), "url": f"me/messages/{mid}", "select": MESSAGE_FIELDS} for i, mid in enumerate(ids)])
    moved, unverified, gone = 0, 0, []
    for i, mid in enumerate(ids):
        r = got.get(str(i), {})
        status, body = r.get("status"), r.get("body") or {}
        parent = body.get("parentFolderId")
        if status == 404 or (status == 200 and parent in run.skipped_folders):
            gone.append(mid)
        elif status == 200 and parent in folders:
            _store(con, body, folders, None)
            moved += 1
        else:
            unverified += 1
    removed = store.delete_messages(con, ACCOUNT, gone)
    con.commit()
    return moved, removed, unverified
