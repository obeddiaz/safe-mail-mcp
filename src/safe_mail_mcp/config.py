import os
from pathlib import Path

CONFIG_DIR = Path(os.environ.get("EMAIL_MCP_HOME", Path.home() / ".config" / "email-mcp"))
GOOGLE_CREDENTIALS = CONFIG_DIR / "google_credentials.json"
GOOGLE_TOKEN = CONFIG_DIR / "google_token.json"
DB_PATH = CONFIG_DIR / "index.sqlite3"

# gmail.modify: leer metadatos, etiquetar, archivar. NO permite borrar definitivamente ni (por diseño
# de este servidor) se usa para enviar. Nunca usar https://mail.google.com/ (acceso total).
GMAIL_SCOPES = ["https://www.googleapis.com/auth/gmail.modify"]


def ensure_dir() -> None:
    CONFIG_DIR.mkdir(mode=0o700, parents=True, exist_ok=True)
    os.chmod(CONFIG_DIR, 0o700)
