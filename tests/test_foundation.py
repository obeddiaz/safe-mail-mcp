import anyio
import pytest
from mcp.server.mcpserver.exceptions import ToolError, UnexpectedToolError

from safe_mail_mcp import gmail, server, store
from tests.fake_gmail import http_error


def call(name, args):
    s = server.build_server()
    return anyio.run(s.call_tool, name, args)


def labels_in_index(con, mid):
    return store.get_labels_of(con, gmail.ACCOUNT, [mid])[mid]


# ---------------------------------------------------------------- isolation

def test_tests_never_use_real_data_dir(con):
    from safe_mail_mcp import config
    assert ".config/email-mcp" not in str(config.DB_PATH)


# ---------------------------------------------------------------- errors reach the client

def test_missing_label_error_is_readable(con, fake):
    with pytest.raises(ToolError) as e:
        call("preview_action", {"filters": {"from_domain": ["x.com"]}, "add_labels": ["Nope"]})
    assert not isinstance(e.value, UnexpectedToolError)
    assert "Label 'Nope' does not exist; create it with create_labels" in str(e.value)


def test_gmail_http_error_is_readable(con, fake, add_msg):
    add_msg("m1")
    plan = server.preview_action(server.Filters(ids=["m1"]), archive=True)
    fake.fail_with = http_error(403, "Insufficient Permission")
    with pytest.raises(ToolError) as e:
        call("apply_action", {"plan_id": plan["plan_id"]})
    assert not isinstance(e.value, UnexpectedToolError)
    assert "Gmail API error 403: Insufficient Permission" in str(e.value)


def test_real_bugs_stay_generic(con, monkeypatch):
    def boom():
        raise KeyError("internal detail")
    monkeypatch.setattr(server, "index_status", boom)
    monkeypatch.setattr(server, "READ_TOOLS", [(boom, server._RO)])
    s = server.build_server(allow_write=False)
    with pytest.raises(UnexpectedToolError) as e:
        anyio.run(s.call_tool, "boom", {})
    assert "internal detail" not in str(e.value)


def test_wrapper_keeps_tool_schema():
    s = server.build_server()
    tools = {t.name: t for t in anyio.run(s.list_tools)}
    props = tools["preview_action"].input_schema["properties"]
    assert {"filters", "add_labels", "archive", "mark_read"} <= set(props)


# ---------------------------------------------------------------- preview → apply → undo

def test_preview_apply_undo_roundtrip(con, fake, add_msg):
    add_msg("m1")
    add_msg("m2", labels=("UNREAD",))           # already archived
    add_msg("m3", from_addr="friend@other.example")

    plan = server.preview_action(server.Filters(from_domain=["shop.example"]),
                                 add_labels=["Cleanup"], archive=True, description="test")
    assert plan["count"] == 2
    assert fake.calls == []                      # preview never touches Gmail

    res = server.apply_action(plan["plan_id"])
    assert res["messages_changed"] == 2
    assert fake.msgs["m1"] == {"UNREAD", "Label_1"}
    assert fake.msgs["m2"] == {"UNREAD", "Label_1"}
    assert fake.msgs["m3"] == {"INBOX", "UNREAD"}
    assert labels_in_index(con, "m1") == {"UNREAD", "Label_1"}

    server.undo_action(res["action_id"])
    assert fake.msgs["m1"] == {"INBOX", "UNREAD"}
    assert fake.msgs["m2"] == {"UNREAD"}         # undo does not invent an INBOX it never removed
    assert labels_in_index(con, "m2") == {"UNREAD"}


def test_apply_twice_is_refused(con, fake, add_msg):
    add_msg("m1")
    plan = server.preview_action(server.Filters(ids=["m1"]), mark_read=True)
    server.apply_action(plan["plan_id"])
    with pytest.raises(ValueError):
        server.apply_action(plan["plan_id"])


# ---------------------------------------------------------------- grouped plans

def test_grouped_plan_gives_each_message_its_own_changes(con, fake, add_msg):
    add_msg("a")
    add_msg("b")
    pid = server._create_plan(con, "grouped", [
        {"ids": ["a"], "add": ["Label_2"], "remove": []},
        {"ids": ["b"], "add": ["Label_1"], "remove": ["INBOX", "UNREAD"]},
    ])
    res = server.apply_action(pid)
    assert fake.msgs["a"] == {"INBOX", "UNREAD", "Label_2"}
    assert fake.msgs["b"] == {"Label_1"}
    server.undo_action(res["action_id"])
    assert fake.msgs["a"] == fake.msgs["b"] == {"INBOX", "UNREAD"}


def test_grouped_plan_rejects_message_in_two_groups(con):
    with pytest.raises(ValueError, match="more than one group"):
        server._create_plan(con, "bad", [
            {"ids": ["a"], "add": ["Label_1"], "remove": []},
            {"ids": ["a"], "add": ["Label_2"], "remove": []},
        ])


def test_legacy_plan_rows_still_apply(con, fake, add_msg):
    add_msg("m1")
    con.execute(
        "INSERT INTO plans(id,created,account,description,ids,add_labels,remove_labels) VALUES(?,?,?,?,?,?,?)",
        ("legacy01", int(__import__("time").time()), gmail.ACCOUNT, "old", '["m1"]', '["Label_3"]', '["INBOX"]'),
    )
    con.commit()
    server.apply_action("legacy01")
    assert fake.msgs["m1"] == {"UNREAD", "Label_3"}


def test_migration_adds_columns_to_old_database(tmp_path, monkeypatch):
    import sqlite3

    from safe_mail_mcp import config
    db = tmp_path / "old.sqlite3"
    old = sqlite3.connect(db)
    old.execute("""CREATE TABLE plans(id TEXT PRIMARY KEY, created INTEGER, account TEXT, description TEXT,
                   ids TEXT, add_labels TEXT, remove_labels TEXT, applied INTEGER DEFAULT 0)""")
    old.execute("INSERT INTO plans(id) VALUES('p1')")
    old.commit()
    old.close()
    monkeypatch.setattr(config, "CONFIG_DIR", tmp_path)
    monkeypatch.setattr(config, "DB_PATH", db)
    c = store.connect()
    row = c.execute("SELECT kind, groups FROM plans WHERE id='p1'").fetchone()
    assert (row["kind"], row["groups"]) == ("labels", None)
    store.connect().close()  # running the migration twice is harmless
