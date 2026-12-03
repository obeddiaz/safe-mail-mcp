import json

from safe_mail_mcp import config, gmail


def _token(tmp_path, monkeypatch, scopes):
    path = tmp_path / "google_token.json"
    path.write_text(json.dumps({
        "token": "t", "refresh_token": "r", "client_id": "c", "client_secret": "s",
        "token_uri": "https://oauth2.googleapis.com/token", "scopes": scopes,
        "expiry": "2099-01-01T00:00:00Z",  # valid, so no refresh request ever leaves the test
    }))
    monkeypatch.setattr(gmail, "GOOGLE_TOKEN", path)


def test_saved_token_keeps_its_own_scopes(tmp_path, monkeypatch):
    # An old token with only gmail.modify must not be loaded as if it had the new scope,
    # or the refresh would ask Google for a scope it never granted.
    _token(tmp_path, monkeypatch, [config.SCOPE_MODIFY])
    assert gmail.get_credentials().scopes == [config.SCOPE_MODIFY]
    assert not gmail.has_settings_scope()


def test_new_token_with_settings_scope(tmp_path, monkeypatch):
    _token(tmp_path, monkeypatch, [config.SCOPE_MODIFY, config.SCOPE_SETTINGS])
    assert gmail.has_settings_scope()


def test_authorization_asks_for_both_scopes():
    assert config.GMAIL_SCOPES == [config.SCOPE_MODIFY, config.SCOPE_SETTINGS]
    assert "https://mail.google.com/" not in config.GMAIL_SCOPES


def test_auth_command_always_asks_google_even_with_a_valid_token(tmp_path, monkeypatch):
    _token(tmp_path, monkeypatch, [config.SCOPE_MODIFY])
    calls = []

    class Flow:
        def run_local_server(self, **kw):
            calls.append(kw)
            raise SystemExit  # stop before saving or calling Gmail

    creds_file = tmp_path / "google_credentials.json"
    creds_file.write_text("{}")
    monkeypatch.setattr(gmail, "GOOGLE_CREDENTIALS", creds_file)
    monkeypatch.setattr(gmail.InstalledAppFlow, "from_client_secrets_file", lambda path, scopes: Flow())
    monkeypatch.setattr("sys.argv", ["safe-mail-mcp", "auth", "gmail"])
    from safe_mail_mcp import cli
    try:
        cli.main()
    except SystemExit:
        pass
    assert calls and calls[0]["prompt"] == "consent" and calls[0]["open_browser"] is True
