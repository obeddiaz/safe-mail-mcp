"""Outlook sign-in (MSAL) and the Graph client, with MSAL and HTTP replaced by fakes.

Nothing here reaches Microsoft: the MSAL app is a stand-in and HTTP goes to FakeSession."""

import json
import stat

import pytest

from safe_mail_mcp import config, graph, outlook_auth, outlook_check
from safe_mail_mcp.errors import AuthRequired


# ---------------------------------------------------------------- MSAL stand-in

class FakeApp:
    """Records how it was built; behaves as configured by the test through class attributes."""
    accounts: list = []
    silent_result: dict | None = None
    device_result: dict = {}
    built: list = []

    def __init__(self, client_id, authority=None, token_cache=None):
        self.cache = token_cache
        FakeApp.built.append({"client_id": client_id, "authority": authority})

    def initiate_device_flow(self, scopes):
        FakeApp.flow_scopes = scopes
        return {"user_code": "ABCD-1234", "message": "To sign in, open https://microsoft.com/devicelogin and enter ABCD-1234"}

    def acquire_token_by_device_flow(self, flow):
        if "access_token" in FakeApp.device_result:
            self.cache.add({"client_id": "c", "scope": ["User.Read"], "token_endpoint": "https://login.example/t",
                            "response": {"access_token": "a", "refresh_token": "r", "expires_in": 3600,
                                         "token_type": "Bearer", "scope": "User.Read"}})
        return FakeApp.device_result

    def get_accounts(self):
        return FakeApp.accounts

    def acquire_token_silent(self, scopes, account):
        FakeApp.silent_scopes = scopes
        if FakeApp.silent_result and "access_token" in FakeApp.silent_result:
            self.cache.has_state_changed = True   # a refresh rotates the refresh token
        return FakeApp.silent_result


@pytest.fixture
def msal_app(tmp_path, monkeypatch):
    monkeypatch.setattr(config, "OUTLOOK_TOKEN_CACHE", tmp_path / "outlook_token_cache.json")
    monkeypatch.setenv("OUTLOOK_CLIENT_ID", "00000000-0000-0000-0000-000000000000")
    monkeypatch.setattr(outlook_auth.msal, "PublicClientApplication", FakeApp)
    FakeApp.accounts, FakeApp.silent_result, FakeApp.device_result, FakeApp.built = [], None, {}, []
    return FakeApp


def test_reserved_scopes_are_left_to_msal_and_mail_scopes_are_asked():
    assert set(config.OUTLOOK_SCOPES) == {"User.Read", "Mail.ReadWrite", "MailboxSettings.ReadWrite"}
    assert not {"offline_access", "openid", "profile"} & set(config.OUTLOOK_SCOPES)


def test_device_code_sign_in_prints_the_code_and_saves_the_cache_0600(msal_app, capsys):
    msal_app.device_result = {"access_token": "t", "scope": "User.Read Mail.ReadWrite",
                              "id_token_claims": {"preferred_username": "someone@outlook.example"}}
    info = outlook_auth.authorize()
    assert "ABCD-1234" in capsys.readouterr().err
    assert msal_app.flow_scopes == config.OUTLOOK_SCOPES
    assert msal_app.built[0]["authority"] == "https://login.microsoftonline.com/consumers"
    assert info["username"] == "someone@outlook.example"
    assert info["refresh_token"] is True   # even though "offline_access" is not in the returned scopes
    mode = stat.S_IMODE(config.OUTLOOK_TOKEN_CACHE.stat().st_mode)
    assert mode == 0o600
    assert not config.OUTLOOK_TOKEN_CACHE.with_name("outlook_token_cache.json.tmp").exists()


def test_failed_sign_in_saves_nothing(msal_app):
    msal_app.device_result = {"error": "expired_token", "error_description": "The code expired."}
    with pytest.raises(AuthRequired, match="The code expired"):
        outlook_auth.authorize()
    assert not config.OUTLOOK_TOKEN_CACHE.exists()


def test_missing_client_id_is_explained(msal_app, monkeypatch):
    monkeypatch.delenv("OUTLOOK_CLIENT_ID")
    config.OUTLOOK_TOKEN_CACHE.write_text("{}")
    with pytest.raises(AuthRequired, match="OUTLOOK_CLIENT_ID is not set"):
        outlook_auth.access_token()


def test_no_cache_asks_to_sign_in(msal_app):
    with pytest.raises(AuthRequired, match="safe-mail-mcp auth outlook"):
        outlook_auth.access_token()


def test_silent_refresh_returns_a_token_and_keeps_the_rotated_cache(msal_app):
    config.OUTLOOK_TOKEN_CACHE.write_text("{}")
    msal_app.accounts = [{"username": "x"}]
    msal_app.silent_result = {"access_token": "fresh"}
    assert outlook_auth.access_token() == "fresh"
    assert msal_app.silent_scopes == config.OUTLOOK_SCOPES
    assert stat.S_IMODE(config.OUTLOOK_TOKEN_CACHE.stat().st_mode) == 0o600


def test_failed_refresh_tells_how_to_sign_in_again(msal_app):
    config.OUTLOOK_TOKEN_CACHE.write_text("{}")
    msal_app.accounts = [{"username": "x"}]
    msal_app.silent_result = {"error": "invalid_grant", "error_description": "AADSTS70000: token revoked\nTrace: x"}
    with pytest.raises(AuthRequired) as e:
        outlook_auth.access_token()
    assert "AADSTS70000: token revoked" in str(e.value) and "auth outlook" in str(e.value)
    assert "Trace" not in str(e.value)


def test_cache_without_accounts_asks_to_sign_in(msal_app):
    config.OUTLOOK_TOKEN_CACHE.write_text("{}")
    with pytest.raises(AuthRequired, match="not signed in"):
        outlook_auth.access_token()


# ---------------------------------------------------------------- HTTP stand-in

class FakeResp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.content = json.dumps(self._body).encode()

    def json(self):
        return self._body

    def raise_for_status(self):
        if self.status_code >= 400:
            raise RuntimeError(self.status_code)


class FakeSession:
    """Returns queued responses (or calls a router) and records every request."""

    def __init__(self, responses=None, router=None):
        self.responses = list(responses or [])
        self.router = router
        self.calls: list[dict] = []

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        call = {"method": method, "url": url, "params": params or {}, "json": json, "headers": headers or {}}
        self.calls.append(call)
        if self.router:
            return self.router(call)
        return self.responses.pop(0)


@pytest.fixture
def sleeps(monkeypatch):
    waited: list[float] = []
    monkeypatch.setattr(graph.time, "sleep", waited.append)
    monkeypatch.setattr(graph.random, "uniform", lambda a, b: 0)
    return waited


def client(session):
    return graph.GraphClient(lambda: "tok", session=session)


def test_every_request_prefers_immutable_ids_and_sends_the_select(sleeps):
    s = FakeSession([FakeResp(200, {"value": []})])
    client(s).get("me/mailFolders/inbox/messages", select=["id", "subject"], params={"$top": "5"},
                  prefer=("odata.maxpagesize=10",))
    (call,) = s.calls
    assert call["url"] == "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages"
    assert call["params"] == {"$top": "5", "$select": "id,subject"}
    assert call["headers"]["Prefer"] == 'IdType="ImmutableId", odata.maxpagesize=10'
    assert call["headers"]["Authorization"] == "Bearer tok"


@pytest.mark.parametrize("path,kw", [
    ("me/messages", {}),                                                  # no $select
    ("me/mailFolders/inbox/messages", {"select": ["id", "body"]}),
    ("me/messages/abc", {"select": ["id", "bodyPreview"]}),
    ("me/messages/abc", {"select": ["uniqueBody"]}),
    ("me/messages/abc", {"select": ["id"], "params": {"$expand": "attachments"}}),
    ("me/messages/abc/attachments", {"select": ["id"]}),
    ("me/messages/abc/$value", {"select": ["id"]}),
    ("me/mailFolders/inbox/messages/delta", {}),                          # delta also needs it at first
    ("https://graph.microsoft.com/v1.0/me/messages?$select=id,body", {}),  # a link with content fields
])
def test_requests_that_could_bring_content_are_refused_before_any_http(path, kw):
    s = FakeSession([])
    with pytest.raises(ValueError):
        client(s).get(path, **kw)
    assert s.calls == []


def test_folders_need_no_select_and_other_hosts_are_refused():
    s = FakeSession([FakeResp(200, {"value": []})])
    client(s).get("me/mailFolders")
    with pytest.raises(ValueError, match="Graph v1.0"):
        client(s).get("https://evil.example/v1.0/me/messages?$select=id")


def test_pages_follow_next_links_and_delta_token_links(sleeps):
    base = "https://graph.microsoft.com/v1.0/me/mailFolders/inbox/messages/delta"
    s = FakeSession([
        FakeResp(200, {"value": [{"id": "1"}], "@odata.nextLink": base + "?$skiptoken=abc"}),
        FakeResp(200, {"value": [{"id": "2"}], "@odata.deltaLink": base + "?$deltatoken=def"}),
    ])
    pages = list(client(s).pages("me/mailFolders/inbox/messages/delta", select=["id"]))
    assert [p["value"][0]["id"] for p in pages] == ["1", "2"]
    assert s.calls[1]["url"] == base + "?$skiptoken=abc"
    assert all(c["headers"]["Prefer"].startswith('IdType="ImmutableId"') for c in s.calls)


def test_throttling_waits_retry_after_then_backs_off(sleeps):
    s = FakeSession([FakeResp(429, headers={"Retry-After": "7"}), FakeResp(503), FakeResp(200, {"ok": 1})])
    assert client(s).get("me/mailFolders") == {"ok": 1}
    assert sleeps == [7.0, 4.0]   # Retry-After, then 2**(attempt+1)


def test_throttling_gives_up_with_a_graph_error(sleeps):
    s = FakeSession([FakeResp(429, {"error": {"code": "TooManyRequests"}})] * graph.TRIES)
    with pytest.raises(graph.GraphError) as e:
        client(s).get("me/mailFolders")
    assert e.value.status == 429 and len(s.calls) == graph.TRIES


def test_errors_are_readable_and_cleaned(sleeps):
    s = FakeSession([FakeResp(404, {"error": {"code": "ErrorItemNotFound", "message": "Not found.‮"}})])
    with pytest.raises(graph.GraphError, match="404 ErrorItemNotFound: Not found.") as e:
        client(s).get("me/mailFolders/archive")
    assert "‮" not in str(e.value)


def test_batch_sends_at_most_20_and_retries_only_throttled_items(sleeps):
    def router(call):
        reqs = call["json"]["requests"]
        out = []
        for r in reqs:
            if r["id"] == "3" and not router.throttled:
                router.throttled = True
                out.append({"id": "3", "status": 429, "headers": {"Retry-After": "2"}})
            else:
                out.append({"id": r["id"], "status": 200, "body": {"id": r["url"].split("/")[3].split("?")[0]}})
        return FakeResp(200, {"responses": out})
    router.throttled = False
    s = FakeSession(router=router)
    got = client(s).batch([{"id": i, "url": f"me/messages/m{i}", "select": ["id"]} for i in range(45)])
    assert len(got) == 45 and all(v["status"] == 200 for v in got.values())
    sizes = [len(c["json"]["requests"]) for c in s.calls]
    assert sizes == [20, 1, 20, 5] and sleeps == [2.0]
    inner = s.calls[0]["json"]["requests"][0]
    assert s.calls[0]["url"] == "https://graph.microsoft.com/v1.0/$batch" and s.calls[0]["method"] == "POST"
    # Request ids inside a $batch are "1".."20", mapped back to the caller's keys (here 0..44).
    assert inner == {"id": "1", "method": "GET", "url": "/me/messages/m0?$select=id",
                     "headers": {"Prefer": 'IdType="ImmutableId"'}}


def test_batch_refuses_content_before_any_http():
    s = FakeSession([])
    with pytest.raises(ValueError):
        client(s).batch([{"id": 1, "url": "me/messages/m1", "select": ["id", "body"]}])
    with pytest.raises(ValueError):
        client(s).batch([{"id": 1, "url": "me/messages/m1"}])
    assert s.calls == []


def test_the_client_has_no_write_methods():
    assert not {"post", "patch", "put", "delete"} & {m.lower() for m in dir(graph.GraphClient)}


# ---------------------------------------------------------------- outlook-check privacy

SECRET_SENDER = "private.person@secret-domain.example"
SECRET_SUBJECT = "Very private subject"
SECRET_FOLDER = "My Private Folder"
SECRET_VENDOR_HEADER = "x-secretvendor-campaign"


def _check_router(call):
    url, params = call["url"], call["params"]
    path = url.replace(graph.BASE + "/", "")
    assert call["method"] in ("GET", "POST")
    if call["method"] == "POST":   # $batch of GETs only
        assert all(r["method"] == "GET" for r in call["json"]["requests"])
        return FakeResp(200, {"responses": [
            {"id": r["id"], "status": 200, "body": {"id": "m1", "internetMessageHeaders": [
                {"name": "From", "value": SECRET_SENDER}, {"name": "Subject", "value": SECRET_SUBJECT},
                {"name": "Authentication-Results",
                 "value": f"spf=pass (sender IP is 1.2.3.4) smtp.mailfrom={SECRET_SENDER}; dkim=pass; dmarc=pass action=none; compauth=pass reason=100"},
                {"name": "List-Unsubscribe", "value": f"<mailto:{SECRET_SENDER}>"},
                {"name": SECRET_VENDOR_HEADER, "value": "x"}]}}
            for r in call["json"]["requests"]]})
    if path.startswith("me/mailFolders/") and path.count("/") == 2:      # well-known lookup
        return FakeResp(200, {"id": "F-" + path.split("/")[2]})
    if path in ("me/mailFolders",) or path.endswith("/childFolders"):
        return FakeResp(200, {"value": [
            {"id": "F-inbox", "totalItemCount": 10, "unreadItemCount": 2, "childFolderCount": 0},
            {"id": "F-custom", "displayName": SECRET_FOLDER, "totalItemCount": 3, "childFolderCount": 0}]})
    if path == "me/outlook/masterCategories":
        return FakeResp(200, {"value": [{"displayName": "Secret Category"}]})
    if "messages" in path:
        assert params.get("$select") or "$select" in url, "message request without $select"
        assert not {"body", "bodyPreview", "uniqueBody"} & set(params.get("$select", "").split(","))
        msg = {"id": "m1", "conversationId": "c1", "isRead": False, "importance": "normal",
               "flag": {"flagStatus": "notFlagged"}, "categories": [], "inferenceClassification": "focused",
               "internetMessageHeaders": [{"name": "From", "value": SECRET_SENDER}],
               "webLink": "https://outlook.live.com/owa/?ItemID=m1&exvsurl=1&viewmodel=ReadMessageItem",
               "subject": SECRET_SUBJECT, "toRecipients": [{"emailAddress": {"address": SECRET_SENDER}}]}
        return FakeResp(200, {"value": [msg], "@odata.deltaLink": url + "?$deltatoken=x"})
    return FakeResp(404, {"error": {"code": "NotFound"}})


def test_outlook_check_reports_formats_and_counts_but_never_private_text(sleeps):
    s = FakeSession(router=_check_router)
    report = outlook_check.run(graph.GraphClient(lambda: "tok", session=s))
    text = json.dumps(report)
    for secret in (SECRET_SENDER, "secret-domain", SECRET_SUBJECT, SECRET_FOLDER, "Secret Category", SECRET_VENDOR_HEADER):
        assert secret not in text, secret
    assert report["4_folders"]["custom_folders"] == 1
    hdr = report["2_6_headers_and_authentication_results"]["batch_headers_inbox"]
    assert hdr["first_auth_results_tokens"] == {"spf=pass": 1, "dkim=pass": 1, "dmarc=pass": 1, "compauth=pass": 1}
    assert hdr["other_x_header_names"] == 1
    assert report["5_weblink"]["query"]["ItemID"].endswith("equals immutable message id: True>")
    assert all(c["method"] == "GET" or c["url"].endswith("/$batch") for c in s.calls)
