import os
import tempfile

# Point the data directory at a throwaway folder BEFORE the package is imported,
# so no test can ever open the real index or Gmail token in ~/.config/email-mcp.
os.environ["EMAIL_MCP_HOME"] = tempfile.mkdtemp(prefix="safe-mail-mcp-test-")

import pytest  # noqa: E402

from safe_mail_mcp import config, gmail, server, store  # noqa: E402
from tests.fake_gmail import FakeGmail  # noqa: E402

USER_LABELS = {"Label_1": "Cleanup", "Label_2": "Security", "Label_3": "Promos"}


@pytest.fixture
def con(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", tmp_path / "index.sqlite3")
    c = store.connect()
    for lid, name in {**{k: k for k in ("INBOX", "UNREAD", "IMPORTANT", "SENT")}, **USER_LABELS}.items():
        c.execute("INSERT INTO labels(account,id,name,type) VALUES(?,?,?,?)",
                  (gmail.ACCOUNT, lid, name, "system" if lid.isupper() else "user"))
    c.commit()
    yield c
    c.close()


@pytest.fixture
def fake(con, monkeypatch):
    g = FakeGmail(USER_LABELS)
    monkeypatch.setattr(server, "_svc", lambda: g)
    monkeypatch.setattr(gmail, "service", lambda interactive=False: g)
    return g


@pytest.fixture
def add_msg(con, fake):
    """Inserts a message into both the local index and the fake mailbox."""
    def _add(mid, from_addr="news@shop.example", labels=("INBOX", "UNREAD"), subject="Hello", date=1_700_000_000, **extra):
        row = dict(
            account=gmail.ACCOUNT, id=mid, thread_id="t" + mid, date=date, from_name="",
            from_addr=from_addr, from_domain=from_addr.rsplit("@", 1)[-1], reply_to="", to_addrs="",
            subject=subject, labels="," + ",".join(labels) + ",", size=1000, list_unsubscribe=0,
            list_id="", bulk=0, spf="pass", dkim="pass", dmarc="pass",
        )
        row.update(extra)
        store.upsert_message(con, row)
        con.commit()
        fake.msgs[mid] = set(labels)
    return _add
