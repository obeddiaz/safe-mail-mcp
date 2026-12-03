import pytest

from safe_mail_mcp import gmail, server, store
from safe_mail_mcp.query import Filters


@pytest.fixture(autouse=True)
def no_env(monkeypatch):
    monkeypatch.delenv("EMAIL_MCP_GMAIL_ACCOUNT", raising=False)


def test_search_results_have_thread_id_and_link(con, add_msg):
    add_msg("m1", thread_id="18c2f0a1b2c3d4e5")
    (r,) = server.search()["results"]
    assert r["thread_id"] == "18c2f0a1b2c3d4e5"
    assert r["url"] == "https://mail.google.com/mail/u/0/#all/18c2f0a1b2c3d4e5"


def test_link_uses_the_mailbox_address_once_known(con, add_msg):
    store.set_state(con, "gmail.address", "me@example.com")
    add_msg("m1", thread_id="abc")
    assert server.search()["results"][0]["url"] == "https://mail.google.com/mail/u/me@example.com/#all/abc"


def test_env_overrides_the_account(con, add_msg, monkeypatch):
    store.set_state(con, "gmail.address", "me@example.com")
    monkeypatch.setenv("EMAIL_MCP_GMAIL_ACCOUNT", "1")
    add_msg("m1", thread_id="abc")
    assert server.search()["results"][0]["url"].startswith("https://mail.google.com/mail/u/1/#all/")


def test_spam_and_trash_links_open_their_folder(con, add_msg):
    add_msg("s", thread_id="ts", labels=("SPAM",))
    add_msg("t", thread_id="tt", labels=("TRASH",))
    assert server.search(Filters(in_spam=True))["results"][0]["url"].endswith("/#spam/ts")
    assert server.search(Filters(in_trash=True))["results"][0]["url"].endswith("/#trash/tt")


def test_message_without_thread_id_links_by_message_id(con, add_msg):
    add_msg("m1", thread_id=None)
    r = server.search()["results"][0]
    assert r["thread_id"] == "m1" and r["url"].endswith("/#all/m1")


def test_previews_samples_have_links_too(con, add_msg):
    add_msg("m1", thread_id="abc")
    s = server.preview_action(Filters(ids=["m1"]), archive=True)["sample"][0]
    assert s["url"].endswith("/#all/abc")


def test_sync_learns_the_mailbox_address(con, fake, monkeypatch):
    monkeypatch.setattr(gmail.time, "sleep", lambda s: None)
    gmail.sync(fake, con)
    assert store.get_state(con, "gmail.address") == "me@example.com"
