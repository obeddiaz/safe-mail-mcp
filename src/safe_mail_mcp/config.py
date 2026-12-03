import os
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("EMAIL_MCP_HOME", Path.home() / ".config" / "email-mcp"))
GOOGLE_CREDENTIALS = CONFIG_DIR / "google_credentials.json"
GOOGLE_TOKEN = CONFIG_DIR / "google_token.json"
DB_PATH = CONFIG_DIR / "index.sqlite3"

# gmail.modify: leer metadatos, etiquetar, archivar. NO permite borrar definitivamente ni (por diseño
# de este servidor) se usa para enviar. Nunca usar https://mail.google.com/ (acceso total).
# gmail.settings.basic: crear los filtros de Gmail que salen de las reglas guardadas (no da acceso a correos).
SCOPE_MODIFY = "https://www.googleapis.com/auth/gmail.modify"
SCOPE_SETTINGS = "https://www.googleapis.com/auth/gmail.settings.basic"
# Lo que se pide al autorizar. Un token ya guardado se usa con los permisos que realmente tiene.
GMAIL_SCOPES = [SCOPE_MODIFY, SCOPE_SETTINGS]


def ensure_dir() -> None:
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)

# Outlook (Microsoft Graph). Personal Microsoft accounts only (consumers authority). The app is a
# public client: its client id is not a secret and comes from the environment.
OUTLOOK_CLIENT_ID_ENV = "OUTLOOK_CLIENT_ID"
OUTLOOK_AUTHORITY = "https://login.microsoftonline.com/consumers"
# MSAL always adds offline_access (refresh token), openid and profile, and refuses them in this list.
OUTLOOK_SCOPES = ["User.Read", "Mail.ReadWrite", "MailboxSettings.ReadWrite"]
OUTLOOK_TOKEN_CACHE = CONFIG_DIR / "outlook_token_cache.json"
