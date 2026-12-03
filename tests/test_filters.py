import re
import xml.etree.ElementTree as ET

import pytest

from safe_mail_mcp import gmail, gmail_filters, query, rules, server
from safe_mail_mcp.query import Filters
from tests.test_rules import SAMPLE_RULES, all_labels, rule_set  # noqa: F401 - fixtures


def save(**kw):
    kw.setdefault("name", "r")
    return server.save_rule(rules.Rule(**kw))


def report(name):
    return next(r for r in server.export_filters_xml()["rules"] if r["rule"] == name)


@pytest.fixture
def settings_scope(monkeypatch):
    monkeypatch.setattr(gmail, "has_settings_scope", lambda: True)


# ---------------------------------------------------------------- query conversion

@pytest.mark.parametrize("f,expected", [
    (Filters(from_addr=["a@x.example"]), "from:a@x.example"),
    (Filters(from_addr=["a@x.example", "b@y.example"]), "from:(a@x.example OR b@y.example)"),
    (Filters(from_domain=["@x.example"]), "from:x.example"),
    (Filters(subject_any=["billing", "your invoice"]), 'subject:(billing OR "your invoice")'),
    (Filters(subject_contains='say "hi"'), 'subject:"say  hi"'),
    (Filters(category=["promotions"]), "category:promotions"),
    (Filters(category=["promotions", "social"]), "(category:promotions OR category:social)"),
    (Filters(has_label="Jobs/Alerts", not_label="Read Later"), "label:jobs-alerts -label:read-later"),
    (Filters(gmail_query="has:attachment"), "(has:attachment)"),
    (Filters(any_of=[Filters(from_addr=["a@x.example"]), Filters(from_domain=["y.example"])]),
     "((from:a@x.example) OR (from:y.example))"),
    (Filters(from_domain=["x.example"], exclude=Filters(from_addr=["ok@x.example"])),
     "from:x.example -(from:ok@x.example)"),
])
def test_to_query(f, expected):
    q, blockers, _ = gmail_filters.to_query(f)
    assert q == expected and blockers == []


@pytest.mark.parametrize("field,value", [
    ("auth_fail", True), ("has_list_unsubscribe", True), ("bulk", True), ("subject_regex", "x"),
    ("in_inbox", True), ("unread", True), ("after", "2026-01-01"), ("no_user_labels", True), ("ids", ["m"]),
])
def test_unsupported_conditions_block_conversion(field, value):
    _, blockers, _ = gmail_filters.to_query(Filters(from_domain=["x.example"], **{field: value}))
    assert blockers and blockers[0].startswith(field)


def test_unsupported_condition_inside_any_of_blocks_too():
    _, blockers, _ = gmail_filters.to_query(Filters(any_of=[Filters(from_domain=["a.example"]), Filters(auth_fail=True)]))
    assert blockers


@pytest.mark.parametrize("preset", ["codes", "security"])
def test_every_preset_phrase_matches_its_local_pattern(preset):
    for phrase in query.PRESET_PHRASES[preset]:
        assert re.search(query.SUBJECT_PRESETS[preset], f"Your {phrase} here", re.I), phrase


# ---------------------------------------------------------------- the rule set

def test_report_explains_what_cannot_become_a_filter(con, rule_set):
    rep = {r["rule"]: r for r in server.export_filters_xml()["rules"]}
    assert not rep["Review"]["can_be_filter"] and "auth_fail" in rep["Review"]["why_not"][0]
    assert not rep["Suspicious"]["can_be_filter"]
    assert any("written to" in w for w in rep["Cleanup"]["why_not"])
    assert any("has_list_unsubscribe" in w for w in rep["Promos"]["why_not"])
    assert rep["Finance"]["can_be_filter"] and rep["Jobs/Recruiters"]["can_be_filter"]


def test_filters_leave_out_what_earlier_overlapping_rules_take(con, rule_set):
    notif = report("Notifications")["gmail_search"]
    # Jobs/Recruiters also matches social.example and runs first: Notifications must leave it out.
    # Only the part of Jobs/Recruiters that can match social.example is repeated.
    assert notif.startswith("from:social.example -(from:inmail@social.example) -subject:")
    # Finance never matches social.example: no need to repeat it.
    assert "pay.example" not in notif
    # Security's sender branch cannot match social.example, and its subject branch (like the whole
    # Security/Codes rule) is already covered by the archive guard: neither is repeated.
    assert "accounts.example" not in notif
    assert "subject:(otp OR" not in notif  # exact phrases only where a filter selects mail


def test_non_archiving_filters_do_leave_out_earlier_subject_rules(con, rule_set):
    # Finance does not archive, so it has no guard and must leave out the code-subject rule itself
    # (written with the short, broad words, since it is only used to leave mail out).
    assert "-(subject:(code OR código" in report("Finance")["gmail_search"]
    assert 'subject:(otp OR "one-time code"' in report("Security/Codes")["gmail_search"]


def test_archiving_filters_keep_security_subjects_in_the_inbox(con, rule_set):
    notif = report("Notifications")["gmail_search"]
    assert notif.endswith(" -subject:(code OR código OR codigo OR otp OR one-time OR verification OR verificación "
                          'OR verify OR verifica OR password OR contraseña OR security OR seguridad OR sign-in OR '
                          '"sign in" OR "inicio de sesión" OR "account deletion" OR "delete your account" OR eliminación)')
    assert "-subject:" not in report("Finance")["gmail_search"]  # does not archive


def test_note_when_an_earlier_rule_cannot_be_left_out(con, rule_set):
    notes = " ".join(report("Finance")["notes"])
    assert "Review take first" in notes
    assert "Suspicious" not in notes  # only matches sketchy.example, which Finance never does


def test_disabled_and_too_long_rules(con, all_labels):
    save(name="off", enabled=False, filters=Filters(from_domain=["a.example"]), add_labels=["Promos"])
    save(name="huge", filters=Filters(from_addr=[f"user{i}@long-domain-name.example" for i in range(80)]),
         add_labels=["Promos"])
    assert "disabled" in report("off")["why_not"][0]
    assert "characters" in report("huge")["why_not"][0]


# ---------------------------------------------------------------- XML

def test_xml_is_valid_and_matches_gmail_format(con, rule_set):
    xml = server.export_filters_xml()["xml"]
    root = ET.fromstring(xml)
    ns = {"a": "http://www.w3.org/2005/Atom", "apps": "http://schemas.google.com/apps/2006"}
    entries = root.findall("a:entry", ns)
    props = [{p.get("name"): p.get("value") for p in e.findall("apps:property", ns)} for e in entries]
    by_label = {p.get("label"): p for p in props}
    assert set(by_label) == {"Security/Codes", "Security", "Jobs/Recruiters", "Finance", "Notifications"}
    assert by_label["Notifications"]["shouldArchive"] == "true" and by_label["Notifications"]["shouldMarkAsRead"] == "true"
    assert by_label["Jobs/Recruiters"]["shouldAlwaysMarkAsImportant"] == "true"
    assert "shouldArchive" not in by_label["Finance"]
    assert all(e.find("a:category", ns).get("term") == "filter" for e in entries)


def test_xml_escapes_quotes_and_ampersands(con, all_labels):
    save(name="A & B", filters=Filters(subject_any=['say "hi" & <bye>']), add_labels=["Promos"])
    root = ET.fromstring(server.export_filters_xml()["xml"])  # must parse
    words = [p.get("value") for p in root.iter("{http://schemas.google.com/apps/2006}property")
             if p.get("name") == "hasTheWord"]
    assert words == ['subject:"say  hi  & <bye>"']


def test_rule_with_two_labels_becomes_two_entries(con, all_labels):
    save(filters=Filters(from_domain=["a.example"]), add_labels=["Promos", "Review"], archive=True)
    root = ET.fromstring(server.export_filters_xml()["xml"])
    assert len(root.findall("{http://www.w3.org/2005/Atom}entry")) == 2


# ---------------------------------------------------------------- create, apply, undo

def test_create_filter_is_a_preview_then_apply_then_undo(con, fake, rule_set, settings_scope):
    prev = server.create_gmail_filter("Notifications")
    assert fake.calls == [] and prev["will_remove"] == ["INBOX", "UNREAD"] and prev["will_add"] == ["Notifications"]
    res = server.apply_action(prev["plan_id"])
    (f,) = fake.saved_filters.values()
    assert f["criteria"] == {"query": prev["gmail_search"]}
    assert f["action"] == {"addLabelIds": ["Label_106"], "removeLabelIds": ["INBOX", "UNREAD"]}
    assert server.list_actions()["actions"][0]["created_gmail_filter"] == res["gmail_filter_id"]
    server.undo_action(res["action_id"])
    assert fake.saved_filters == {}


def test_important_is_added_as_a_label(con, fake, rule_set, settings_scope):
    server.apply_action(server.create_gmail_filter("Jobs/Recruiters")["plan_id"])
    (f,) = fake.saved_filters.values()
    assert "IMPORTANT" in f["action"]["addLabelIds"] and "removeLabelIds" not in f["action"]


def test_identical_filter_is_not_created_twice(con, fake, rule_set, settings_scope):
    server.apply_action(server.create_gmail_filter("Finance")["plan_id"])
    with pytest.raises(ValueError, match="already exists"):
        server.apply_action(server.create_gmail_filter("Finance")["plan_id"])
    assert len(fake.saved_filters) == 1


def test_undo_when_filter_was_already_removed_in_gmail(con, fake, rule_set, settings_scope):
    res = server.apply_action(server.create_gmail_filter("Finance")["plan_id"])
    fake.saved_filters.clear()
    assert "already been removed" in server.undo_action(res["action_id"])["note"]


def test_rule_that_cannot_be_a_filter_says_why(con, fake, rule_set, settings_scope):
    with pytest.raises(ValueError, match="cannot become a Gmail filter: auth_fail"):
        server.create_gmail_filter("Review")


def test_missing_permission_is_explained(con, fake, rule_set, monkeypatch):
    monkeypatch.setattr(gmail, "has_settings_scope", lambda: False)
    with pytest.raises(ValueError, match="gmail.settings.basic"):
        server.create_gmail_filter("Finance")


def test_filters_never_forward_trash_or_spam(fake):
    for bad in ({"forward": "x@evil.example"}, {"addLabelIds": ["TRASH"]}, {"addLabelIds": ["SPAM"]}):
        with pytest.raises(ValueError):
            gmail.create_filter(fake, {"query": "x"}, bad)


@pytest.mark.parametrize("preset", ["codes", "security"])
def test_broad_terms_cover_every_exact_phrase(preset):
    # What a filter leaves out must include everything the exact preset would select.
    for phrase in query.PRESET_PHRASES[preset]:
        words = phrase.lower()
        assert any(t in words for t in gmail_filters.BROAD_TERMS[preset]), phrase


def test_exclusions_keep_only_senders_that_can_overlap(con, all_labels):
    save(name="Finance", priority=1, filters=Filters(any_of=[
        Filters(from_addr=["pay@bank.example", "billing@social.example"]),
        Filters(from_domain=["broker.example"]),
    ]), add_labels=["Finance"])
    save(name="Notifications", priority=2, filters=Filters(from_domain=["social.example"]),
         add_labels=["Notifications"], archive=True)
    q = report("Notifications")["gmail_search"]
    assert q.startswith("from:social.example -(from:billing@social.example) ")
    assert "bank.example" not in q and "broker.example" not in q


def test_rules_with_disjoint_senders_do_not_exclude_each_other(con, all_labels):
    save(name="A", priority=1, filters=Filters(from_domain=["a.example"]), add_labels=["Promos"])
    save(name="B", priority=2, filters=Filters(from_domain=["b.example"]), add_labels=["Review"])
    assert report("B")["gmail_search"] == "from:b.example"
