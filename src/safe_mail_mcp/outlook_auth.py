"""Sign-in to a personal Microsoft account (outlook.com) with MSAL, device code flow.

The device code flow prints a short code and a URL; the user opens the URL on any device and types
the code. It needs no browser on this machine, so it works inside `docker compose exec`.

The MSAL token cache (refresh token included) is kept in the data directory with mode 0600, never
in the repository. After the first sign-in every call refreshes silently.
"""

import os
import sys

import msal

from . import config
from .config import ensure_dir
from .errors import AuthRequired

AUTH_HINT = "Run in a terminal: safe-mail-mcp auth outlook (on the Pi: docker compose exec email-mcp safe-mail-mcp auth outlook)"


def client_id() -> str:
    cid = os.environ.get(config.OUTLOOK_CLIENT_ID_ENV, "").strip()
    if not cid:
        raise AuthRequired(f"{config.OUTLOOK_CLIENT_ID_ENV} is not set: put the Entra app's client id in the "
                           "environment (on the Pi, in .env).")
    return cid


def _load_cache() -> msal.SerializableTokenCache:
    cache = msal.SerializableTokenCache()
    if config.OUTLOOK_TOKEN_CACHE.exists():
        cache.deserialize(config.OUTLOOK_TOKEN_CACHE.read_text(encoding="utf-8"))
    return cache


def _save_cache(cache: msal.SerializableTokenCache) -> None:
    if not cache.has_state_changed:
        return
    ensure_dir()
    path = config.OUTLOOK_TOKEN_CACHE
    tmp = path.with_name(path.name + ".tmp")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w", encoding="utf-8") as f:
        f.write(cache.serialize())
    os.chmod(tmp, 0o600)
    os.replace(tmp, path)  # never a half-written cache


def _app(cache) -> msal.PublicClientApplication:
    return msal.PublicClientApplication(client_id(), authority=config.OUTLOOK_AUTHORITY, token_cache=cache)


def authorize(out=None) -> dict:
    """Device code sign-in; always asks, even with a valid cache. Returns the token claims of the account."""
    cache = _load_cache()
    app = _app(cache)
    flow = app.initiate_device_flow(scopes=config.OUTLOOK_SCOPES)
    if "user_code" not in flow:
        raise AuthRequired(f"Microsoft did not start the sign-in: {flow.get('error_description') or flow.get('error')}")
    print(flow["message"], file=out or sys.stderr, flush=True)  # "To sign in, use a web browser to open ... and enter the code ..."
    result = app.acquire_token_by_device_flow(flow)  # waits until the user finishes or the code expires
    if "access_token" not in result:
        raise AuthRequired(f"Outlook sign-in failed: {result.get('error_description') or result.get('error')}")
    _save_cache(cache)
    # Microsoft leaves offline_access out of the returned scopes; a saved refresh token is the real proof.
    has_refresh = any(True for _ in cache.search(msal.TokenCache.CredentialType.REFRESH_TOKEN))
    return {"scopes": result.get("scope", ""), "refresh_token": has_refresh,
            "username": (result.get("id_token_claims") or {}).get("preferred_username", "")}


def access_token() -> str:
    """A valid access token, refreshed silently when needed. AuthRequired if a new sign-in is needed."""
    if not config.OUTLOOK_TOKEN_CACHE.exists():
        raise AuthRequired(f"Outlook is not signed in. {AUTH_HINT}")
    cache = _load_cache()
    app = _app(cache)
    accounts = app.get_accounts()
    if not accounts:
        raise AuthRequired(f"Outlook is not signed in. {AUTH_HINT}")
    result = app.acquire_token_silent(config.OUTLOOK_SCOPES, account=accounts[0])
    _save_cache(cache)  # a refresh may have rotated the refresh token
    if not result or "access_token" not in result:
        why = (result or {}).get("error_description") or "the saved session expired or was revoked"
        raise AuthRequired(f"Outlook session expired ({why.splitlines()[0][:160]}). {AUTH_HINT}")
    return result["access_token"]
