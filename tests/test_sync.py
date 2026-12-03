import pytest

from safe_mail_mcp import gmail, rules, server, store
from safe_mail_mcp.query import Filters


@pytest.fixture(autouse=True)
def no_sleep(monkeypatch):
    monkeypatch.setattr(gmail.time, "sleep", lambda s: None)


def ids_in_index(con):
    return {r[0] for r in con.execute("SELECT id FROM messages")}


def incremental_ready(con):
    store.set_state(con, "gmail.full_done", "1")
    store.set_state(con, "gmail.spam_trash_indexed", "1")
    store.set_state(con, "gmail.history_id", "100")


# ---------------------------------------------------------------- removed_from_index

def test_removed_counts_rows_really_deleted_not_history_events(con, fake, add_msg):
    incremental_ready(con)
    add_msg("kept")
    add_msg("gone")
    del fake.msgs["gone"]
    # 3,925-style case: most deleted ids were never in the index (spam that arrived and was purged).
    fake.history_pages = [{"history": [
        {"messagesDeleted": [{"message": {"id": i}} for i in ["gone", "never1", "never2", "never3"]]},
    ]}]
    res = gmail.sync(fake, con)
    assert res["removed_from_index"] == 1
    assert res["deleted_events"] == 4
    assert ids_in_index(con) == {"kept"}


def test_full_sync_counts_rows_really_deleted(con, fake, add_msg):
    add_msg("a")
    add_msg("old")
    del fake.msgs["old"]
    res = gmail.sync(fake, con)
    assert res["mode"] == "full" and res["removed_from_index"] == 1


# ---------------------------------------------------------------- Spam and Trash are indexed

def test_full_sync_indexes_spam_and_trash(con, fake):
    fake.msgs.update({"i": {"INBOX"}, "s": {"SPAM"}, "t": {"TRASH"}})
    gmail.sync(fake, con)
    assert ids_in_index(con) == {"i", "s", "t"}
    assert fake.list_calls[0]["includeSpamTrash"] is True
    assert store.get_state(con, "gmail.spam_trash_indexed") == "1"


def test_moving_to_trash_keeps_the_message_indexed_and_labelled(con, fake, add_msg):
    incremental_ready(con)
    add_msg("m")
    fake.history_pages = [{"history": [
        {"labelsAdded": [{"message": {"id": "m"}, "labelIds": ["TRASH"]}]},
        {"labelsRemoved": [{"message": {"id": "m"}, "labelIds": ["INBOX"]}]},
    ]}]
    res = gmail.sync(fake, con)
    assert res["removed_from_index"] == 0
    assert store.get_labels_of(con, gmail.ACCOUNT, ["m"])["m"] == {"UNREAD", "TRASH"}


def test_new_spam_is_fetched_and_kept(con, fake):
    incremental_ready(con)
    fake.msgs["s"] = {"SPAM", "UNREAD"}
    fake.history_pages = [{"history": [{"messagesAdded": [{"message": {"id": "s"}}]}]}]
    gmail.sync(fake, con)
    assert "s" in ids_in_index(con)


def test_one_time_backfill_for_older_indexes(con, fake, add_msg):
    store.set_state(con, "gmail.full_done", "1")
    store.set_state(con, "gmail.history_id", "100")
    add_msg("i")                                  # already indexed, normal mail
    fake.msgs.update({"s": {"SPAM"}, "t": {"TRASH"}})
    res = gmail.sync(fake, con, max_fetch=1)
    assert res["spam_trash_backfill"] == {"fetched": 1, "remaining": 1}
    assert store.get_state(con, "gmail.spam_trash_indexed") is None
    res = gmail.sync(fake, con, max_fetch=1)
    assert res["spam_trash_backfill"] == {"fetched": 1, "remaining": 0}
    assert store.get_state(con, "gmail.spam_trash_indexed") == "1"
    assert "spam_trash_backfill" not in gmail.sync(fake, con)  # done for good
    assert ids_in_index(con) == {"i", "s", "t"}


# ---------------------------------------------------------------- left out unless asked for

@pytest.fixture
def three(add_msg):
    add_msg("i", labels=("INBOX", "UNREAD"))
    add_msg("s", labels=("SPAM", "UNREAD"))
    add_msg("t", labels=("TRASH",))


def found(con, f=None):
    w, p = server._where(con, f)
    return {r[0] for r in con.execute(f"SELECT m.id FROM messages m WHERE {w}", p)}


def test_search_leaves_out_spam_and_trash_by_default(con, three):
    assert found(con) == {"i"}
    assert found(con, Filters(from_domain=["shop.example"])) == {"i"}
    assert server.search()["total"] == 1


def test_search_can_ask_for_spam_or_trash(con, three):
    assert found(con, Filters(in_spam=True)) == {"s"}
    assert found(con, Filters(in_trash=True)) == {"t"}
    assert found(con, Filters(in_trash=False)) == {"i"}          # spam still left out
    assert found(con, Filters(any_of=[Filters(in_trash=True), Filters(in_inbox=True)])) == {"i", "t"}


def test_rules_and_previews_never_touch_spam_or_trash(con, fake, three):
    server.save_rule(rules.Rule(name="all", filters=Filters(from_domain=["shop.example"]),
                                add_labels=["Promos"], archive=True))
    assert server.run_rules(since="all")["messages_to_change"] == 1
    assert server.preview_action(Filters(from_domain=["shop.example"]), add_labels=["Promos"])["count"] == 1


def test_sender_stats_leave_out_spam_and_trash(con, three):
    (g,) = server.sender_stats()["groups"]
    assert g["count"] == 1


# ---------------------------------------------------------------- index_status

def test_index_status_breaks_totals_down(con, add_msg):
    add_msg("in", labels=("INBOX", "UNREAD"))
    add_msg("ar", labels=("UNREAD",))
    add_msg("se", labels=("SENT",))
    add_msg("dr", labels=("DRAFT",))
    add_msg("tr", labels=("TRASH", "UNREAD"))
    add_msg("sp", labels=("SPAM", "UNREAD"))
    st = server.index_status()["gmail"]
    assert st["by_folder"] == {"inbox": 1, "archived": 1, "sent": 1, "drafts": 1, "trash": 1, "spam": 1}
    assert st["indexed"] == 6
    assert st["unread"] == 2  # spam and trash do not count as unread mail to deal with
