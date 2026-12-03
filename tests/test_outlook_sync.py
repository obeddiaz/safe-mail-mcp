"""Outlook sync into the index, against an in-memory Graph mailbox (tests/fake_graph.py).

Nothing here reaches Microsoft."""

import pytest

from safe_mail_mcp import cli, gmail, graph, outlook, providers, server, store
from safe_mail_mcp.errors import AuthRequired, SyncBusy
from safe_mail_mcp.query import Filters
from tests.fake_graph import FakeOutlook, headers_for

A = "outlook"


@pytest.fixture
def box(con, monkeypatch):
    monkeypatch.setattr(graph.time, "sleep", lambda s: None)
    fake = FakeOutlook()
    fake.add_folder("F-news", "Newsletters")
    fake.add_folder("F-banks", "Banks", parent="F-news")
    monkeypatch.setattr(providers.OutlookProvider, "client", lambda self: fake.client())
    return fake


def sync(box, con, **kw):
    return outlook.sync(box.client(), con, **kw)


def row(con, mid):
    return con.execute("SELECT * FROM messages WHERE account=? AND id=?", (A, mid)).fetchone()


def labels(con, mid):
    return {x for x in row(con, mid)["labels"].split(",") if x}


def verify_calls(box):
    return [c for c in box.calls if c["url"].endswith("$batch") and "/me/messages/" in str(c["json"])]


def delta_calls(box):
    return [c for c in box.calls if c["url"].split("?")[0].endswith("/messages/delta")]


# ---------------------------------------------------------------- full sync and mapping

def test_full_sync_indexes_every_folder_with_the_mapping(con, box):
    box.categories = ["Bills"]
    box.add("m-inbox", isRead=True, importance="high", categories=["Bills"], inferenceClassification="focused",
            ccRecipients=[{"emailAddress": {"address": "Other@Example.org"}}],
            replyTo=[{"emailAddress": {"address": "Reply@Shop.example"}}])
    box.add("m-news", folder="F-news")
    box.add("m-bank", folder="F-banks")
    box.add("m-junk", folder="F-junkemail")
    box.add("m-trash", folder="F-deleteditems")
    box.add("m-sent", folder="F-sentitems", isRead=True)
    box.add("m-draft", folder="F-drafts", isRead=True, internetMessageHeaders=[])
    box.add("m-arch", folder="F-archive")
    res = sync(box, con)

    assert res["mode"] == "full" and res["upserted"] == 8 and res["removed_from_index"] == 0
    assert res["total_in_mailbox"] == 8 and res["remaining_folders"] == 0
    assert labels(con, "m-inbox") == {"INBOX", "IMPORTANT", "Cat:Bills", "FOCUSED"}
    assert labels(con, "m-news") == {"Folder:F-news", "UNREAD"}
    assert labels(con, "m-bank") == {"Folder:F-banks", "UNREAD"}
    assert labels(con, "m-junk") == {"SPAM", "UNREAD"}
    assert labels(con, "m-trash") == {"TRASH", "UNREAD"}
    assert labels(con, "m-sent") == {"SENT"} and labels(con, "m-draft") == {"DRAFT"}
    assert labels(con, "m-arch") == {"ARCHIVE", "UNREAD"}

    r = row(con, "m-inbox")
    assert r["thread_id"] == "conv-m-inbox" and r["folder_id"] == "F-inbox"
    assert r["date"] == 1796032800   # 2026-11-30T10:00:00Z
    assert (r["from_name"], r["from_addr"], r["from_domain"]) == ("Shop", "news@shop.example", "shop.example")
    assert r["to_addrs"] == "me@outlook.example,other@example.org" and r["reply_to"] == "reply@shop.example"
    assert r["web_link"].startswith("https://outlook.live.com/owa/?ItemID=item-m-inbox")
    assert r["size"] == 0 and r["indexed_at"]
    assert store.get_state(con, "outlook.full_done") == "1"

    names = {lid: (n, t) for lid, n, t in con.execute("SELECT id, name, type FROM labels WHERE account=?", (A,))}
    assert names["Folder:F-news"] == ("Newsletters", "user")
    assert names["Folder:F-banks"] == ("Newsletters/Banks", "user")
    assert names["Cat:Bills"] == ("Bills", "category") and names["INBOX"][1] == "system"
    # Gmail's index is untouched
    assert con.execute("SELECT COUNT(*) FROM messages WHERE account='gmail'").fetchone()[0] == 0


def test_every_message_request_is_metadata_only_with_immutable_ids(con, box):
    box.add("m1")
    sync(box, con)
    box.add("m2")
    sync(box, con)
    first = [c for c in delta_calls(box) if "$select" in c["params"]]
    assert first, "the first delta request carries the $select"
    for c in first:
        sel = {f.lower() for f in c["params"]["$select"].split(",")}
        assert "internetmessageheaders" in sel and not sel & graph.FORBIDDEN_FIELDS
    assert all('IdType="ImmutableId"' in c["prefer"] for c in box.calls)
    assert all("odata.maxpagesize=50" in c["prefer"] for c in delta_calls(box))


def test_hidden_and_search_folders_are_not_synced(con, box):
    box.add_folder("F-hidden", "Hidden", hidden=True)
    box.add_folder("F-sf", "Saved search", parent="F-searchfolders")
    box.add("m-h", folder="F-hidden")
    box.add("m-s", folder="F-sf")
    box.add("m-ok")
    res = sync(box, con)
    assert res["upserted"] == 1 and row(con, "m-h") is None and row(con, "m-s") is None
    assert not [c for c in delta_calls(box) if "F-hidden" in c["url"] or "F-sf" in c["url"]]


# ---------------------------------------------------------------- paging, delta links, resume

def test_pages_are_followed_and_the_delta_link_is_reused(con, box):
    box.page_size = 2
    for i in range(5):
        box.add(f"m{i}")
    sync(box, con)
    inbox_calls = [c for c in delta_calls(box) if "F-inbox" in c["url"]]
    assert len(inbox_calls) == 3                          # 2 + 2 + 1
    assert sum("$skiptoken" in c["url"] for c in inbox_calls) == 2
    assert con.execute("SELECT COUNT(*) FROM messages WHERE account=?", (A,)).fetchone()[0] == 5
    state = store.loads(store.get_state(con, "outlook.delta"))
    assert "$deltatoken" in state["F-inbox"]["delta"]

    box.calls.clear()
    res = sync(box, con)
    assert res["mode"] == "incremental" and res["upserted"] == 0 and res["delta_events"] == {"added_or_changed": 0, "removed": 0}
    assert all("$deltatoken" in c["url"] for c in delta_calls(box))   # no folder listed from scratch again

    box.update("m3", isRead=True)
    res = sync(box, con)
    assert res["upserted"] == 1 and "UNREAD" not in labels(con, "m3")


def test_a_full_sync_stops_at_max_fetch_and_resumes(con, box):
    box.page_size = 2
    for i in range(5):
        box.add(f"m{i}")
    res = sync(box, con, max_fetch=3)
    assert res["upserted"] == 4 and res["remaining_folders"] > 0     # stops at a page boundary
    assert not providers.get(A).full_sync_done(con)
    assert "next" in store.loads(store.get_state(con, "outlook.delta"))["F-inbox"]
    box.calls.clear()
    res = sync(box, con)
    assert res["upserted"] == 1 and res["remaining_folders"] == 0
    assert "$skiptoken" in [c for c in delta_calls(box) if "F-inbox" in c["url"]][0]["url"]   # resumed, not restarted
    assert providers.get(A).full_sync_done(con)
    assert con.execute("SELECT COUNT(*) FROM messages WHERE account=?", (A,)).fetchone()[0] == 5


def test_an_expired_delta_link_lists_the_folder_again_and_reconciles(con, box):
    box.add("keep")
    box.add("lost")
    sync(box, con)
    box.msgs.pop("lost")            # gone without a delta event (state expired)
    box.expired.add("F-inbox")
    res = sync(box, con)
    assert res["folders_initial_pass"] == 1
    assert row(con, "keep") is not None and row(con, "lost") is None
    assert res["removed_from_index"] == 1


# ---------------------------------------------------------------- moves and deletions

def test_a_move_out_of_the_inbox_keeps_the_row(con, box):
    box.add("m1")
    sync(box, con)
    first_indexed = row(con, "m1")["indexed_at"]
    con.execute("UPDATE messages SET indexed_at=1 WHERE id='m1'")
    con.commit()
    box.move("m1", "F-news")        # the Inbox (synced first) reports the removal before the add
    box.calls.clear()
    res = sync(box, con)
    assert labels(con, "m1") == {"Folder:F-news", "UNREAD"} and row(con, "m1")["folder_id"] == "F-news"
    assert row(con, "m1")["indexed_at"] == 1 and first_indexed
    assert res["removed_from_index"] == 0 and res["delta_events"]["removed"] == 1
    assert not verify_calls(box)                       # the add was seen: nothing to ask Graph


def test_a_move_into_the_inbox_keeps_the_row(con, box):
    box.add("m1", folder="F-news")
    sync(box, con)
    box.move("m1", "F-inbox")       # the add (Inbox) comes before the removal (Newsletters)
    res = sync(box, con)
    assert labels(con, "m1") == {"INBOX", "UNREAD"}
    assert res["removed_from_index"] == 0 and res["delta_events"]["removed"] == 1 and res["moved"] == 0
    assert not verify_calls(box)


def test_a_removal_whose_add_is_not_seen_is_checked_with_graph(con, box):
    box.add("m1")
    sync(box, con)
    box.move("m1", "F-news")
    box.log = [e for e in box.log if not (e[1] == "F-news" and e[3] == "m1")]   # the add is missed
    res = sync(box, con)
    assert res["moved"] == 1 and res["removed_from_index"] == 0
    assert labels(con, "m1") == {"Folder:F-news", "UNREAD"}
    assert len(verify_calls(box)) == 1


def test_a_real_deletion_leaves_the_index(con, box):
    box.add("m1", folder="F-deleteditems")
    box.add("m2", folder="F-deleteditems")
    sync(box, con)
    box.delete("m1")
    res = sync(box, con)
    assert row(con, "m1") is None and row(con, "m2") is not None
    assert res["removed_from_index"] == 1 and res["delta_events"]["removed"] == 1


def test_mail_emptied_from_deleted_items_into_recoverable_items_is_removed(con, box):
    box.add("m1", folder="F-deleteditems")
    sync(box, con)
    box.move("m1", "F-recoverable")   # emptied from Deleted Items: still answers 200, in a non-synced folder
    res = sync(box, con)
    assert row(con, "m1") is None and res["removed_from_index"] == 1 and res["unverified"] == 0


def test_an_answer_in_an_unknown_folder_never_deletes(con, box):
    box.add("m1")
    sync(box, con)
    box.msgs["m1"]["parentFolderId"] = "F-unknown-format"   # e.g. an id format the folder list does not use
    box._event("F-inbox", "rm", "m1")
    res = sync(box, con)
    assert row(con, "m1") is not None and res["removed_from_index"] == 0 and res["unverified"] == 1


def test_removed_counts_only_rows_really_deleted(con, box):
    sync(box, con)
    box.add("ghost", folder="F-junkemail")
    box.delete("ghost")             # arrived and was purged between two syncs: never indexed
    res = sync(box, con)
    assert res["delta_events"]["removed"] == 1 and res["removed_from_index"] == 0


def test_a_deleted_folder_moved_under_deleted_items_marks_its_mail_as_trash(con, box):
    box.add("m1", folder="F-news")
    box.add("m2", folder="F-banks")
    sync(box, con)
    box.move_folder("F-news", "F-deleteditems")
    sync(box, con)
    assert labels(con, "m1") == {"Folder:F-news", "TRASH", "UNREAD"}
    assert labels(con, "m2") == {"Folder:F-banks", "TRASH", "UNREAD"}


def test_mail_of_a_vanished_folder_is_removed_after_checking(con, box):
    box.add("m1", folder="F-banks")
    sync(box, con)
    del box.folders["F-banks"]
    box.msgs.pop("m1")
    res = sync(box, con)
    assert row(con, "m1") is None and res["removed_from_index"] == 1


# ---------------------------------------------------------------- parsing

def test_header_signals_are_parsed():
    folders = {"F-inbox": {"labels": ["INBOX"]}}
    item = {"id": "x", "parentFolderId": "F-inbox", "internetMessageHeaders": headers_for(
        auth="spf=pass (sender IP is 192.0.2.1) smtp.mailfrom=shop.example; dkim=pass (signature was verified) "
             "header.d=shop.example;dmarc=bestguesspass action=none header.from=shop.example;compauth=pass reason=109",
        unsubscribe="<mailto:u@shop.example>", list_id="<news.shop.example>", precedence="bulk")}
    r = outlook.parse_message(item, folders)
    assert (r["spf"], r["dkim"], r["dmarc"]) == ("pass", "pass", "bestguesspass")
    assert r["list_unsubscribe"] == 1 and r["list_id"] == "<news.shop.example>" and r["bulk"] == 1
    plain = outlook.parse_message({"id": "y", "parentFolderId": "F-inbox",
                                   "internetMessageHeaders": headers_for(auth="spf=fail; dmarc=fail", unsubscribe="")},
                                  folders)
    assert (plain["spf"], plain["dmarc"], plain["list_unsubscribe"], plain["bulk"]) == ("fail", "fail", 0, 0)


def test_only_outlook_web_links_are_kept():
    assert outlook.safe_link("https://outlook.live.com/owa/?ItemID=a") == "https://outlook.live.com/owa/?ItemID=a"
    assert outlook.safe_link("https://evil.example/owa/?ItemID=a") is None
    assert outlook.safe_link("http://outlook.live.com/owa/") is None
    assert outlook.safe_link(None) is None


def test_a_partial_update_keeps_the_stored_fields(con, box):
    box.add("m1", internetMessageHeaders=headers_for(list_id="<l.shop.example>"))
    sync(box, con)
    box.update("m1", only=["isRead", "parentFolderId"], isRead=True)
    sync(box, con)
    r = row(con, "m1")
    assert "UNREAD" not in labels(con, "m1")
    assert r["list_id"] == "<l.shop.example>" and r["from_addr"] == "news@shop.example" and r["web_link"]


def test_category_names_cannot_break_the_label_list(con, box):
    box.add("m1", categories=["A,B"])
    sync(box, con)
    assert "Cat:A B" in labels(con, "m1")


# ---------------------------------------------------------------- tools

def test_search_leaves_junk_and_deleted_items_out_unless_asked(con, box):
    box.add("in")
    box.add("junk", folder="F-junkemail")
    box.add("bin", folder="F-deleteditems")
    sync(box, con)
    ids = lambda f=None: {r["id"] for r in server.search(f, account=A)["results"]}
    assert ids() == {"in"}
    assert ids(Filters(in_spam=True)) == {"junk"}
    assert ids(Filters(in_trash=True)) == {"bin"}
    assert server.search(account="gmail")["total"] == 0


def test_search_returns_the_web_link_and_folder_names(con, box):
    box.add("m1", folder="F-banks")
    sync(box, con)
    out = server.search(Filters(has_label="Newsletters/Banks"), account=A)
    res = out["results"][0]
    assert res["url"] == "https://outlook.live.com/owa/?ItemID=item-m1&exvsurl=1&viewmodel=ReadMessageItem"
    assert res["labels"] == ["Newsletters/Banks", "UNREAD"] and res["thread_id"] == "conv-m1"
    assert server.search(Filters(no_user_labels=False), account=A)["total"] == 1


def test_index_status_for_outlook(con, box):
    box.add("a")
    box.add("b", isRead=True)
    box.add("c", folder="F-news")
    box.add("d", folder="F-archive")
    box.add("e", folder="F-junkemail")
    box.add("f", folder="F-deleteditems")
    box.add("g", folder="F-sentitems")
    box.add("h", folder="F-drafts")
    assert server.index_status(account=A)[A]["full_sync_done"] is False
    sync(box, con)
    st = server.index_status(account=A)[A]
    assert st["by_folder"] == {"inbox": 2, "archive": 1, "custom_folders": 1, "sent": 1, "drafts": 1,
                               "trash": 1, "spam": 1, "other": 0}
    assert st["indexed"] == 8 == st["mailbox_total"]
    assert st["in_inbox"] == 2 and st["unread"] == 5   # a, c, d, g, h (Junk and Deleted Items not counted)
    assert st["full_sync_done"] and st["folders_tracked"] == 8 and st["folders_pending_initial_pass"] == 0
    assert st["last_sync"]
    assert set(server.index_status()) == {"gmail", "outlook"}


def test_list_labels_works_for_outlook(con, box):
    box.add("m1", folder="F-news")
    sync(box, con)
    lbl = {x["name"]: x for x in server.list_labels(account=A)["labels"]}
    assert lbl["Newsletters"]["count"] == 1 and lbl["Newsletters"]["type"] == "user"


def test_changes_to_outlook_are_refused_readably_for_now(con, box):
    box.add("m1")
    sync(box, con)
    plan = server.preview_action(Filters(ids=["m1"]), mark_read=True, account=A)
    with pytest.raises(ValueError, match="Outlook cannot change messages yet"):
        server.apply_action(plan["plan_id"])
    assert "UNREAD" in labels(con, "m1")
    with pytest.raises(ValueError, match="Outlook cannot"):
        server.create_labels(["New"], account=A)


def test_a_second_sync_at_once_is_busy(con, box, monkeypatch):
    def inner(*a, **k):
        with pytest.raises(SyncBusy):
            outlook.sync(box.client(), con)
        return {}
    monkeypatch.setattr(outlook, "_sync", inner)
    outlook.sync(box.client(), con)


def test_sync_loop_runs_both_accounts_and_one_failing_does_not_stop_the_other(con, box, monkeypatch, capsys):
    box.add("m1")
    monkeypatch.setattr(gmail, "service", lambda interactive=False: None)

    class Stop(Exception):
        pass

    def stop(_):
        raise Stop
    monkeypatch.setattr(cli.time, "sleep", stop)

    monkeypatch.setattr(gmail, "sync", lambda svc, con, **kw: (_ for _ in ()).throw(RuntimeError("gmail down")))
    with pytest.raises(Stop):
        cli._sync_loop(1)
    log = capsys.readouterr().out
    assert "[gmail] ERROR: RuntimeError: gmail down" in log and "[outlook] sync ok" in log

    monkeypatch.setattr(gmail, "sync", lambda svc, con, **kw: {"mode": "incremental"})

    def no_login(self):
        raise AuthRequired("Outlook is not signed in.")
    monkeypatch.setattr(providers.OutlookProvider, "client", no_login)
    with pytest.raises(Stop):
        cli._sync_loop(1)
    log = capsys.readouterr().out
    assert "[gmail] sync ok" in log and "[outlook] ERROR de autenticación: Outlook is not signed in." in log
