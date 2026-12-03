"""The provider layer: a second (fake) account shares the index, plans, undo, rules and digest
without leaking into Gmail, and Gmail keeps its old state keys."""

import time

import anyio
import pytest

from safe_mail_mcp import cli, gmail, providers, rules, server, store
from safe_mail_mcp.query import Filters

NOW = int(time.time())


class OtherProvider(providers.Provider):
    """A second mailbox kept in memory: records changes instead of calling an API."""

    account = "other"
    display = "Other"
    user_label_prefix = "Cat:"
    allowed_system_labels = frozenset({"INBOX", "UNREAD", "IMPORTANT"})

    def __init__(self):
        self.calls: list[tuple] = []

    def client(self):
        return self

    def full_sync_done(self, con):
        return False

    def status(self, con):
        n = con.execute("SELECT COUNT(*) FROM messages WHERE account=?", (self.account,)).fetchone()[0]
        return {"indexed": n}

    def sync(self, client, con, max_fetch, progress=None):
        self.calls.append(("sync",))
        return {"mode": "other"}

    def modify(self, client, ids, add, remove):
        self.calls.append(("modify", sorted(ids), list(add), list(remove)))

    def link(self, con, thread_id, labels):
        return f"https://other.example/{thread_id}"


@pytest.fixture
def other(con, monkeypatch):
    p = OtherProvider()
    monkeypatch.setitem(providers.PROVIDERS, "other", p)
    for lid, name in {"INBOX": "INBOX", "UNREAD": "UNREAD", "SENT": "SENT",
                      "Cat:Promos": "Promos", "Cat:Finance": "Finance"}.items():
        con.execute("INSERT INTO labels(account,id,name,type) VALUES('other',?,?,?)",
                    (lid, name, "system" if lid.isupper() else "user"))
    con.commit()
    return p


def other_msg(con, mid, from_addr="news@shop.example", labels=("INBOX", "UNREAD"), date=NOW - 60, **extra):
    row = dict(account="other", id=mid, thread_id="t" + mid, date=date, from_name="", from_addr=from_addr,
               from_domain=from_addr.rsplit("@", 1)[-1], reply_to="", to_addrs="", subject="Hello",
               labels="," + ",".join(labels) + ",", size=1, list_unsubscribe=0, list_id="", bulk=0,
               spf="pass", dkim="pass", dmarc="pass")
    row.update(extra)
    store.upsert_message(con, row)
    con.commit()


def labels_of(con, account, mid):
    return store.get_labels_of(con, account, [mid])[mid]


# ---------------------------------------------------------------- registry and keys

def test_unknown_account_is_a_readable_error(con):
    with pytest.raises(ValueError, match="Unknown account 'nope'; use one of: gmail"):
        server.search(account="nope")


def test_state_keys_keep_gmail_names_and_prefix_other_accounts():
    assert providers.account_key("gmail", "rules.cursor") == "rules.cursor"
    assert providers.account_key("outlook", "digest.last_check") == "outlook.digest.last_check"


def test_tools_take_an_account_that_defaults_to_gmail():
    tools = {t.name: t for t in anyio.run(server.build_server().list_tools)}
    for name in ("search", "sender_stats", "preview_action", "run_rules", "list_labels", "digest",
                 "rename_label", "merge_labels", "describe_rules", "list_rules", "create_labels"):
        prop = tools[name].input_schema["properties"]["account"]
        assert prop.get("default") == "gmail", name
    assert "account" in tools["index_status"].input_schema["properties"]
    assert "account" not in tools["apply_action"].input_schema["properties"]  # comes from the plan


# ---------------------------------------------------------------- isolation

def test_other_account_rows_never_reach_gmail_tools(con, fake, add_msg, other):
    add_msg("g1", from_addr="a@gmail-side.example")
    other_msg(con, "o1", from_addr="b@other-side.example")
    assert [r["id"] for r in server.search()["results"]] == ["g1"]
    assert [r["id"] for r in server.search(account="other")["results"]] == ["o1"]
    assert {g["domain"] for g in server.sender_stats()["groups"]} == {"gmail-side.example"}
    status = server.index_status()
    assert status["gmail"]["indexed"] == 1 and status["other"] == {"indexed": 1}
    assert server.index_status(account="gmail").keys() == {"gmail"}


def test_links_come_from_the_messages_provider(con, fake, add_msg, other):
    other_msg(con, "o1")
    assert server.search(account="other")["results"][0]["url"] == "https://other.example/to1"


def test_labels_resolve_in_their_own_account(con, fake, add_msg, other):
    # Gmail's "Promos" is Label_3; the other account's is Cat:Promos.
    other_msg(con, "o1")
    plan = server.preview_action(Filters(ids=["o1"]), add_labels=["Promos"], account="other")
    assert plan["will_add"] == ["Promos"]
    row = con.execute("SELECT account, groups FROM plans WHERE id=?", (plan["plan_id"],)).fetchone()
    assert row["account"] == "other" and "Cat:Promos" in row["groups"]


# ---------------------------------------------------------------- plans and undo per account

def test_apply_and_undo_use_the_plans_account(con, fake, add_msg, other):
    add_msg("same-id")               # a Gmail message with the same id must not be touched
    other_msg(con, "same-id")
    plan = server.preview_action(Filters(ids=["same-id"]), add_labels=["Finance"], archive=True, account="other")
    res = server.apply_action(plan["plan_id"])
    assert res["messages_changed"] == 1
    assert other.calls == [("modify", ["same-id"], ["Cat:Finance"], ["INBOX"])]
    assert fake.calls == []
    assert labels_of(con, "other", "same-id") == {"UNREAD", "Cat:Finance"}
    assert labels_of(con, "gmail", "same-id") == {"INBOX", "UNREAD"}
    assert server.list_actions(account="other")["actions"][0]["added"] == {"Finance": 1}
    assert server.list_actions(account="gmail")["actions"] == []

    server.undo_action(res["action_id"])
    assert labels_of(con, "other", "same-id") == {"INBOX", "UNREAD"}
    assert fake.calls == []


def test_other_accounts_refuse_system_labels_they_do_not_allow(con, other):
    other_msg(con, "o1")
    with pytest.raises(ValueError, match="sistema"):
        server.preview_action(Filters(ids=["o1"]), add_labels=["SENT"], account="other")


def test_category_filter_is_gmail_only(con, other):
    with pytest.raises(ValueError, match="Other has no inbox categories"):
        server.search(Filters(category=["promotions"]), account="other")


def test_user_label_prefix_comes_from_the_provider(con, other):
    other_msg(con, "plain")
    other_msg(con, "tagged", labels=("INBOX", "Cat:Promos"))
    ids = lambda f: {r["id"] for r in server.search(f, account="other")["results"]}
    assert ids(Filters(no_user_labels=True)) == {"plain"}
    assert ids(Filters(no_user_labels=False)) == {"tagged"}


# ---------------------------------------------------------------- shared rules

def promos_rule(**kw):
    return rules.Rule(name="Promos", filters=Filters(from_domain=["shop.example"]), add_labels=["Promos"], **kw)


def test_a_shared_rule_runs_on_each_account_with_its_labels(con, fake, add_msg, other):
    server.save_rule(promos_rule())
    add_msg("g1")
    other_msg(con, "o1")
    g = server.run_rules(since="all")
    o = server.run_rules(since="all", account="other")
    assert g["messages_to_change"] == 1 and o["messages_to_change"] == 1
    assert store.loads(con.execute("SELECT groups FROM plans WHERE id=?", (o["plan_id"],)).fetchone()[0]) == \
        [{"ids": ["o1"], "add": ["Cat:Promos"], "remove": []}]

    server.apply_action(o["plan_id"])
    assert store.get_state(con, "other.rules.cursor") is not None
    assert store.get_state(con, "rules.cursor") is None    # Gmail's cursor is its own


def test_a_rule_limited_to_one_account_is_left_out_elsewhere(con, fake, add_msg, other):
    server.save_rule(promos_rule(accounts=["other"]))
    add_msg("g1")
    other_msg(con, "o1")
    assert server.run_rules(since="all")["messages_to_change"] == 0
    assert server.run_rules(since="all", account="other")["messages_to_change"] == 1
    assert "does not run on gmail" in server.describe_rules()["rules"][0]["description"]
    assert server.export_filters_xml()["rules"] == []      # never a Gmail filter


def test_a_gmail_only_condition_skips_the_rule_on_other_accounts(con, fake, other):
    server.save_rule(rules.Rule(name="Social", filters=Filters(category=["social"]), add_labels=["Promos"]))
    out = server.run_rules(since="all", account="other")
    assert out["skipped_rules"] == [{"rule": "Social", "reason": "Other cannot evaluate: category (Gmail inbox categories)"}]


def test_rule_accounts_are_validated(con, other):
    with pytest.raises(ValueError, match="accounts is empty"):
        server.save_rule(promos_rule(accounts=[]))
    with pytest.raises(ValueError, match="Unknown account"):
        server.save_rule(promos_rule(accounts=["nope"]))


def test_missing_labels_warning_names_the_account(con, other):
    out = server.save_rule(rules.Rule(name="Jobs", filters=Filters(from_domain=["x.example"]), add_labels=["Jobs"]))
    assert out["warning"] == ("Labels ['Jobs'] do not exist yet; Labels ['Jobs'] do not exist yet in other; "
                              "the rule is skipped until you create them with create_labels.")


def test_renames_only_touch_rules_that_run_on_that_account(con, other):
    server.save_rule(promos_rule(accounts=["other"]))
    assert rules.rename_label_refs(con, {"Promos": "Deals"}, account="gmail") == []
    assert rules.rename_label_refs(con, {"Promos": "Deals"}, account="other") == ["Promos"]


# ---------------------------------------------------------------- digest per account

def test_digest_state_and_seen_are_per_account(con, fake, add_msg, other):
    con.execute("INSERT INTO labels(account,id,name,type) VALUES('gmail','Label_21','Finance','user')")
    con.commit()
    add_msg("g1", labels=("Label_21",), date=NOW - 60)
    other_msg(con, "o1", labels=("Cat:Finance",))
    assert server.digest(labels=["Finance"])["total_new"] == 1
    out = server.digest(labels=["Finance"], account="other")
    assert out["total_new"] == 1 and out["labels"][0]["items"][0].endswith("https://other.example/to1")
    assert store.get_state(con, "digest.last_check") and store.get_state(con, "other.digest.last_check")
    assert {tuple(r) for r in con.execute("SELECT account, id FROM digest_seen")} == {("gmail", "g1"), ("other", "o1")}


# ---------------------------------------------------------------- sync loop

def test_sync_loop_keeps_going_when_one_account_fails(con, other, monkeypatch, capsys):
    class Broken(OtherProvider):
        account = "broken"

        def sync(self, client, con, max_fetch, progress=None):
            raise RuntimeError("network down")

    monkeypatch.setitem(providers.PROVIDERS, "broken", Broken())
    monkeypatch.setattr(gmail, "sync", lambda svc, con, **kw: {"mode": "incremental"})
    monkeypatch.setattr(gmail, "service", lambda interactive=False: None)

    class Stop(Exception):
        pass

    def stop(_):
        raise Stop
    monkeypatch.setattr(cli.time, "sleep", stop)
    with pytest.raises(Stop):
        cli._sync_loop(1)
    log = capsys.readouterr().out
    assert "[gmail] sync ok" in log and "[other] sync ok" in log and "[broken] ERROR: RuntimeError: network down" in log
