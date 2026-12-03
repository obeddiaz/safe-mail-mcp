"""Read side for Outlook (M3): sender_stats, rules preview with folder semantics, digest.

Rows are Outlook-shaped (folders as labels, web links) and inserted directly; nothing reaches Microsoft."""

import time

import pytest

from safe_mail_mcp import providers, rules, server, store
from safe_mail_mcp.query import Filters

A = "outlook"
NOW = int(time.time())
LABELS = {"INBOX": "INBOX", "ARCHIVE": "ARCHIVE", "SENT": "SENT", "DRAFT": "DRAFT", "SPAM": "SPAM",
          "TRASH": "TRASH", "UNREAD": "UNREAD", "IMPORTANT": "IMPORTANT", "FOCUSED": "FOCUSED",
          "Folder:F-jobs": "Jobs/Recruiters", "Folder:F-sec": "Security", "Folder:F-promo": "Promos",
          "Folder:F-clean": "Cleanup", "Folder:F-fin": "Finance"}


@pytest.fixture
def box(con):
    for lid, name in LABELS.items():
        con.execute("INSERT INTO labels(account,id,name,type) VALUES(?,?,?,?)",
                    (A, lid, name, "system" if lid.isupper() else "user"))
    con.commit()
    return con


def msg(con, mid, from_addr="news@shop.example", labels=("INBOX", "UNREAD"), subject="Hello", date=NOW - 60, **extra):
    folder = next((x[len("Folder:"):] for x in labels if x.startswith("Folder:")), "F-" + labels[0].lower())
    row = dict(account=A, id=mid, thread_id="conv-" + mid, date=date, from_name="Shop", from_addr=from_addr,
               from_domain=from_addr.rsplit("@", 1)[-1], reply_to="", to_addrs="", subject=subject,
               labels="," + ",".join(labels) + ",", size=0, list_unsubscribe=0, list_id="", bulk=0,
               spf="pass", dkim="pass", dmarc="pass", folder_id=folder,
               web_link=f"https://outlook.live.com/owa/?ItemID=item-{mid}&exvsurl=1&viewmodel=ReadMessageItem")
    row.update(extra)
    store.upsert_message(con, row)
    con.commit()


def save(con, **kw):
    kw.setdefault("filters", Filters(from_domain=["shop.example"]))
    return rules.save(con, rules.Rule(**kw))


def changes(con, **kw):
    """{message id: (add, remove)} of a rules dry run on Outlook."""
    res = rules.run(con, since="all", account=A, **kw)
    return {i: (set(g["add"]), set(g["remove"])) for g in res["groups"] for i in g["ids"]}, res


# ---------------------------------------------------------------- sender_stats

def test_sender_stats_outlook_signals(box, add_msg):
    msg(box, "o1", list_unsubscribe=1, bulk=1, labels=("INBOX", "UNREAD", "FOCUSED"))
    msg(box, "o2", list_unsubscribe=1, subject="Second", date=NOW - 30)
    msg(box, "o3", from_addr="ceo@spoof.example", dmarc="fail")
    msg(box, "s1", from_addr="me@outlook.example", labels=("SENT",), to_addrs="news@shop.example,friend@pals.example")
    msg(box, "j1", labels=("SPAM",))                      # Junk stays out by default
    add_msg("g1", from_addr="news@shop.example")          # Gmail rows never count

    out = server.sender_stats(account=A)
    by = {g["domain"]: g for g in out["groups"]}
    shop = by["shop.example"]
    assert shop["count"] == 2 and shop["unread"] == 2 and shop["in_inbox"] == 2
    assert shop["pct_newsletter"] == 100 and shop["pct_bulk"] == 50
    assert shop["user_wrote_to_them"] == 1 and shop["focused"] == 1
    assert "gmail_category" not in shop
    assert shop["sample_subjects"] == ["Second", "Hello"]
    assert by["spoof.example"]["auth_fail"] == 1
    assert "outlook.example" not in by                     # sent mail is not a sender group

    senders = {g["sender"]: g for g in server.sender_stats(group_by="sender", account=A)["groups"]}
    assert senders["news@shop.example"]["user_wrote_to_them"] == 1
    gmail_out = server.sender_stats()["groups"][0]
    assert gmail_out["count"] == 1 and "gmail_category" in gmail_out and "focused" not in gmail_out


# ---------------------------------------------------------------- settle (one folder per message)

def test_settle_turns_labels_into_moves():
    p = providers.get(A)
    assert p.settle({"INBOX", "UNREAD"}, {"Folder:F-promo"}, set()) == ({"Folder:F-promo"}, {"INBOX"})
    assert p.settle({"Folder:F-jobs"}, {"Folder:F-promo"}, set()) == ({"Folder:F-promo"}, {"Folder:F-jobs"})
    assert p.settle({"INBOX", "UNREAD"}, set(), {"INBOX", "UNREAD"}) == ({"ARCHIVE"}, {"INBOX", "UNREAD"})
    assert p.settle({"Folder:F-jobs"}, set(), {"Folder:F-jobs"}) == ({"INBOX"}, {"Folder:F-jobs"})
    assert p.settle({"ARCHIVE"}, set(), {"INBOX"}) == (set(), set())           # already out of the inbox
    assert p.settle({"SENT"}, {"Folder:F-promo", "IMPORTANT"}, set()) == ({"IMPORTANT"}, set())
    assert p.settle({"Folder:F-promo"}, {"Folder:F-promo"}, set()) == (set(), set())
    assert providers.get("gmail").settle({"INBOX"}, {"Label_1"}, set()) == ({"Label_1"}, set())


# ---------------------------------------------------------------- rules preview

def test_adding_a_folder_moves_the_message(box):
    msg(box, "o1")
    msg(box, "o2", labels=("ARCHIVE",))
    msg(box, "o3", labels=("Folder:F-promo",))
    save(box, name="Promos", add_labels=["Promos"], mark_read=True)
    ch, res = changes(box)
    assert ch["o1"] == ({"Folder:F-promo"}, {"INBOX", "UNREAD"})
    assert ch["o2"] == ({"Folder:F-promo"}, {"ARCHIVE"})
    assert "o3" not in ch                                   # already there and read
    assert res["report"][0]["will_change"] == 2


def test_archive_and_remove_folder(box):
    msg(box, "o1")
    msg(box, "o2", from_addr="a@other.example", labels=("Folder:F-promo",))
    save(box, name="Archive shop", archive=True)
    save(box, name="Out of promos", filters=Filters(from_domain=["other.example"]), remove_labels=["Promos"])
    ch, _ = changes(box)
    assert ch["o1"] == ({"ARCHIVE"}, {"INBOX"})
    assert ch["o2"] == ({"INBOX"}, {"Folder:F-promo"})


def test_rule_with_two_folders_is_skipped_on_outlook_only(box, add_msg):
    msg(box, "o1")
    add_msg("g1")
    save(box, name="Two", add_labels=["Promos", "Cleanup"])
    ch, res = changes(box)
    assert ch == {}
    assert "one folder" in res["skipped_rules"][0]["reason"]
    gmail_res = rules.run(box, since="all", account="gmail")
    assert gmail_res["groups"] and not gmail_res["skipped_rules"]
    text = server.describe_rules(account=A)["rules"][0]["description"]
    assert "SKIPPED on Outlook" in text


def test_first_rule_that_picks_a_folder_decides(box):
    msg(box, "o1")
    save(box, name="A first", priority=10, add_labels=["Finance"], stop_processing=False)
    save(box, name="B later", priority=20, add_labels=["Promos"], mark_important=True)
    ch, _ = changes(box)
    assert ch["o1"] == ({"Folder:F-fin", "IMPORTANT"}, {"INBOX"})


def test_moving_out_of_the_inbox_keeps_security_mail(box):
    msg(box, "o1", subject="Your verification code is 123456")
    msg(box, "o2", subject="Weekly deals")
    save(box, name="Promos", add_labels=["Promos"])
    ch, res = changes(box)
    assert set(ch) == {"o2"} and res["report"][0]["skipped_security_subject"] == 1


def test_security_mail_can_move_to_the_security_folder(box):
    msg(box, "o1", subject="New sign-in to your account")
    save(box, name="Sec", filters=Filters(subject_preset="security"), add_labels=["Security"])
    ch, _ = changes(box)
    assert ch["o1"] == ({"Folder:F-sec"}, {"INBOX"})
    assert "never archives" not in rules.describe(box, rules.get(box, "Sec"), A)


def test_cleanup_never_touches_people_you_wrote_to(box):
    msg(box, "o1", from_addr="friend@pals.example")
    msg(box, "s1", from_addr="me@outlook.example", labels=("SENT",), to_addrs="friend@pals.example")
    save(box, name="Clean", filters=Filters(from_domain=["pals.example"]), add_labels=["Cleanup"])
    ch, res = changes(box)
    assert ch == {} and res["report"][0]["skipped_wrote_to_sender"] == 1


def test_sent_drafts_and_gmail_scoped_rules_are_left_alone(box):
    msg(box, "s1", labels=("SENT",))
    msg(box, "d1", labels=("DRAFT",))
    msg(box, "o1")
    save(box, name="Gmail only", add_labels=["Promos"], accounts=["gmail"])
    ch, res = changes(box)
    assert ch == {} and res["report"] == []


def test_run_rules_tool_makes_a_preview_plan_that_cannot_apply_yet(box, monkeypatch):
    monkeypatch.setattr(providers.OutlookProvider, "client", lambda self: object())
    msg(box, "o1")
    save(box, name="Promos", add_labels=["Promos"])
    out = server.run_rules(since="all", account=A)
    assert out["messages_to_change"] == 1 and "preview_only" in out
    assert out["changes"] == [{"count": 1, "add": ["Promos"], "remove": ["INBOX"]}]
    with pytest.raises(ValueError, match="M4"):
        server.apply_action(out["plan_id"])
    assert store.get_labels_of(box, A, ["o1"])["o1"] == {"INBOX", "UNREAD"}
    assert server.list_actions(account=A)["actions"] == []


def test_describe_rules_speaks_in_folders_for_outlook(box):
    save(box, name="Promos", add_labels=["Promos"], mark_read=True)
    save(box, name="Arch", filters=Filters(from_domain=["x.example"]), archive=True)
    by = {r["name"]: r["description"] for r in server.describe_rules(account=A)["rules"]}
    assert 'move it to folder "Promos"' in by["Promos"] and "leave it in the inbox" not in by["Promos"]
    assert "move it to Archive" in by["Arch"]
    gmail_by = {r["name"]: r["description"] for r in server.describe_rules()["rules"]}
    assert 'label it "Promos"' in gmail_by["Promos"] and "leave it in the inbox" in gmail_by["Promos"]


def test_preview_action_groups_moves_per_message(box):
    msg(box, "o1")
    msg(box, "o2", labels=("Folder:F-jobs",))
    msg(box, "o3", labels=("Folder:F-promo",))
    out = server.preview_action(Filters(from_domain=["shop.example"]), add_labels=["Promos"], account=A)
    assert out["count"] == 3 and out["will_change"] == 2 and out["already_done_or_not_movable"] == 1
    assert {(tuple(c["add"]), tuple(c["remove"])) for c in out["changes"]} == {
        (("Promos",), ("INBOX",)), (("Promos",), ("Jobs/Recruiters",))}
    assert out["sample"][0]["url"].startswith("https://outlook.live.com/")
    with pytest.raises(ValueError, match="one folder"):
        server.preview_action(Filters(from_domain=["shop.example"]), add_labels=["Promos", "Cleanup"], account=A)


# ---------------------------------------------------------------- digest

def test_outlook_digest_uses_folders_and_web_links(box):
    msg(box, "o1", labels=("Folder:F-jobs", "UNREAD"), subject="Role at a startup")
    msg(box, "o2", labels=("Folder:F-sec",), subject="New sign-in")
    msg(box, "o3", labels=("Folder:F-sec", "SPAM"))
    out = server.digest(account=A)
    sections = {s["label"]: s for s in out["labels"]}
    assert sections["Jobs/Recruiters"]["new"] == 1 and sections["Security"]["new"] == 1
    line = sections["Jobs/Recruiters"]["items"][0]
    assert line.startswith("● ") and "https://outlook.live.com/owa/?ItemID=item-o1" in line
    assert out["missing_labels"] == ["Review"]
    assert server.digest(account=A)["total_new"] == 0      # shown once
    assert store.get_state(box, "outlook.digest.last_check") and store.get_state(box, "digest.last_check") is None


def test_digest_all_accounts_keeps_each_ones_state(box, add_msg):
    msg(box, "o1", labels=("Folder:F-jobs",))
    add_msg("g1", labels=("INBOX", "Label_2"), date=NOW - 60)   # Gmail "Security"
    peek = server.digest(account="all", advance=False)
    assert peek["total_new"] == 2 and set(peek["accounts"]) == {"gmail", "outlook"}
    gmail_sec = next(x for x in peek["accounts"]["gmail"]["labels"] if x["label"] == "Security")
    assert "mail.google.com" in gmail_sec["items"][0]

    server.digest(account="gmail")                                  # Gmail checked on its own
    both = server.digest(account="all")
    assert both["accounts"]["gmail"]["total_new"] == 0 and both["accounts"]["outlook"]["total_new"] == 1
    assert server.digest(account="all")["total_new"] == 0


def test_digest_all_skips_accounts_never_synced(con, add_msg):
    add_msg("g1", labels=("INBOX", "Label_2"), date=NOW - 60)
    out = server.digest(account="all", advance=False)
    assert set(out["accounts"]) == {"gmail"} and out["not_synced"] == ["outlook"]


def test_digest_sync_trouble_in_one_account_does_not_stop_the_digest(box, monkeypatch):
    from safe_mail_mcp.errors import AuthRequired
    msg(box, "o1", labels=("Folder:F-jobs",))
    store.set_state(box, "outlook.full_done", "1")

    def no_token(self):
        raise AuthRequired("sign in again: safe-mail-mcp auth outlook")
    monkeypatch.setattr(providers.OutlookProvider, "client", no_token)
    out = server.digest(account=A, sync=True, advance=False)
    assert "could not sync Outlook" in out["sync"] and out["total_new"] == 1
