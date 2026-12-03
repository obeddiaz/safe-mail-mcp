"""Saved rules as Outlook inbox rules (M5): conversion, report, create with preview/apply, undo.
Everything runs against the in-memory Graph mailbox (tests/fake_graph.py): nothing reaches Microsoft."""

import pytest

from safe_mail_mcp import graph, outlook_rules, providers, rules, server
from safe_mail_mcp.query import Filters
from tests.fake_graph import FakeOutlook

A = "outlook"


@pytest.fixture
def box(con, monkeypatch):
    monkeypatch.setattr(graph.time, "sleep", lambda s: None)
    fake = FakeOutlook()
    fake.add_folder("F-promo", "Promos", parent="F-inbox")
    fake.add_folder("F-sec", "Security", parent="F-inbox")
    fake.add_folder("F-clean", "Cleanup", parent="F-inbox")
    fake.add_folder("F-phish", "Phish", parent="F-junkemail")
    fake.add("m1")
    monkeypatch.setattr(providers.OutlookProvider, "client", lambda self: fake.client())
    providers.get(A).sync(fake.client(), con, max_fetch=10**6)
    return fake


def save(con, name, **kw):
    kw.setdefault("filters", Filters(from_domain=["shop.example"]))
    return rules.save(con, rules.Rule(name=name, **kw))


def conv(con, name):
    return outlook_rules.convert(con, rules.get(con, name))


# ---------------------------------------------------------------- conversion

def test_folder_rule_with_priority_and_guard(con, box):
    save(con, "Shop", priority=30, add_labels=["Promos"], mark_read=True)
    c = conv(con, "Shop")
    assert c.ok
    b = c.body
    assert b["sequence"] == 30 and b["isEnabled"] is True and b["displayName"] == "safe-mail-mcp: Shop"
    assert b["conditions"] == {"senderContains": ["@shop.example", ".shop.example"]}
    assert b["actions"] == {"moveToFolder": "F-promo", "markAsRead": True, "stopProcessingRules": True}
    assert "code" in b["exceptions"]["subjectContains"] and "password" in b["exceptions"]["subjectContains"]


def test_archive_moves_to_the_archive_folder_and_importance(con, box):
    save(con, "Arch", archive=True, stop_processing=False)
    save(con, "Boss", filters=Filters(from_addr=["Boss@Work.example"]), mark_important=True)
    a, b = conv(con, "Arch"), conv(con, "Boss")
    assert a.body["actions"] == {"moveToFolder": "F-archive"} and "exceptions" in a.body
    assert b.body["conditions"] == {"fromAddresses": [{"emailAddress": {"address": "boss@work.example"}}]}
    assert b.body["actions"] == {"markImportance": "high", "stopProcessingRules": True}
    assert "exceptions" not in b.body   # does not take mail out of the Inbox


def test_moving_to_security_has_no_guard(con, box):
    save(con, "Sec", filters=Filters(subject_preset="security"), add_labels=["Security"])
    c = conv(con, "Sec")
    assert c.ok and "exceptions" not in c.body
    assert "password" in c.body["conditions"]["subjectContains"]


def test_subjects_headers_any_of_and_subject_exceptions(con, box):
    save(con, "News", filters=Filters(has_list_unsubscribe=True,
                                      any_of=[Filters(subject_any=["deal", "sale"]), Filters(subject_contains="offer")],
                                      exclude=Filters(subject_contains="invoice")), archive=True)
    c = conv(con, "News")
    assert c.ok
    assert c.body["conditions"] == {"headerContains": ["List-Unsubscribe"], "subjectContains": ["deal", "sale", "offer"]}
    exc = c.body["exceptions"]["subjectContains"]
    assert exc[0] == "invoice" and "code" in exc   # the rule's own exception and the guard, one list


@pytest.mark.parametrize("filters,why", [
    (Filters(auth_fail=True), "auth_fail"),
    (Filters(subject_regex="^x"), "subject_regex"),
    (Filters(from_domain=["a.example"], after="2026-01-01"), "after"),
    (Filters(any_of=[Filters(from_domain=["a.example"]), Filters(subject_contains="x")]), "any_of"),
    (Filters(subject_contains="a", subject_any=["b"]), "same kind"),
    (Filters(from_domain=["a.example"], exclude=Filters(from_addr=["x@a.example"], subject_contains="y")),
     "several kinds"),
    (Filters(category=["promotions"]), "category"),
])
def test_what_cannot_convert_says_why(con, box, filters, why):
    save(con, "R", filters=filters, mark_read=True)
    c = conv(con, "R")
    assert not c.ok and any(why in b for b in c.blockers), c.blockers


def test_guards_and_folders_block_conversion(con, box):
    save(con, "Clean", add_labels=["Cleanup"])
    save(con, "Two", filters=Filters(from_domain=["b.example"]), add_labels=["Promos", "Security"])
    save(con, "Junk", filters=Filters(from_domain=["c.example"]), add_labels=["Junk Email/Phish"])
    save(con, "Except", filters=Filters(from_domain=["d.example"], exclude=Filters(from_addr=["vip@d.example"])),
         archive=True)
    assert "written to" in " ".join(conv(con, "Clean").blockers)
    assert "more than one folder" in " ".join(conv(con, "Two").blockers)
    assert "not a folder a rule may move" in " ".join(conv(con, "Junk").blockers)
    assert "guard must be the only kind" in " ".join(conv(con, "Except").blockers)


def test_sender_exception_is_fine_when_mail_stays_in_the_inbox(con, box):
    save(con, "Read", filters=Filters(from_domain=["d.example"], exclude=Filters(from_addr=["vip@d.example"])),
         mark_read=True)
    c = conv(con, "Read")
    assert c.ok and c.body["exceptions"] == {"fromAddresses": [{"emailAddress": {"address": "vip@d.example"}}]}


def test_report_lists_every_outlook_rule(con, box):
    save(con, "Shop", add_labels=["Promos"])
    save(con, "Auth", filters=Filters(auth_fail=True), add_labels=["Promos"])
    save(con, "GmailOnly", filters=Filters(from_domain=["g.example"]), mark_read=True, accounts=["gmail"])
    rep = {r["rule"]: r for r in server.outlook_rules_report()["rules"]}
    assert set(rep) == {"Shop", "Auth"}
    assert rep["Shop"]["can_be_outlook_rule"] and rep["Shop"]["outlook_rule"]["then"]["moveToFolder"] == "Promos"
    assert not rep["Auth"]["can_be_outlook_rule"] and "auth_fail" in rep["Auth"]["why_not"][0]
    assert box.rules == {}


# ---------------------------------------------------------------- create, never twice, undo

def test_create_apply_and_undo(con, box):
    save(con, "Shop", add_labels=["Promos"])
    p = server.create_outlook_rule("Shop")
    assert p["outlook_rule"]["then"]["moveToFolder"] == "Promos" and box.rules == {}
    res = server.apply_action(p["plan_id"])
    (rid, created), = box.rules.items()
    assert created["actions"]["moveToFolder"] == "F-promo" and created["conditions"]
    assert server.list_actions(account=A)["actions"][0]["created_outlook_rule"] == "Shop"

    other = {"id": "R-user", "displayName": "Mine", "conditions": {"subjectContains": ["x"]},
             "actions": {"markAsRead": True}}
    box.rules["R-user"] = other
    out = server.undo_action(res["action_id"])
    assert out["outlook_rule_removed"] == "Shop"
    assert box.rules == {"R-user": other}   # only the rule it created is removed
    assert [w[0] for w in box.writes] == ["POST", "DELETE"]


def test_never_creates_the_same_rule_twice(con, box):
    save(con, "Shop", add_labels=["Promos"])
    server.apply_action(server.create_outlook_rule("Shop")["plan_id"])
    p = server.create_outlook_rule("Shop")
    assert "already created" in p["warning"]
    with pytest.raises(ValueError, match="already exists"):
        server.apply_action(p["plan_id"])
    assert len(box.rules) == 1


def test_undo_when_the_rule_was_already_removed(con, box):
    save(con, "Shop", add_labels=["Promos"])
    res = server.apply_action(server.create_outlook_rule("Shop")["plan_id"])
    box.rules.clear()
    out = server.undo_action(res["action_id"])
    assert out["undone"] and "already been removed" in out["note"]


def test_a_rule_that_cannot_convert_makes_no_plan(con, box):
    save(con, "Auth", filters=Filters(auth_fail=True), add_labels=["Promos"])
    with pytest.raises(ValueError, match="cannot become an Outlook rule"):
        server.create_outlook_rule("Auth")


def test_graph_refuses_rules_that_could_harm(box):
    c = box.client()
    base = {"displayName": "x", "sequence": 1, "conditions": {"subjectContains": ["x"]}}
    for actions in ({"delete": True}, {"forwardTo": [{"emailAddress": {"address": "a@b.example"}}]},
                    {"moveToFolder": "deleteditems"}, {"moveToFolder": "junkemail"}, {"permanentDelete": True},
                    {"assignCategories": ["x"]}, {"redirectTo": []}):
        with pytest.raises(ValueError, match="refused"):
            c.write("POST", "me/mailFolders/inbox/messageRules", {**base, "actions": actions})
    with pytest.raises(ValueError, match="without conditions"):
        c.write("POST", "me/mailFolders/inbox/messageRules", {**base, "conditions": {}, "actions": {"markAsRead": True}})
    with pytest.raises(ValueError, match="refused"):
        c.write("POST", "me/mailFolders/inbox/messageRules",
                {**base, "conditions": {"bodyContains": ["x"]}, "actions": {"markAsRead": True}})
    with pytest.raises(ValueError, match="refused"):
        c.write("DELETE", "me/mailFolders/F-promo", None)
    with pytest.raises(ValueError, match="refused"):
        c.write("DELETE", "me/messages/m1", None)
    assert box.writes == []
