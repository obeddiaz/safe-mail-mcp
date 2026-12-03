"""Write side for Outlook (M4): folders, moves, read state, importance; apply, partial failures, undo;
label renames and merges, including saved rules shared with Gmail. Everything runs against the in-memory
Graph mailbox (tests/fake_graph.py): nothing reaches Microsoft."""

import pytest

from safe_mail_mcp import graph, providers, rules, server, store
from safe_mail_mcp.query import Filters
from tests.fake_graph import FakeOutlook

A = "outlook"


@pytest.fixture
def box(con, monkeypatch):
    monkeypatch.setattr(graph.time, "sleep", lambda s: None)
    fake = FakeOutlook()
    fake.add_folder("F-promo", "Promos", parent="F-inbox")
    fake.add_folder("F-jobs", "Jobs", parent="F-inbox")
    fake.add_folder("F-junksub", "Phish", parent="F-junkemail")
    monkeypatch.setattr(providers.OutlookProvider, "client", lambda self: fake.client())
    return fake


def sync(box, con):
    return server.providers.get(A).sync(box.client(), con, max_fetch=10**6)


def labels(con, mid):
    return store.get_labels_of(con, A, [mid])[mid]


def folder_of(con, mid):
    return con.execute("SELECT folder_id FROM messages WHERE account=? AND id=?", (A, mid)).fetchone()[0]


def moves(box):
    return [w for w in box.writes if w[1].endswith("/move")]


# ---------------------------------------------------------------- the Graph write guard

def test_graph_refuses_anything_outside_the_closed_list():
    ok = [("PATCH", "me/messages/m1", {"isRead": True}), ("PATCH", "me/messages/m1", {"importance": "high"}),
          ("POST", "me/messages/m1/move", {"destinationId": "archive"}),
          ("POST", "me/mailFolders/inbox/childFolders", {"displayName": "X"}),
          ("PATCH", "me/mailFolders/F1", {"displayName": "Y"})]
    for m, path, body in ok:
        graph.check_write(m, path, body)
    bad = [("DELETE", "me/messages/m1", {"x": 1}), ("POST", "me/messages/m1/move", {"destinationId": "deleteditems"}),
           ("POST", "me/messages/m1/move", {"destinationId": "JunkEmail"}), ("POST", "me/sendMail", {"message": {}}),
           ("POST", "me/messages/m1/forward", {"comment": "x"}), ("PATCH", "me/messages/m1", {"subject": "x"}),
           ("PATCH", "me/messages/m1", {"isRead": True, "body": {}}), ("PATCH", "me/messages/m1", {"importance": "low"}),
           ("POST", "me/messages/m1/copy", {"destinationId": "archive"}), ("PATCH", "me/mailFolders/F1", {"isHidden": True}),
           ("POST", "me/outlook/masterCategories", {"displayName": "x"}), ("POST", "me/mailFolders/F1/move", {"destinationId": "x"})]
    for m, path, body in bad:
        with pytest.raises(ValueError, match="refused"):
            graph.check_write(m, path, body)


def test_a_bad_item_in_a_write_batch_stops_the_whole_batch(box):
    c = box.client()
    with pytest.raises(ValueError):
        c.write_batch([{"id": "1", "method": "PATCH", "url": "me/messages/a", "body": {"isRead": True}},
                       {"id": "2", "method": "POST", "url": "me/messages/a/move", "body": {"destinationId": "deleteditems"}}])
    assert box.calls == []


# ---------------------------------------------------------------- folders

def test_create_labels_makes_folders_inside_the_inbox(con, box):
    box.add("m1")
    sync(box, con)
    out = server.create_labels(["Finance", "Jobs/Recruiters", "promos"], account=A)
    assert out == {"created": ["Finance", "Jobs/Recruiters"], "already_existed": ["promos"]}
    created = {box.folders[f]["name"]: box.folders[f]["parent"] for f in box.folders if f.startswith("F-new")}
    assert created == {"Finance": "F-inbox", "Recruiters": "F-jobs"}
    names = {n for (n,) in con.execute("SELECT name FROM labels WHERE account=? AND type='user'", (A,))}
    assert names == {"Promos", "Jobs", "Finance", "Jobs/Recruiters", "Junk Email/Phish"}   # named from the Inbox down
    assert [w[0] for w in box.writes] == ["POST", "POST"]


def test_inbox_folders_keep_the_prefix_when_a_top_level_folder_has_the_name(con, box):
    box.add_folder("F-top", "Promos")
    box.add("m1")
    sync(box, con)
    by_id = {i: n for i, n in con.execute("SELECT id, name FROM labels WHERE account=?", (A,))}
    assert by_id["Folder:F-top"] == "Promos" and by_id["Folder:F-promo"] == "Inbox/Promos"


# ---------------------------------------------------------------- apply and undo

def test_move_to_a_folder_and_undo(con, box):
    box.add("m1")
    box.add("m2", folder="F-jobs")
    sync(box, con)
    p = server.preview_action(Filters(ids=["m1", "m2"]), add_labels=["Promos"], account=A)
    res = server.apply_action(p["plan_id"])
    assert res["messages_changed"] == 2 and "failed" not in res
    assert box.msgs["m1"]["parentFolderId"] == "F-promo" and box.msgs["m2"]["parentFolderId"] == "F-promo"
    assert labels(con, "m1") == {"Folder:F-promo", "UNREAD"} and folder_of(con, "m1") == "F-promo"

    undo = server.undo_action(res["action_id"])
    assert undo["label_changes_reverted"] == 2
    assert box.msgs["m1"]["parentFolderId"] == "F-inbox" and box.msgs["m2"]["parentFolderId"] == "F-jobs"
    assert labels(con, "m2") == {"Folder:F-jobs", "UNREAD"} and folder_of(con, "m2") == "F-jobs"
    sync(box, con)   # the delta sync agrees with what apply/undo wrote
    assert labels(con, "m1") == {"INBOX", "UNREAD"} and labels(con, "m2") == {"Folder:F-jobs", "UNREAD"}


def test_archive_mark_read_and_importance(con, box):
    box.add("m1")
    sync(box, con)
    p = server.preview_action(Filters(ids=["m1"]), archive=True, mark_read=True, account=A)
    res = server.apply_action(p["plan_id"])
    assert box.msgs["m1"]["parentFolderId"] == "F-archive" and box.msgs["m1"]["isRead"] is True
    assert labels(con, "m1") == {"ARCHIVE"}
    # The property change goes first, then the move.
    assert [w[0] for w in box.writes] == ["PATCH", "POST"]
    server.undo_action(res["action_id"])
    assert box.msgs["m1"]["parentFolderId"] == "F-inbox" and box.msgs["m1"]["isRead"] is False

    p = server.preview_action(Filters(ids=["m1"]), add_labels=["IMPORTANT"], account=A)
    server.apply_action(p["plan_id"])
    assert box.msgs["m1"]["importance"] == "high" and box.msgs["m1"]["parentFolderId"] == "F-inbox"


def test_partial_failure_is_reported_and_undo_only_touches_what_changed(con, box):
    for i in range(1, 4):
        box.add(f"m{i}")
    sync(box, con)
    box.fail["m2"] = (403, "ErrorAccessDenied")
    p = server.preview_action(Filters(ids=["m1", "m2", "m3"]), add_labels=["Promos"], account=A)
    res = server.apply_action(p["plan_id"])
    assert res["messages_changed"] == 2
    assert res["failed"]["count"] == 1 and res["failed"]["ids"] == ["m2"]
    assert "ErrorAccessDenied" in next(iter(res["failed"]["reasons"]))
    assert labels(con, "m2") == {"INBOX", "UNREAD"} and box.msgs["m2"]["parentFolderId"] == "F-inbox"
    del box.fail["m2"]
    n_moves = len(moves(box))
    server.undo_action(res["action_id"])
    assert len(moves(box)) == n_moves + 2
    assert all(box.msgs[m]["parentFolderId"] == "F-inbox" for m in ("m1", "m2", "m3"))


def test_a_failed_read_change_does_not_move_the_message(con, box):
    box.add("m1")
    box.add("m2")
    sync(box, con)
    p = server.preview_action(Filters(ids=["m1", "m2"]), archive=True, mark_read=True, account=A)
    box.fail["m1"] = (500, "InternalServerError")
    res = server.apply_action(p["plan_id"])
    assert res["failed"]["ids"] == ["m1"] and box.msgs["m1"]["parentFolderId"] == "F-inbox"
    assert box.msgs["m2"]["parentFolderId"] == "F-archive"


def test_throttled_writes_are_retried_and_batches_hold_twenty(con, box):
    ids = [f"m{i:02d}" for i in range(45)]
    for i in ids:
        box.add(i)
    sync(box, con)
    box.throttle_once = {"m03", "m30"}
    p = server.preview_action(Filters(ids=ids), add_labels=["Jobs"], account=A)
    res = server.apply_action(p["plan_id"])
    assert res["messages_changed"] == 45 and "failed" not in res
    batches = [c for c in box.calls if c["url"].endswith("$batch") and c["json"]["requests"][0]["method"] == "POST"]
    assert [len(b["json"]["requests"]) for b in batches] == [20, 1, 20, 1, 5]   # each throttled one sent again
    assert all(box.msgs[i]["parentFolderId"] == "F-jobs" for i in ids)


def test_undo_leaves_alone_a_message_moved_again_since(con, box):
    box.add("m1")
    box.add("m2")
    sync(box, con)
    res = server.apply_action(server.preview_action(Filters(ids=["m1", "m2"]), add_labels=["Promos"],
                                                    account=A)["plan_id"])
    box.move("m1", "F-jobs")          # the user moved it by hand afterwards
    store.set_state(con, "outlook.full_done", "1")
    undo = server.undo_action(res["action_id"])
    assert undo["label_changes_reverted"] == 1 and undo["left_as_they_are"]["ids"] == ["m1"]
    assert box.msgs["m1"]["parentFolderId"] == "F-jobs" and box.msgs["m2"]["parentFolderId"] == "F-inbox"


def test_a_move_seen_after_the_preview_is_not_done(con, box):
    box.add("m1")
    sync(box, con)
    p = server.preview_action(Filters(ids=["m1"]), add_labels=["Promos"], account=A)
    box.move("m1", "F-jobs")
    store.set_state(con, "outlook.full_done", "1")   # apply syncs first and sees the new folder
    res = server.apply_action(p["plan_id"])
    assert res["messages_changed"] == 0 and box.msgs["m1"]["parentFolderId"] == "F-jobs"


def test_never_moves_into_junk_or_deleted_items(con, box):
    box.add("m1")
    sync(box, con)
    p = server.preview_action(Filters(ids=["m1"]), add_labels=["Junk Email/Phish"], account=A)
    with pytest.raises(ValueError, match="Junk Email"):
        server.apply_action(p["plan_id"])
    assert box.msgs["m1"]["parentFolderId"] == "F-inbox" and moves(box) == []
    with pytest.raises(ValueError, match="sistema"):
        server.preview_action(Filters(ids=["m1"]), add_labels=["TRASH"], account=A)


def test_rules_plan_applies_and_undoes_on_outlook(con, box):
    box.add("m1")
    box.add("m2", subject="Your verification code")
    sync(box, con)
    rules.save(con, rules.Rule(name="Shop", filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"],
                               accounts=["outlook"]))
    out = server.run_rules(since="all", account=A)
    res = server.apply_action(out["plan_id"])
    assert res["messages_changed"] == 1
    assert box.msgs["m1"]["parentFolderId"] == "F-promo" and box.msgs["m2"]["parentFolderId"] == "F-inbox"
    assert store.get_state(con, "outlook.rules.cursor") and store.get_state(con, "rules.cursor") is None
    server.undo_action(res["action_id"])
    assert box.msgs["m1"]["parentFolderId"] == "F-inbox"


# ---------------------------------------------------------------- rename and merge

def test_rename_folder_in_place_and_undo(con, box):
    box.add("m1", folder="F-promo")
    sync(box, con)
    with pytest.raises(ValueError, match="keeps the folder where it is"):
        server.rename_label("Promos", "Jobs/Promos", account=A)
    p = server.rename_label("Promos", "Deals", account=A)
    res = server.apply_action(p["plan_id"])
    assert box.folders["F-promo"]["name"] == "Deals" and box.folders["F-promo"]["parent"] == "F-inbox"
    assert con.execute("SELECT name FROM labels WHERE account=? AND id='Folder:F-promo'", (A,)).fetchone()[0] == "Deals"
    assert labels(con, "m1") == {"Folder:F-promo", "UNREAD"}
    server.undo_action(res["action_id"])
    assert box.folders["F-promo"]["name"] == "Promos"


def test_merge_moves_every_message_and_undo(con, box):
    box.add("m1", folder="F-promo")
    box.add("m2", folder="F-promo")
    sync(box, con)
    p = server.merge_labels("Promos", "Jobs", account=A)
    assert p["messages"] == 2 and "stays in Outlook" in p["after"]
    res = server.apply_action(p["plan_id"])
    assert all(box.msgs[m]["parentFolderId"] == "F-jobs" for m in ("m1", "m2"))
    assert "F-promo" in box.folders   # never deleted
    server.undo_action(res["action_id"])
    assert all(box.msgs[m]["parentFolderId"] == "F-promo" for m in ("m1", "m2"))


# ---------------------------------------------------------------- rules shared with Gmail

@pytest.fixture
def shared(con, box, fake, add_msg):
    """Gmail and Outlook both have a 'Promos' label; one shared rule uses it."""
    box.add("o1", folder="F-promo")
    sync(box, con)
    add_msg("g1", labels=("INBOX", "Label_3"))
    rules.save(con, rules.Rule(name="Shop", filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"]))
    return box


def test_renaming_a_label_used_by_a_shared_rule_asks_first(con, shared, fake):
    q = server.rename_label("Promos", "Deals")
    assert "plan_id" not in q and q["shared_rules"][0]["rule"] == "Shop"
    assert q["shared_rules"][0]["other_accounts"] == ["outlook"] and q["shared_rules"][0]["copy_name"] == "Shop (gmail)"
    assert con.execute("SELECT COUNT(*) FROM plans").fetchone()[0] == 0


def test_rename_in_both_mailboxes_and_undo_together(con, shared, fake):
    p = server.rename_label("Promos", "Deals", rules_scope="both")
    assert p["rules_updated"] == ["Shop"] and p["also_renamed_in"] == {"outlook": [{"from": "Promos", "to": "Deals"}]}
    res = server.apply_action(p["plan_id"])
    assert fake.label_names["Label_3"] == "Deals" and shared.folders["F-promo"]["name"] == "Deals"
    r = rules.get(con, "Shop")
    assert r.add_labels == ["Deals"] and r.accounts is None
    server.undo_action(res["action_id"])
    assert fake.label_names["Label_3"] == "Promos" and shared.folders["F-promo"]["name"] == "Promos"
    assert rules.get(con, "Shop").add_labels == ["Promos"]


def test_rename_only_in_this_mailbox_splits_the_rule_and_undo_joins_it(con, shared, fake):
    p = server.rename_label("Promos", "Deals", rules_scope="this", rule_copy_names={"Shop": "Shop deals"})
    assert p["rules_split"][0]["rule"] == "Shop"
    res = server.apply_action(p["plan_id"])
    assert res["rules_split"] == [{"rule": "Shop", "copy": "Shop deals"}]
    assert fake.label_names["Label_3"] == "Deals" and shared.folders["F-promo"]["name"] == "Promos"
    orig, copy = rules.get(con, "Shop"), rules.get(con, "Shop deals")
    assert orig.add_labels == ["Promos"] and orig.accounts == ["outlook"]
    assert copy.add_labels == ["Deals"] and copy.accounts == ["gmail"]
    server.undo_action(res["action_id"])
    assert [r.name for r in rules.load(con)] == ["Shop"]
    assert rules.get(con, "Shop").accounts is None and rules.get(con, "Shop").add_labels == ["Promos"]
    assert fake.label_names["Label_3"] == "Promos"


def test_merge_in_both_mailboxes_moves_outlook_mail_too(con, shared, fake, add_msg):
    con.execute("INSERT INTO labels(account,id,name,type) VALUES('gmail','Label_9','Jobs','user')")
    con.commit()
    fake.label_names["Label_9"] = "Jobs"
    p = server.merge_labels("Promos", "Jobs", rules_scope="both")
    assert p["also_merged_in"] == {"outlook": 1}
    res = server.apply_action(p["plan_id"])
    assert res["messages_changed"] == 2
    assert "Label_9" in fake.msgs["g1"] and shared.msgs["o1"]["parentFolderId"] == "F-jobs"
    assert rules.get(con, "Shop").add_labels == ["Jobs"]
    server.undo_action(res["action_id"])
    assert "Label_3" in fake.msgs["g1"] and shared.msgs["o1"]["parentFolderId"] == "F-promo"
    assert rules.get(con, "Shop").add_labels == ["Promos"]


def test_rules_limited_to_one_account_need_no_question(con, shared, fake):
    rules.save(con, rules.Rule(name="Shop", filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"],
                               accounts=["gmail"]))
    p = server.rename_label("Promos", "Deals")
    assert p["plan_id"] and p["rules_updated"] == ["Shop"]


# ---------------------------------------------------------------- $batch request ids and whole-batch failures

def test_ids_that_differ_only_in_case_go_in_one_batch(con, box):
    # Outlook ids are case-sensitive, but Graph compares $batch request ids without regard to case.
    a, b = "AAkALgAA-x-jKswAA", "AAkALgAA-x-jKSwAA"
    for mid in (a, b, "m1"):
        box.add(mid)
    sync(box, con)
    res = server.apply_action(server.preview_action(Filters(ids=[a, b, "m1"]), add_labels=["Promos"],
                                                    account=A)["plan_id"])
    assert res["messages_changed"] == 3 and "failed" not in res
    assert all(box.msgs[m]["parentFolderId"] == "F-promo" for m in (a, b, "m1"))
    batch = [c for c in box.calls if c["url"].endswith("$batch") and c["json"]["requests"][0]["method"] == "POST"][0]
    assert [r["id"] for r in batch["json"]["requests"]] == ["1", "2", "3"]


def test_a_repeated_id_in_a_plan_is_written_once(con, box):
    box.add("m1")
    box.add("m2")
    sync(box, con)
    plan_id = server._create_plan(con, "dup", [{"ids": ["m1", "m1", "m2"], "add": ["Folder:F-promo"],
                                                "remove": ["INBOX"]}], account=A)
    res = server.apply_action(plan_id)
    assert res["messages_changed"] == 2 and "failed" not in res
    assert len(moves(box)) == 2
    got = box.client().write_batch([{"id": "m1", "method": "PATCH", "url": "me/messages/m1", "body": {"isRead": True}}] * 3)
    assert list(got) == ["m1"] and len([w for w in box.writes if w[0] == "PATCH"]) == 1


@pytest.fixture
def half_applied(con, box):
    """45 inbox messages; the $batch holding m20..m39 is refused as a whole on the first apply."""
    ids = [f"m{i:02d}" for i in range(45)]
    for i in ids:
        box.add(i)
    sync(box, con)
    plan_id = server.preview_action(Filters(ids=ids), add_labels=["Promos"], account=A)["plan_id"]
    box.reject_batches_with = {"m25"}
    first = server.apply_action(plan_id)
    return box, ids, plan_id, first


def test_a_refused_batch_is_reported_and_the_rest_is_recorded(con, half_applied):
    box, ids, plan_id, res = half_applied
    assert res["action_id"] and res["messages_changed"] == 25
    assert res["failed"]["count"] == 20 and "batch refused by the fake" in next(iter(res["failed"]["reasons"]))
    assert "retry" in res
    moved = [i for i in ids if box.msgs[i]["parentFolderId"] == "F-promo"]
    assert len(moved) == 25 and all(not ("20" <= i[1:] <= "39") for i in moved)
    # The index matches the mailbox: moved ones in Promos, the refused ones still in the inbox.
    assert labels(con, "m00") == {"Folder:F-promo", "UNREAD"} and labels(con, "m25") == {"INBOX", "UNREAD"}
    assert con.execute("SELECT applied FROM plans WHERE id=?", (plan_id,)).fetchone()[0] == 0


def test_reapplying_a_half_applied_plan_only_does_the_rest(con, half_applied):
    box, ids, plan_id, first = half_applied
    box.reject_batches_with = set()
    n_moves = len(moves(box))
    again = server.apply_action(plan_id)
    assert again["messages_changed"] == 20 and again["already_in_target_state"] == 25 and "failed" not in again
    assert len(moves(box)) == n_moves + 20
    assert all(box.msgs[i]["parentFolderId"] == "F-promo" for i in ids)
    with pytest.raises(ValueError, match="ya se aplicó"):
        server.apply_action(plan_id)
    # Each run is its own action: undoing the first one brings back only its 25 messages.
    undo = server.undo_action(first["action_id"])
    assert undo["label_changes_reverted"] == 25
    back = [i for i in ids if box.msgs[i]["parentFolderId"] == "F-inbox"]
    assert len(back) == 25 and all(not ("20" <= i[1:] <= "39") for i in back)


def test_a_new_plan_after_a_partial_merge_moves_only_what_is_left(con, box):
    for i in range(30):
        box.add(f"b{i:02d}", folder="F-promo")
    sync(box, con)
    box.reject_batches_with = {"b25"}
    res = server.apply_action(server.merge_labels("Promos", "Jobs", account=A)["plan_id"])
    assert res["messages_changed"] == 20 and res["failed"]["count"] == 10
    box.reject_batches_with = set()
    p = server.merge_labels("Promos", "Jobs", account=A)
    assert p["messages"] == 10
    assert server.apply_action(p["plan_id"])["messages_changed"] == 10
    assert all(m["parentFolderId"] == "F-jobs" for m in box.msgs.values())


def test_merge_preview_points_out_security_notices(con, box):
    box.add("s1", folder="F-promo", subject="Your verification code is 123456")
    box.add("s2", folder="F-promo", subject="New sign-in to your account")
    box.add("n1", folder="F-promo", subject="Weekly deals")
    sync(box, con)
    p = server.merge_labels("Promos", "Jobs", account=A)
    notice = p["security_notices_included"]
    assert notice["count"] == 2 and len(notice["examples"]) == 2 and "nothing leaves the inbox" in notice["note"]
    assert p["messages"] == 3   # they are not held back
