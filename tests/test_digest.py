import time

import pytest

from safe_mail_mcp import gmail, server, store

NOW = int(time.time())
HOUR = 3600


@pytest.fixture
def digest_labels(con, fake):
    for lid, name in {"Label_20": "Jobs/Recruiters", "Label_21": "Finance", "Label_22": "Review",
                      "Label_23": "Security/Codes"}.items():
        con.execute("INSERT INTO labels(account,id,name,type) VALUES('gmail',?,?,'user')", (lid, name))
    con.commit()   # Security is Label_2 in conftest


def items(res, label):
    return next(s for s in res["labels"] if s["label"] == label).get("items", [])


def test_first_digest_covers_the_last_day(con, add_msg, digest_labels):
    add_msg("new", labels=("INBOX", "UNREAD", "Label_20"), date=NOW - 2 * HOUR, subject="Interview?",
            from_addr="rec@ats.example", from_name="Ana Recruiter", thread_id="t1")
    add_msg("old", labels=("Label_20",), date=NOW - 5 * 24 * HOUR)
    add_msg("other", labels=("INBOX", "Label_3"), date=NOW - HOUR)   # Promos: not in the digest
    res = server.digest()
    assert res["total_new"] == 1 and res["covers"].startswith("first digest")
    (line,) = items(res, "Jobs/Recruiters")
    assert line.startswith("● ") and "Ana Recruiter <rec@ats.example> | Interview? | https://mail.google.com/" in line
    assert line.endswith("/#all/t1")


def test_second_digest_shows_only_what_was_not_shown(con, add_msg, digest_labels):
    add_msg("a", labels=("Label_21",), date=NOW - HOUR)
    assert server.digest()["total_new"] == 1
    assert server.digest()["total_new"] == 0
    add_msg("b", labels=("Label_21",), date=NOW - 60)
    res = server.digest()
    assert res["total_new"] == 1 and "last check" in res["covers"]


def test_late_label_still_shows_up_once(con, fake, add_msg, digest_labels):
    add_msg("m", labels=("INBOX",), date=NOW - HOUR)
    assert server.digest()["total_new"] == 0          # not labelled yet
    store.set_labels(con, gmail.ACCOUNT, "m", {"INBOX", "Label_21"})   # e.g. rules applied later
    con.commit()
    assert server.digest()["total_new"] == 1
    assert server.digest()["total_new"] == 0


def test_second_digest_does_not_bring_back_a_month(con, add_msg, digest_labels):
    add_msg("week_old", labels=("Label_21",), date=NOW - 7 * 24 * HOUR)
    assert server.digest()["total_new"] == 0          # first run: last 24 h only
    assert server.digest()["total_new"] == 0          # and it stays out afterwards


def test_peek_does_not_mark_as_seen(con, add_msg, digest_labels):
    add_msg("a", labels=("Label_22",), date=NOW - HOUR)
    res = server.digest(advance=False)
    assert res["total_new"] == 1 and "peek" in res["covers"]
    assert server.digest()["total_new"] == 1


def test_fixed_window_ignores_what_was_shown(con, add_msg, digest_labels):
    add_msg("a", labels=("Label_22",), date=NOW - HOUR)
    server.digest()
    assert server.digest(since="24h", advance=False)["total_new"] == 1
    assert server.digest(since="7d", advance=False)["covers"] == "messages dated in the last 7d (peek: not marked as seen)"
    with pytest.raises(ValueError, match="since must be"):
        server.digest(since="yesterday")


def test_message_with_two_digest_labels_appears_once(con, add_msg, digest_labels):
    add_msg("m", labels=("Label_20", "Label_21"), date=NOW - HOUR)
    res = server.digest()
    assert res["total_new"] == 1 and len(items(res, "Jobs/Recruiters")) == 1 and items(res, "Finance") == []


def test_spam_trash_and_sublabels_are_left_out(con, add_msg, digest_labels):
    add_msg("s", labels=("SPAM", "Label_21"), date=NOW - HOUR)
    add_msg("t", labels=("TRASH", "Label_21"), date=NOW - HOUR)
    add_msg("c", labels=("Label_23",), date=NOW - HOUR)   # Security/Codes is not Security
    assert server.digest()["total_new"] == 0


def test_long_lists_are_cut_with_a_count(con, add_msg, digest_labels):
    for i in range(7):
        add_msg(f"m{i}", labels=("Label_21",), date=NOW - HOUR - i)
    res = server.digest(per_label=3)
    sec = next(s for s in res["labels"] if s["label"] == "Finance")
    assert (sec["new"], len(sec["items"]), sec["more"]) == (7, 3, 4)


def test_custom_labels_and_missing_ones(con, add_msg, digest_labels):
    add_msg("p", labels=("Label_3",), date=NOW - HOUR)
    res = server.digest(labels=["Promos", "Travel"])
    assert res["total_new"] == 1 and res["missing_labels"] == ["Travel"]


def test_digest_never_changes_gmail(con, fake, add_msg, digest_labels):
    add_msg("a", labels=("Label_21",), date=NOW - HOUR)
    server.digest()
    assert fake.calls == []
