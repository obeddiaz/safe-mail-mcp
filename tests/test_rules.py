import anyio
import pytest

from safe_mail_mcp import gmail, rules, server, store
from safe_mail_mcp.query import Filters

SEED_LABELS = ["Jobs/Recruiters", "Jobs/Alerts", "Finance", "Receipts", "Security", "Security/Codes",
               "Notifications", "Promos", "Cleanup", "Suspicious", "Review", "SMS", "Personal"]


@pytest.fixture
def all_labels(con, fake):
    """Creates every seed label (Cleanup, Security and Promos already exist in conftest)."""
    _, by_name = server._label_maps(con)
    for i, name in enumerate(SEED_LABELS):
        if name.lower() in by_name:
            continue
        lid = f"Label_{100 + i}"
        con.execute("INSERT INTO labels(account,id,name,type) VALUES(?,?,?,'user')", (gmail.ACCOUNT, lid, name))
        fake.label_names[lid] = name
    con.commit()
    _, by_name = server._label_maps(con)
    return lambda name: by_name[name.lower()]


def rule(**kw):
    kw.setdefault("name", "r")
    return rules.Rule(**kw)


def ids_of(con, f: Filters):
    w, p = server._where(con, f)
    return {r[0] for r in con.execute(f"SELECT m.id FROM messages m WHERE {w}", p)}


def labels(con, mid):
    return store.get_labels_of(con, gmail.ACCOUNT, [mid])[mid]


# ---------------------------------------------------------------- new filters

def test_any_of_exclude_category_regex_and_no_user_labels(con, add_msg):
    add_msg("a", from_addr="x@one.com", labels=("INBOX", "CATEGORY_PROMOTIONS"))
    add_msg("b", from_addr="keep@two.com", subject="Your verification code is 1234")
    add_msg("c", from_addr="drop@two.com", labels=("INBOX", "Label_1"))
    assert ids_of(con, Filters(any_of=[Filters(from_domain=["one.com"]), Filters(from_addr=["keep@two.com"])])) == {"a", "b"}
    assert ids_of(con, Filters(from_domain=["two.com"], exclude=Filters(from_addr=["drop@two.com"]))) == {"b"}
    assert ids_of(con, Filters(category=["promotions"])) == {"a"}
    assert ids_of(con, Filters(subject_regex=r"verification code")) == {"b"}
    assert ids_of(con, Filters(no_user_labels=True)) == {"a", "b"}
    assert ids_of(con, Filters(no_user_labels=False)) == {"c"}


def test_bad_regex_and_category_give_clear_errors(con):
    with pytest.raises(ValueError, match="Invalid regular expression"):
        rules.validate(rule(filters=Filters(subject_regex="("), archive=True))
    with pytest.raises(ValueError, match="Unknown category"):
        rules.validate(rule(filters=Filters(category=["junk"]), archive=True))
    with pytest.raises(ValueError, match="does nothing"):
        rules.validate(rule(filters=Filters(from_domain=["x.com"])))
    with pytest.raises(ValueError, match="no filters"):
        rules.validate(rule(filters=Filters(), archive=True))


# ---------------------------------------------------------------- storage

def test_save_by_name_replaces_and_delete_returns_restorable_rule(con):
    a = server.save_rule(rule(name="Promos", filters=Filters(from_domain=["x.com"]), add_labels=["Promos"]))
    b = server.save_rule(rule(name="promos", filters=Filters(from_domain=["y.com"]), add_labels=["Promos"]))
    assert a["rule_id"] == b["rule_id"]
    listed = server.list_rules()["rules"]
    assert len(listed) == 1 and listed[0]["filters"]["from_domain"] == ["y.com"]
    gone = server.delete_rule("Promos")
    assert server.list_rules()["rules"] == []
    server.save_rule(rules.Rule(**gone["restore_with_save_rule"]))
    assert server.list_rules()["rules"][0]["name"] == gone["deleted"]


def test_save_warns_about_missing_labels(con):
    out = server.save_rule(rule(filters=Filters(from_domain=["x.com"]), add_labels=["Nope"]))
    assert "create_labels" in out["warning"]


# ---------------------------------------------------------------- evaluation

def test_priority_and_stop_processing_prevent_conflicts(con, fake, add_msg):
    add_msg("m", from_addr="a@shop.example")
    server.save_rule(rule(name="first", priority=1, filters=Filters(from_domain=["shop.example"]), add_labels=["Security"]))
    server.save_rule(rule(name="second", priority=2, filters=Filters(from_domain=["shop.example"]),
                          add_labels=["Cleanup"], archive=True))
    res = server.run_rules(since="all")
    assert res["messages_to_change"] == 1
    assert res["changes"] == [{"count": 1, "add": ["Security"], "remove": []}]
    assert fake.calls == []  # a dry run never touches Gmail


def test_without_stop_processing_later_rules_add_but_cannot_contradict(con, add_msg):
    add_msg("m", from_addr="a@shop.example")
    server.save_rule(rule(name="first", priority=1, filters=Filters(from_domain=["shop.example"]),
                          add_labels=["Security"], stop_processing=False))
    server.save_rule(rule(name="second", priority=2, filters=Filters(from_domain=["shop.example"]),
                          add_labels=["Promos"], remove_labels=["Security"]))
    res = server.run_rules(since="all")
    (change,) = res["changes"]
    assert sorted(change["add"]) == ["Promos", "Security"] and change["remove"] == []


def test_cleanup_never_touches_senders_user_wrote_to(con, add_msg):
    add_msg("s", from_addr="me@mine.example", labels=("SENT",), to_addrs="friend@shop.example")
    add_msg("f", from_addr="friend@shop.example")
    add_msg("x", from_addr="spam@shop.example")
    server.save_rule(rule(name="Cleanup", filters=Filters(from_domain=["shop.example"]),
                          add_labels=["Cleanup"], archive=True))
    res = server.run_rules(since="all")
    assert res["messages_to_change"] == 1
    assert res["rules"][0]["skipped_wrote_to_sender"] == 1


def test_wrote_to_guard_does_not_apply_to_other_labels(con, add_msg):
    add_msg("s", from_addr="me@mine.example", labels=("SENT",), to_addrs="friend@shop.example")
    add_msg("f", from_addr="friend@shop.example")
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"]))
    assert server.run_rules(since="all")["messages_to_change"] == 1


@pytest.mark.parametrize("subject", ["Your verification code", "Security alert", "Tu código de verificación",
                                     "New sign-in to your account", "Your OTP is 1234"])
def test_archiving_rules_skip_security_subjects(con, add_msg, subject):
    add_msg("m", subject=subject)
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"], archive=True))
    res = server.run_rules(since="all")
    assert res["messages_to_change"] == 0
    assert res["rules"][0]["skipped_security_subject"] == 1


CODE_SUBJECTS = [
    "Your verification code", "Acme account security code", "Código de seguridad de la cuenta Acme",
    "Su código de verificación de inicio de sesión de Acme", "Your sign-in code is 543349", "Acme email verification",
    "Acme Email Verification", "Acme Verification Code", "Acción requerida para verificación de dos pasos",
    "123456 is your Acme code", "Your OTP is 1234", "Your one-time passcode",
]
NOT_CODE_SUBJECTS = [  # shapes of real subjects that a looser pattern got wrong
    "Use promo code SAVE20", "Discount code inside", "Code review tips",
    "¡Últimos días de Pre-order! Cargador gratis usando tu código. 📱",
    "Here's your code to save on a smart speaker", "5 Javascript Clean Coding Patterns To Enhance your Code",
    "A Former Client Told Me My Code is Bad", "Get your code on to our sandbox",
    "Webinar - Learn How Continuous Verification Helps Accelerate Efficiency",
]


@pytest.mark.parametrize("subject", CODE_SUBJECTS)
def test_codes_pattern_matches_real_code_mail(subject):
    import re
    assert re.search(rules.CODES_RE, subject, re.I)


@pytest.mark.parametrize("subject", NOT_CODE_SUBJECTS)
def test_codes_pattern_ignores_promos_and_articles(subject):
    import re
    assert not re.search(rules.CODES_RE, subject, re.I)


@pytest.mark.parametrize("subject", NOT_CODE_SUBJECTS)
def test_promo_codes_are_not_security(con, add_msg, subject):
    add_msg("m", subject=subject)
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"], archive=True))
    assert server.run_rules(since="all")["messages_to_change"] == 1


def test_archiving_rules_skip_messages_already_labelled_security(con, add_msg):
    add_msg("m", labels=("INBOX", "Label_2"), subject="Weekly digest")  # Label_2 = Security
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"], archive=True))
    assert server.run_rules(since="all")["messages_to_change"] == 0


def test_non_archiving_rule_may_label_security_subjects(con, add_msg):
    add_msg("m", subject="Security alert")
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Security"]))
    assert server.run_rules(since="all")["messages_to_change"] == 1


def test_rule_with_missing_label_is_skipped_not_fatal(con, add_msg):
    add_msg("m")
    server.save_rule(rule(name="broken", priority=1, filters=Filters(from_domain=["shop.example"]), add_labels=["Nope"]))
    server.save_rule(rule(name="ok", priority=2, filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"]))
    res = server.run_rules(since="all")
    assert res["messages_to_change"] == 1
    assert res["skipped_rules"][0]["rule"] == "broken"


def test_already_labelled_messages_are_not_in_the_plan(con, add_msg):
    add_msg("m", labels=("Label_3",))  # already Promos and archived
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"], archive=True))
    res = server.run_rules(since="all")
    assert res["messages_to_change"] == 0 and "plan_id" not in res


def test_disabled_rules_do_not_run(con, add_msg):
    add_msg("m")
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"], enabled=False))
    assert server.run_rules(since="all")["messages_to_change"] == 0


# ---------------------------------------------------------------- apply, undo, since

def test_apply_and_undo_a_rules_plan(con, fake, add_msg):
    add_msg("a")
    add_msg("b", from_addr="x@other.example")
    server.save_rule(rule(name="p", priority=1, filters=Filters(from_domain=["shop.example"]),
                          add_labels=["Promos"], archive=True))
    server.save_rule(rule(name="s", priority=2, filters=Filters(from_domain=["other.example"]),
                          add_labels=["Security"], mark_important=True))
    res = server.apply_action(server.run_rules(since="all")["plan_id"])
    assert fake.msgs["a"] == {"UNREAD", "Label_3"}
    assert fake.msgs["b"] == {"INBOX", "UNREAD", "Label_2", "IMPORTANT"}
    server.undo_action(res["action_id"])
    assert fake.msgs["a"] == fake.msgs["b"] == {"INBOX", "UNREAD"}
    assert labels(con, "a") == {"INBOX", "UNREAD"}


def test_last_sync_only_sees_messages_indexed_after_the_last_applied_run(con, fake, add_msg, monkeypatch):
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"]))
    add_msg("old")
    first = server.run_rules()                          # no cursor yet: whole index, with a warning
    assert first["messages_to_change"] == 1 and "warning" in first
    server.apply_action(first["plan_id"])

    assert server.run_rules()["messages_to_change"] == 0
    cursor = int(store.get_state(con, "rules.cursor"))
    add_msg("new", indexed_at=cursor + 5)
    res = server.run_rules()
    assert res["messages_to_change"] == 1 and "warning" not in res


def test_dry_run_does_not_move_the_cursor(con, add_msg):
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"]))
    add_msg("m")
    server.run_rules()
    assert store.get_state(con, "rules.cursor") is None


def test_since_date_and_bad_since(con, add_msg):
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"]))
    add_msg("old", date=1_600_000_000)
    add_msg("new", date=1_800_000_000)
    assert server.run_rules(since="2025-01-01")["messages_to_change"] == 1
    with pytest.raises(ValueError, match="since must be"):
        server.run_rules(since="yesterday")


def test_refetching_a_message_keeps_its_first_indexed_at(con, add_msg):
    add_msg("m", indexed_at=111)
    add_msg("m", indexed_at=999)
    assert con.execute("SELECT indexed_at FROM messages WHERE id='m'").fetchone()[0] == 111


def test_auto_preview_after_sync(con, fake, add_msg, monkeypatch):
    store.set_state(con, "gmail.full_done", "1")
    monkeypatch.setattr(gmail, "sync", lambda svc, con, max_fetch=0: {"mode": "incremental"})
    server.save_rule(rule(filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"]))
    add_msg("m")
    assert "rules_preview" not in server.gmail_sync()
    server.set_rules_auto_preview(True)
    out = server.gmail_sync()
    assert out["rules_preview"]["messages_to_change"] == 1
    assert fake.calls == []  # preview only


# ---------------------------------------------------------------- MCP schema

def test_rule_tools_are_registered_with_nested_filter_schema():
    s = server.build_server()
    tools = {t.name: t for t in anyio.run(s.list_tools)}
    assert {"save_rule", "list_rules", "delete_rule", "run_rules", "set_rules_auto_preview"} <= set(tools)
    assert "any_of" in str(tools["save_rule"].input_schema)


def test_save_rule_through_mcp(con):
    s = server.build_server()
    anyio.run(s.call_tool, "save_rule", {"rule": {
        "name": "Promos", "filters": {"any_of": [{"category": ["promotions"]}, {"from_addr": ["a@b.c"]}]},
        "add_labels": ["Promos"], "archive": True}})
    assert server.list_rules()["rules"][0]["filters"]["any_of"][1]["from_addr"] == ["a@b.c"]


# ---------------------------------------------------------------- a full rule set, end to end
# Generic senders on purpose: the user's real rules live in their index, not in this public repo.

SAMPLE_RULES = [
    {"name": "Suspicious", "priority": 10, "filters": {"auth_fail": True, "from_domain": ["sketchy.example"]},
     "add_labels": ["Suspicious"], "archive": True, "mark_read": True},
    {"name": "Review", "priority": 20, "filters": {"auth_fail": True}, "add_labels": ["Review"], "archive": True},
    {"name": "Security/Codes", "priority": 30, "filters": {"subject_preset": "codes"},
     "add_labels": ["Security/Codes"]},
    {"name": "Security", "priority": 40, "filters": {"any_of": [
        {"from_domain": ["accounts.example"]}, {"subject_preset": "security"}]},
     "add_labels": ["Security"]},
    {"name": "Jobs/Recruiters", "priority": 50, "filters": {"any_of": [
        {"from_addr": ["inmail@social.example"]}, {"from_domain": ["ats.example"]}]},
     "add_labels": ["Jobs/Recruiters"], "mark_important": True},
    {"name": "Finance", "priority": 80, "filters": {"any_of": [
        {"from_addr": ["service@pay.example"]},
        {"from_addr": ["no-reply@cloud.example"], "subject_any": ["billing", "invoice"]}]},
     "add_labels": ["Finance"]},
    {"name": "Cleanup", "priority": 100, "filters": {"from_domain": ["junkshop.example"],
                                                    "exclude": {"from_addr": ["support@junkshop.example"]}},
     "add_labels": ["Cleanup"], "archive": True, "mark_read": True},
    {"name": "Notifications", "priority": 110, "filters": {"from_domain": ["social.example"]},
     "add_labels": ["Notifications"], "archive": True, "mark_read": True},
    {"name": "Promos", "priority": 120, "filters": {"category": ["promotions"], "has_list_unsubscribe": True},
     "add_labels": ["Promos"], "archive": True},
]


@pytest.fixture
def rule_set(con, all_labels):
    out = server.import_rules([rules.Rule(**r) for r in SAMPLE_RULES])
    assert len(out["added"]) == len(SAMPLE_RULES) and "warning" not in out


CASES = [
    # (from, subject, extra columns, extra labels, expected label, archived?)
    ("service@pay.example", "Receipt for your payment", {}, (), "Finance", False),
    ("service@pay.example", "Your account is limited", {"dmarc": "fail"}, (), "Review", True),  # spoof beats Finance
    ("x@sketchy.example", "Oferta", {"dmarc": "fail"}, (), "Suspicious", True),
    ("noreply@shop.example", "Your verification code is 99", {}, (), "Security/Codes", False),
    ("no-reply@accounts.example", "Account activity", {}, (), "Security", False),
    ("inmail@social.example", "Job opening", {}, (), "Jobs/Recruiters", False),   # before Notifications
    ("no-reply@us.ats.example", "Interview schedule", {}, (), "Jobs/Recruiters", False),
    ("updates@social.example", "You have 1 new message", {}, (), "Notifications", True),
    ("no-reply@cloud.example", "Billing Statement Available", {}, (), "Finance", False),
    ("deals@mail.junkshop.example", "Flash sale", {}, (), "Cleanup", True),
    ("news@store.example", "Holiday savings", {"list_unsubscribe": 1}, ("CATEGORY_PROMOTIONS",), "Promos", True),
]


@pytest.mark.parametrize("sender,subject,extra,more_labels,expected,archived", CASES)
def test_rule_set_classifies(con, add_msg, rule_set, sender, subject, extra, more_labels, expected, archived):
    add_msg("m", from_addr=sender, subject=subject, labels=("INBOX", "UNREAD", *more_labels), **extra)
    res = server.run_rules(since="all")
    assert res["messages_to_change"] == 1
    (change,) = res["changes"]
    assert [x for x in change["add"] if x != "IMPORTANT"] == [expected]
    assert ("INBOX" in change["remove"]) is archived


@pytest.mark.parametrize("sender,subject", [
    ("support@junkshop.example", "About your order"),           # Cleanup exception
    ("no-reply@cloud.example", "Runtime end of support"),       # same sender, not billing
    ("friend@elsewhere.example", "Lunch?"),                     # no rule
])
def test_rule_set_leaves_alone(con, add_msg, rule_set, sender, subject):
    add_msg("m", from_addr=sender, subject=subject)
    assert server.run_rules(since="all")["messages_to_change"] == 0


def test_rule_set_cleanup_respects_correspondents(con, add_msg, rule_set):
    add_msg("s", from_addr="me@mine.example", labels=("SENT",), to_addrs="seller@junkshop.example")
    add_msg("m", from_addr="seller@junkshop.example", subject="Re: pedido")
    assert server.run_rules(since="all")["messages_to_change"] == 0


# ---------------------------------------------------------------- export / import

def test_export_import_roundtrip(con, rule_set, tmp_path, monkeypatch):
    exported = server.export_rules()["rules"]
    assert [r["name"] for r in exported][:2] == ["Suspicious", "Review"]
    assert all("id" not in r for r in exported)
    for r in server.list_rules()["rules"]:
        server.delete_rule(r["id"])
    out = server.import_rules([rules.Rule(**r) for r in exported])
    assert len(out["added"]) == len(SAMPLE_RULES)
    assert server.export_rules()["rules"] == exported


def test_import_skips_or_replaces_existing(con, rule_set):
    changed = dict(SAMPLE_RULES[-1], priority=5)
    assert server.import_rules([rules.Rule(**changed)])["skipped_existing"] == ["Promos"]
    assert server.import_rules([rules.Rule(**changed)], replace_existing=True)["replaced"] == ["Promos"]
    assert server.list_rules()["rules"][0]["name"] == "Promos"


def test_import_saves_nothing_if_one_rule_is_invalid(con):
    good = rules.Rule(name="ok", filters=Filters(from_domain=["x.example"]), add_labels=["Promos"])
    bad = rules.Rule(name="bad", filters=Filters(subject_regex="("), archive=True)
    with pytest.raises(ValueError):
        server.import_rules([good, bad])
    assert server.list_rules()["rules"] == []


def test_import_warns_about_missing_labels(con):
    out = server.import_rules([rules.Rule(name="x", filters=Filters(from_domain=["x.example"]), add_labels=["Nope"])])
    assert out["added"] == ["x"] and "create_labels" in out["warning"]


# ---------------------------------------------------------------- presets and descriptions

def test_subject_preset_matches_like_the_pattern(con, add_msg):
    add_msg("c", subject="Your verification code is 1")
    add_msg("s", subject="Security alert")
    add_msg("p", subject="Use promo code X")
    assert ids_of(con, Filters(subject_preset="codes")) == {"c"}
    assert ids_of(con, Filters(subject_preset="security")) == {"s"}


def test_describe_rules_reads_like_a_sentence(con, rule_set):
    d = {r["name"]: r["description"] for r in server.describe_rules()["rules"]}
    assert d["Suspicious"] == (
        'If sender domain is "sketchy.example" (or a subdomain) AND FAILS sender authentication (possible spoofing): '
        'label it "Suspicious", mark it read, archive it. Later rules skip these messages. '
        "(never touches senders you have written to; never archives security notices or login codes)"
    )
    assert d["Security/Codes"].startswith("If subject looks like a login/verification code: label it")
    assert "leave it in the inbox" in d["Security/Codes"]
    assert '(sender is "inmail@social.example") OR (sender domain is "ats.example" (or a subdomain))' in d["Jobs/Recruiters"]
    assert 'EXCEPT when sender is "support@junkshop.example"' in d["Cleanup"]
    assert 'subject contains any of "billing", "invoice"' in d["Finance"]
    assert "Gmail category is promotions AND has an unsubscribe link" in d["Promos"]


def test_describe_recognises_a_preset_written_as_regex(con):
    f = Filters(subject_regex=rules.CODES_RE)
    assert rules.describe_filters(f) == "subject looks like a login/verification code"


def test_describe_flags_disabled_and_missing_labels(con):
    server.save_rule(rule(name="x", enabled=False, filters=Filters(from_domain=["a.example"]), add_labels=["Nope"]))
    text = server.describe_rules()["rules"][0]["description"]
    assert 'SKIPPED until these labels exist: "Nope"' in text and "DISABLED" in text


def test_describe_rules_with_counts(con, add_msg, rule_set):
    add_msg("m", from_addr="updates@social.example")
    add_msg("n", from_addr="updates@social.example", labels=("Label_100",))
    by_name = {r["name"]: r for r in server.describe_rules(with_counts=True)["rules"]}
    assert by_name["Notifications"]["matches_now"] == 2
    assert by_name["Promos"]["matches_now"] == 0
    assert "matches_now" not in server.describe_rules()["rules"][0]
