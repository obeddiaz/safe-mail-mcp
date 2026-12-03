import pytest

from safe_mail_mcp import gmail, rules, server
from safe_mail_mcp.query import Filters
from tests.fake_gmail import http_error


@pytest.fixture
def labels(con, fake):
    """Jobs, Jobs/Alerts, Empleo, Finance and Finanzas, in the index and in the fake mailbox."""
    extra = {"Label_10": "Jobs", "Label_11": "Jobs/Alerts", "Label_12": "Empleo", "Label_13": "Finance",
             "Label_14": "Finanzas", "Label_15": "Empleo/Ofertas"}
    for lid, name in extra.items():
        con.execute("INSERT INTO labels(account,id,name,type) VALUES('gmail',?,?,'user')", (lid, name))
        fake.label_names[lid] = name
    con.commit()


def names(con):
    return {r[0] for r in con.execute("SELECT name FROM labels")}


def save(name, **kw):
    server.save_rule(rules.Rule(name=name, **kw))


# ---------------------------------------------------------------- list_labels

def test_list_labels_counts_unread_and_inbox(con, add_msg, labels):
    add_msg("a", labels=("INBOX", "UNREAD", "Label_13"))
    add_msg("b", labels=("Label_13",))
    fin = next(x for x in server.list_labels()["labels"] if x["name"] == "Finance")
    assert (fin["count"], fin["unread"], fin["in_inbox"]) == (2, 1, 1)


# ---------------------------------------------------------------- rename

def test_rename_preview_changes_nothing(con, fake, labels):
    p = server.rename_label("Jobs", "Work")
    assert [(r["from"], r["to"]) for r in p["renames"]] == [("Jobs", "Work"), ("Jobs/Alerts", "Work/Alerts")]
    assert fake.calls == []


def test_rename_apply_and_undo_with_sublabels_and_rules(con, fake, labels):
    save("alerts", filters=Filters(any_of=[Filters(has_label="jobs/alerts"), Filters(from_domain=["x.example"])]),
         add_labels=["Jobs"], archive=True)
    p = server.rename_label("Jobs", "Work")
    assert p["rules_updated"] == ["alerts"]
    res = server.apply_action(p["plan_id"])
    assert fake.label_names["Label_10"] == "Work" and fake.label_names["Label_11"] == "Work/Alerts"
    assert {"Work", "Work/Alerts"} <= names(con) and "Jobs" not in names(con)
    r = rules.get(con, "alerts")
    assert r.add_labels == ["Work"] and r.filters.any_of[0].has_label == "Work/Alerts"

    server.undo_action(res["action_id"])
    assert fake.label_names["Label_10"] == "Jobs" and fake.label_names["Label_11"] == "Jobs/Alerts"
    r = rules.get(con, "alerts")
    assert r.add_labels == ["Jobs"] and r.filters.any_of[0].has_label == "Jobs/Alerts"


def test_rename_without_sublabels(con, fake, labels):
    p = server.rename_label("Jobs", "Work", include_sublabels=False)
    server.apply_action(p["plan_id"])
    assert fake.label_names["Label_11"] == "Jobs/Alerts"


def test_rename_refuses_existing_name_and_system_labels(con, labels):
    with pytest.raises(ValueError, match="already exists. To combine two labels use merge_labels"):
        server.rename_label("Finanzas", "finance")
    with pytest.raises(ValueError, match="system label"):
        server.rename_label("INBOX", "Bandeja")
    with pytest.raises(ValueError, match="empty parts"):
        server.rename_label("Jobs", "Work//x")


def test_rename_case_only_is_allowed(con, fake, labels):
    server.apply_action(server.rename_label("Finance", "FINANCE")["plan_id"])
    assert fake.label_names["Label_13"] == "FINANCE"


def test_rename_refuses_if_label_changed_since_preview(con, fake, labels):
    p = server.rename_label("Jobs", "Work")
    fake.label_names["Label_10"] = "Something else"
    with pytest.raises(ValueError, match="changed since the preview"):
        server.apply_action(p["plan_id"])
    assert ("labels.patch", "Label_10", "Work") not in fake.calls


def test_failed_rename_puts_back_the_ones_already_done(con, fake, labels, monkeypatch):
    real = gmail.rename_label

    def flaky(svc, lid, name):
        if lid == "Label_11" and name == "Work/Alerts":
            raise http_error(500, "boom")
        return real(svc, lid, name)

    monkeypatch.setattr(gmail, "rename_label", flaky)
    p = server.rename_label("Jobs", "Work")
    with pytest.raises(Exception):
        server.apply_action(p["plan_id"])
    assert fake.label_names["Label_10"] == "Jobs"


def test_undo_rename_refuses_if_renamed_again(con, fake, labels):
    res = server.apply_action(server.rename_label("Jobs", "Work")["plan_id"])
    fake.label_names["Label_10"] = "Career"
    with pytest.raises(ValueError, match="changed after the rename"):
        server.undo_action(res["action_id"])


# ---------------------------------------------------------------- merge

def test_merge_moves_messages_updates_rules_and_undoes(con, fake, add_msg, labels):
    add_msg("a", labels=("INBOX", "Label_14"))
    add_msg("b", labels=("Label_14", "Label_13"))   # already in both
    add_msg("c", labels=("INBOX",))
    save("fin", filters=Filters(from_domain=["bank.example"]), add_labels=["Finanzas"])
    p = server.merge_labels("Finanzas", "Finance")
    assert (p["messages"], p["rules_updated"]) == (2, ["fin"])
    assert fake.calls == []

    res = server.apply_action(p["plan_id"])
    assert fake.msgs["a"] == {"INBOX", "Label_13"} and fake.msgs["b"] == {"Label_13"}
    assert res["rules_updated"] == ["fin"] and rules.get(con, "fin").add_labels == ["Finance"]
    assert "Finanzas" in names(con)                 # the label is never deleted

    server.undo_action(res["action_id"])
    assert fake.msgs["a"] == {"INBOX", "Label_14"}
    assert fake.msgs["b"] == {"Label_14", "Label_13"}  # undo does not remove a label it never added
    assert rules.get(con, "fin").add_labels == ["Finanzas"]


def test_merge_mentions_sublabels_it_leaves_alone(con, add_msg, labels):
    add_msg("a", labels=("Label_12",))
    assert server.merge_labels("Empleo", "Jobs")["sublabels_not_included"] == ["Empleo/Ofertas"]


def test_merge_with_nothing_to_do(con, labels):
    assert server.merge_labels("Finanzas", "Finance")["count"] == 0


def test_merge_with_only_rules_to_update(con, fake, labels):
    save("fin", filters=Filters(from_domain=["bank.example"]), add_labels=["Finanzas"])
    p = server.merge_labels("Finanzas", "Finance")
    assert p["messages"] == 0
    server.apply_action(p["plan_id"])
    assert rules.get(con, "fin").add_labels == ["Finance"] and fake.calls == []


def test_merge_errors(con, labels):
    with pytest.raises(ValueError, match="same label"):
        server.merge_labels("Finance", "finance")
    with pytest.raises(ValueError, match="does not exist; create it with create_labels"):
        server.merge_labels("Finanzas", "Dinero")
    with pytest.raises(ValueError, match="system label"):
        server.merge_labels("Finanzas", "INBOX")


def test_spanish_migration_skips_missing_labels(con, labels):
    # The user's old Spanish labels are mostly gone already: missing ones give a clear error, not a crash.
    with pytest.raises(ValueError, match="'Códigos' does not exist"):
        server.merge_labels("Códigos", "Finance")
