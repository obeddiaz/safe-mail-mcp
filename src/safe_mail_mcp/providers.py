"""Mail providers behind one interface, so the index, plans, undo, rules and digest are shared.

Every provider writes the same canonical system label ids into `messages.labels` (INBOX, UNREAD,
SENT, DRAFT, SPAM, TRASH, IMPORTANT), so queries, folder counts, rules and the digest work the same
for every account. What differs (sign-in, sync, how a change reaches the mailbox, user label ids,
web links, server-side filters) lives in the provider.

Providers call their API module's functions at call time (`gmail.sync(...)`, not a stored
reference), so tests can replace them with monkeypatch.
"""

import os
import sys
from datetime import datetime
from typing import Literal
from urllib.parse import quote

from . import gmail, outlook, store

# Accounts a tool can be asked about.
Account = Literal["gmail", "outlook"]

# Where each indexed message counts in index_status: first matching folder wins, so the parts add up.
FOLDER_SQL = """CASE
    WHEN instr(labels, ',SPAM,')>0 THEN 'spam'
    WHEN instr(labels, ',TRASH,')>0 THEN 'trash'
    WHEN instr(labels, ',DRAFT,')>0 THEN 'drafts'
    WHEN instr(labels, ',SENT,')>0 THEN 'sent'
    WHEN instr(labels, ',INBOX,')>0 THEN 'inbox'
    ELSE 'archived' END"""

# Outlook splits "archived" into the Archive folder, custom folders and the other well-known folders.
OUTLOOK_FOLDER_SQL = """CASE
    WHEN instr(labels, ',SPAM,')>0 THEN 'spam'
    WHEN instr(labels, ',TRASH,')>0 THEN 'trash'
    WHEN instr(labels, ',DRAFT,')>0 THEN 'drafts'
    WHEN instr(labels, ',SENT,')>0 THEN 'sent'
    WHEN instr(labels, ',INBOX,')>0 THEN 'inbox'
    WHEN instr(labels, ',ARCHIVE,')>0 THEN 'archive'
    WHEN instr(labels, ',Folder:')>0 THEN 'custom_folders'
    ELSE 'other' END"""


def _common_status(con, account: str, folder_sql: str, folder_keys: tuple[str, ...]) -> dict:
    one = lambda q: con.execute(q, (account,)).fetchone()[0]
    folders = {k: 0 for k in folder_keys}
    for folder, n in con.execute(f"SELECT {folder_sql} f, COUNT(*) FROM messages WHERE account=? GROUP BY f", (account,)):
        folders[folder] = n
    return {
        "indexed": sum(folders.values()),
        "by_folder": folders,
        "in_inbox": one("SELECT COUNT(*) FROM messages WHERE account=? AND instr(labels, ',INBOX,')>0"),
        "unread": one("SELECT COUNT(*) FROM messages WHERE account=? AND instr(labels, ',UNREAD,')>0 "
                      "AND instr(labels, ',SPAM,')=0 AND instr(labels, ',TRASH,')=0"),
        "distinct_domains": one("SELECT COUNT(DISTINCT from_domain) FROM messages WHERE account=?"),
    }


def _when(ts) -> str | None:
    return datetime.fromtimestamp(int(ts)).isoformat() if ts else None


class Provider:
    """What the shared code needs from a mailbox. Subclasses implement the parts they support."""

    account: str = ""
    display: str = ""
    # Index ids of user labels start with this (Gmail 'Label_'); used by no_user_labels.
    user_label_prefix: str = ""
    # Inbox categories a filter may name -> label id. Empty if the provider has none.
    categories: dict[str, str] = {}
    # System labels a plan may add or remove; anything else upper-case is refused.
    allowed_system_labels: frozenset[str] = frozenset()
    # True when a message lives in exactly one folder and user labels are folders (Outlook): adding a
    # label moves the message, so a change may name at most one folder.
    one_folder: bool = False

    # ---- sign-in and sync
    def client(self):
        raise NotImplementedError

    def sync(self, client, con, max_fetch: int, progress=None) -> dict:
        raise NotImplementedError

    def full_sync_done(self, con) -> bool:
        raise NotImplementedError

    def status(self, con) -> dict:
        raise NotImplementedError

    def remote_search_ids(self, client, con, q: str) -> set[str]:
        raise ValueError(f"{self.display} has no server-side search; use the local filters.")

    # ---- labels and changes
    def is_user_label(self, label_id: str) -> bool:
        return bool(self.user_label_prefix) and label_id.startswith(self.user_label_prefix)

    def _unsupported(self, what: str):
        raise ValueError(f"{self.display} cannot {what} yet.")

    def folders_in(self, labels) -> list[str]:
        """The labels that are folders a message can be moved to (none unless one_folder)."""
        return []

    def settle(self, current: set[str], add: set[str], rem: set[str]) -> tuple[set[str], set[str]]:
        """The changes that really reach a message with labels `current`, as label adds/removes.
        Labels are independent here; one-folder providers turn them into a move."""
        return set(add), set(rem)

    def modify(self, client, ids: list[str], add: list[str], remove: list[str]) -> dict[str, str] | None:
        """Applies one change to messages. May return {message id: reason} for those that failed
        (the rest changed); None means all changed."""
        self._unsupported("change messages")

    def after_change(self, con, ids: list[str], add, remove) -> None:
        """Index bookkeeping after a change that reached the mailbox (besides the labels column)."""

    def check_change(self, add, remove) -> None:
        """Raises ValueError if this change can never be made; called for every group of a plan before
        anything is written, so a plan is not left half applied by a change it could not make anyway."""

    def sync_labels(self, client, con) -> None:
        self._unsupported("refresh its labels")

    def create_label(self, client, name: str) -> None:
        self._unsupported("create labels")

    def rename_label(self, client, label_id: str, name: str) -> None:
        self._unsupported("rename labels")

    # ---- links
    def link(self, con, thread_id: str, labels) -> str:
        raise NotImplementedError

    def linker(self, con):
        """A link(thread_id, labels, row=None) function that reads per-account settings once.
        `row` is the index row, for providers that store a link per message."""
        return lambda thread_id, labels, row=None: self.link(con, thread_id, labels)


# ---------------------------------------------------------------- Gmail

def gmail_account(con) -> str:
    """Which signed-in Gmail account a link opens: EMAIL_MCP_GMAIL_ACCOUNT (an address or an index
    like 0), else the mailbox address learnt at sync time, else the first account (0). An address is
    safer than an index: with several accounts signed in, /u/0 may be a different one."""
    return os.environ.get("EMAIL_MCP_GMAIL_ACCOUNT", "").strip() or store.get_state(con, "gmail.address") or "0"


def gmail_link(account: str, thread_id: str, labels) -> str:
    folder = "spam" if "SPAM" in labels else "trash" if "TRASH" in labels else "all"
    return f"https://mail.google.com/mail/u/{quote(account, safe='@.')}/#{folder}/{quote(thread_id, safe='')}"


class GmailProvider(Provider):
    account = gmail.ACCOUNT
    display = "Gmail"
    user_label_prefix = "Label_"
    categories = {"primary": "CATEGORY_PERSONAL", "personal": "CATEGORY_PERSONAL", "social": "CATEGORY_SOCIAL",
                  "promotions": "CATEGORY_PROMOTIONS", "updates": "CATEGORY_UPDATES", "forums": "CATEGORY_FORUMS"}
    allowed_system_labels = frozenset(gmail.ALLOWED_SYSTEM_LABELS)

    def client(self):
        return gmail.service(interactive=False)

    def sync(self, client, con, max_fetch: int, progress=None) -> dict:
        kw = {"max_fetch": max_fetch}
        if progress is not None:
            kw["progress"] = progress
        return gmail.sync(client, con, **kw)

    def full_sync_done(self, con) -> bool:
        return store.get_state(con, "gmail.full_done") == "1"

    def status(self, con) -> dict:
        out = _common_status(con, self.account, FOLDER_SQL, ("inbox", "archived", "sent", "drafts", "trash", "spam"))
        out.update(
            full_sync_done=self.full_sync_done(con),
            spam_and_trash_indexed=store.get_state(con, "gmail.spam_trash_indexed") == "1",
            last_sync=_when(store.get_state(con, "gmail.last_sync")),
        )
        return out

    def remote_search_ids(self, client, con, q: str) -> set[str]:
        """Gmail search (it also looks in bodies, but returns ids only); fetches metadata of unknown ones."""
        found = set(gmail.list_ids(client, q=q, limit=10000))
        known = set(store.get_labels_of(con, self.account, found))
        missing = sorted(found - known)
        if missing:
            gmail.fetch_metadata(client, con, missing)
        return found

    def modify(self, client, ids, add, remove) -> None:
        gmail.batch_modify(client, ids, add, remove)

    def sync_labels(self, client, con) -> None:
        gmail.sync_labels(client, con)

    def create_label(self, client, name: str) -> None:
        gmail.create_label(client, name)

    def rename_label(self, client, label_id: str, name: str) -> None:
        gmail.rename_label(client, label_id, name)

    def link(self, con, thread_id: str, labels) -> str:
        return gmail_link(gmail_account(con), thread_id, labels)

    def linker(self, con):
        acct = gmail_account(con)
        return lambda thread_id, labels, row=None: gmail_link(acct, thread_id, labels)

    # ---- Gmail filters (the provider's server-side rules)
    def has_filter_scope(self) -> bool:
        return gmail.has_settings_scope()

    def list_filters(self, client) -> list[dict]:
        return gmail.list_filters(client)

    def create_filter(self, client, criteria: dict, action: dict) -> dict:
        return gmail.create_filter(client, criteria, action)

    def delete_filter(self, client, filter_id: str) -> None:
        gmail.delete_filter(client, filter_id)


# ---------------------------------------------------------------- Outlook

def _row_link(row) -> str:
    try:
        return (row["web_link"] if row is not None else None) or ""
    except (IndexError, KeyError):
        return ""


class OutlookProvider(Provider):
    """Outlook.com through Microsoft Graph. Labels are folders (`Folder:<id>`); see outlook.py.
    Changes: a move to one folder (Inbox, Archive or a custom folder), read state and importance."""

    account = outlook.ACCOUNT
    display = "Outlook"
    user_label_prefix = outlook.FOLDER_PREFIX
    categories: dict[str, str] = {}
    allowed_system_labels = frozenset({"INBOX", "ARCHIVE", "UNREAD", "IMPORTANT"})
    one_folder = True
    # Folders a plan may move a message out of or into. Sent, Drafts, Junk, Deleted Items and the other
    # well-known folders are never a source or a target.
    MOVABLE = ("INBOX", "ARCHIVE")

    def folders_in(self, labels) -> list[str]:
        return sorted(x for x in labels if x in self.MOVABLE or self.is_user_label(x))

    def settle(self, current, add, rem):
        """A message is in one folder: adding a folder moves it there (out of the Inbox, or out of the
        folder it was in); removing INBOX (archive) moves it to Archive; removing the folder it is in
        moves it back to the Inbox. Mail outside the Inbox, Archive and custom folders is never moved
        (only read state and importance change). `add` holds at most one folder (callers check)."""
        add, rem = set(add), set(rem)
        targets = self.folders_in(add)
        flags_add, flags_rem = add - set(targets), rem - set(self.folders_in(rem))
        here = self.folders_in(current)
        if len(here) != 1:   # sent, drafts, spam, other well-known folders: no moves
            return flags_add, flags_rem
        here = here[0]
        target = targets[0] if targets else None
        if target is None and here in rem:
            target = "ARCHIVE" if here == "INBOX" else "INBOX"
        if target and target != here:
            return flags_add | {target}, flags_rem | {here}
        return flags_add, flags_rem

    def client(self):
        from . import graph, outlook_auth
        outlook_auth.access_token()   # fail early with the sign-in hint
        return graph.GraphClient(outlook_auth.access_token, log=lambda m: print(m, file=sys.stderr, flush=True))

    def sync(self, client, con, max_fetch: int, progress=None) -> dict:
        return outlook.sync(client, con, max_fetch=max_fetch, progress=progress)

    def full_sync_done(self, con) -> bool:
        return outlook.full_sync_done(con)

    def status(self, con) -> dict:
        out = _common_status(con, self.account, OUTLOOK_FOLDER_SQL,
                             ("inbox", "archive", "custom_folders", "sent", "drafts", "trash", "spam", "other"))
        folders = store.loads(store.get_state(con, "outlook.folders") or "{}")
        delta = store.loads(store.get_state(con, "outlook.delta") or "{}")
        total = store.get_state(con, "outlook.mailbox_total")
        out.update(
            mailbox_total=int(total) if total else None,
            folders_tracked=len(folders),
            folders_pending_initial_pass=sum(1 for f in folders if "delta" not in delta.get(f, {})),
            full_sync_done=self.full_sync_done(con),
            last_sync=_when(store.get_state(con, "outlook.last_sync")),
        )
        return out

    def link(self, con, thread_id: str, labels) -> str:
        return ""

    def linker(self, con):
        return lambda thread_id, labels, row=None: _row_link(row)

    # ---- changes
    def _destination(self, label: str) -> str:
        """Graph folder id (or well-known name) for a folder label; refuses anything but the Inbox,
        Archive and synced custom folders outside Junk Email / Deleted Items."""
        if label == "INBOX":
            return "inbox"
        if label == "ARCHIVE":
            return "archive"
        fid = label[len(self.user_label_prefix):]
        con = store.connect()
        try:
            folders = store.loads(store.get_state(con, "outlook.folders") or "{}")
        finally:
            con.close()
        f = folders.get(fid)
        if not f or f.get("wk") or {"SPAM", "TRASH"} & set(f.get("labels", [])):
            raise ValueError(f"Folder '{label}' is not a folder this server moves mail to "
                             "(unknown, or inside Junk Email / Deleted Items); sync and preview again.")
        return fid

    def check_change(self, add, remove) -> str | None:
        """Validates a change and returns the Graph destination of its move (None if it does not move)."""
        add, remove = set(add), set(remove)
        targets = self.folders_in(add)
        if len(targets) > 1:
            raise ValueError("A message is in one folder: a change can move it to one folder only.")
        if self.folders_in(remove) and not targets:
            raise ValueError("Removing a folder label needs the folder the message goes to; preview again.")
        flags = (add | remove) - set(targets) - set(self.folders_in(remove))
        unknown = flags - {"UNREAD", "IMPORTANT"}
        if unknown:
            raise ValueError(f"Outlook cannot change {sorted(unknown)}: only folders, read state and importance.")
        return self._destination(targets[0]) if targets else None

    def modify(self, client, ids, add, remove):
        dest = self.check_change(add, remove)
        add, remove = set(add), set(remove)
        is_read = False if "UNREAD" in add else True if "UNREAD" in remove else None
        importance = "high" if "IMPORTANT" in add else "normal" if "IMPORTANT" in remove else None
        return outlook.write_messages(client, list(ids), destination=dest, is_read=is_read, importance=importance)

    def after_change(self, con, ids, add, remove) -> None:
        targets = self.folders_in(add)
        if targets:
            fid = targets[0]
            if fid in ("INBOX", "ARCHIVE"):
                folders = store.loads(store.get_state(con, "outlook.folders") or "{}")
                wk = "inbox" if fid == "INBOX" else "archive"
                fid = next((k for k, f in folders.items() if f.get("wk") == wk), None)
            else:
                fid = fid[len(self.user_label_prefix):]
            if fid:
                outlook.set_folder(con, list(ids), fid)

    def sync_labels(self, client, con) -> None:
        outlook.refresh_labels(client, con)

    def create_label(self, client, name: str) -> None:
        outlook.write_create_folder(client, name)

    def rename_label(self, client, label_id: str, name: str) -> None:
        outlook.write_rename_folder(client, label_id[len(self.user_label_prefix):], name)


# ---------------------------------------------------------------- registry

PROVIDERS: dict[str, Provider] = {"gmail": GmailProvider(), "outlook": OutlookProvider()}


def get(account: str | None) -> Provider:
    p = PROVIDERS.get((account or "gmail").strip().lower())
    if not p:
        raise ValueError(f"Unknown account '{str(account)[:40]}'; use one of: {', '.join(PROVIDERS)}.")
    return p


def account_key(account: str, key: str) -> str:
    """State key for a shared setting (rules.cursor, rules.auto_preview, digest.*) of one account.

    Gmail keeps the keys it always had, so nothing has to be migrated; other accounts get a prefix."""
    return key if account == gmail.ACCOUNT else f"{account}.{key}"
