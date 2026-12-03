"""Mail providers behind one interface, so the index, plans, undo, rules and digest are shared.

Every provider writes the same canonical system label ids into `messages.labels` (INBOX, UNREAD,
SENT, DRAFT, SPAM, TRASH, IMPORTANT), so queries, folder counts, rules and the digest work the same
for every account. What differs (sign-in, sync, how a change reaches the mailbox, user label ids,
web links, server-side filters) lives in the provider.

Providers call their API module's functions at call time (`gmail.sync(...)`, not a stored
reference), so tests can replace them with monkeypatch.
"""

import os
from datetime import datetime
from typing import Literal
from urllib.parse import quote

from . import gmail, store

# Accounts a tool can be asked about. Outlook is added here when its sync exists (M2).
Account = Literal["gmail"]

# Where each indexed message counts in index_status: first matching folder wins, so the parts add up.
FOLDER_SQL = """CASE
    WHEN instr(labels, ',SPAM,')>0 THEN 'spam'
    WHEN instr(labels, ',TRASH,')>0 THEN 'trash'
    WHEN instr(labels, ',DRAFT,')>0 THEN 'drafts'
    WHEN instr(labels, ',SENT,')>0 THEN 'sent'
    WHEN instr(labels, ',INBOX,')>0 THEN 'inbox'
    ELSE 'archived' END"""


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

    def modify(self, client, ids: list[str], add: list[str], remove: list[str]) -> None:
        raise NotImplementedError

    def sync_labels(self, client, con) -> None:
        raise NotImplementedError

    def create_label(self, client, name: str) -> None:
        raise NotImplementedError

    def rename_label(self, client, label_id: str, name: str) -> None:
        raise NotImplementedError

    # ---- links
    def link(self, con, thread_id: str, labels) -> str:
        raise NotImplementedError

    def linker(self, con):
        """A link(thread_id, labels) function that reads per-account settings once."""
        return lambda thread_id, labels: self.link(con, thread_id, labels)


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
        a = self.account
        one = lambda q: con.execute(q, (a,)).fetchone()[0]
        last = store.get_state(con, "gmail.last_sync")
        folders = {k: 0 for k in ("inbox", "archived", "sent", "drafts", "trash", "spam")}
        for folder, n in con.execute(f"SELECT {FOLDER_SQL} f, COUNT(*) FROM messages WHERE account=? GROUP BY f", (a,)):
            folders[folder] = n
        return {
            "indexed": sum(folders.values()),
            "by_folder": folders,
            "in_inbox": one("SELECT COUNT(*) FROM messages WHERE account=? AND instr(labels, ',INBOX,')>0"),
            "unread": one("SELECT COUNT(*) FROM messages WHERE account=? AND instr(labels, ',UNREAD,')>0 "
                          "AND instr(labels, ',SPAM,')=0 AND instr(labels, ',TRASH,')=0"),
            "distinct_domains": one("SELECT COUNT(DISTINCT from_domain) FROM messages WHERE account=?"),
            "full_sync_done": self.full_sync_done(con),
            "spam_and_trash_indexed": store.get_state(con, "gmail.spam_trash_indexed") == "1",
            "last_sync": datetime.fromtimestamp(int(last)).isoformat() if last else None,
        }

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
        return lambda thread_id, labels: gmail_link(acct, thread_id, labels)

    # ---- Gmail filters (the provider's server-side rules)
    def has_filter_scope(self) -> bool:
        return gmail.has_settings_scope()

    def list_filters(self, client) -> list[dict]:
        return gmail.list_filters(client)

    def create_filter(self, client, criteria: dict, action: dict) -> dict:
        return gmail.create_filter(client, criteria, action)

    def delete_filter(self, client, filter_id: str) -> None:
        gmail.delete_filter(client, filter_id)


# ---------------------------------------------------------------- registry

PROVIDERS: dict[str, Provider] = {"gmail": GmailProvider()}


def get(account: str | None) -> Provider:
    p = PROVIDERS.get((account or "gmail").strip().lower())
    if not p:
        raise ValueError(f"Unknown account '{str(account)[:40]}'; use one of: {', '.join(PROVIDERS)}.")
    return p


def account_key(account: str, key: str) -> str:
    """State key for a shared setting (rules.cursor, rules.auto_preview, digest.*) of one account.

    Gmail keeps the keys it always had, so nothing has to be migrated; other accounts get a prefix."""
    return key if account == gmail.ACCOUNT else f"{account}.{key}"
