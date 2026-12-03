"""Acceso a Gmail.

Regla de seguridad: solo se piden METADATOS. Cada llamada a messages.get usa
format=metadata + una lista fija de encabezados + `fields` que excluye `snippet`
(que contiene texto del cuerpo). El cuerpo y los adjuntos nunca llegan a este proceso.
No existe ninguna función para enviar, responder, reenviar, mandar a papelera ni borrar correos.

Spam y Papelera: messages.list los excluye por defecto, así que se pide includeSpamTrash=True y se
indexan con sus etiquetas SPAM/TRASH. Las búsquedas, estadísticas, reglas y planes los dejan fuera
salvo que se pidan (filtros in_spam / in_trash). Un correo sale del índice solo cuando Gmail lo borra
de verdad (vaciar Papelera/Spam, o a los 30 días).
"""

import fcntl
import os
import random
import re
import sys
import time
from collections import deque
from email.utils import getaddresses, parseaddr

from google.auth.exceptions import RefreshError
from google.auth.transport.requests import Request
from google.oauth2.credentials import Credentials
from google_auth_oauthlib.flow import InstalledAppFlow
from googleapiclient.discovery import build
from googleapiclient.errors import HttpError

from . import store
from .errors import AuthRequired, SyncBusy  # noqa: F401 - re-exported as gmail.AuthRequired / gmail.SyncBusy
from .config import CONFIG_DIR, GMAIL_SCOPES, GOOGLE_CREDENTIALS, GOOGLE_TOKEN, SCOPE_SETTINGS, ensure_dir
from .sanitize import clean, decode_mime

ACCOUNT = "gmail"
HEADERS = [
    "From", "To", "Cc", "Subject", "Date", "Reply-To", "List-Unsubscribe", "List-Id",
    "Authentication-Results", "Precedence", "Auto-Submitted",
]
# Sin "snippet": así el texto del cuerpo nunca se descarga.
FIELDS = "id,threadId,labelIds,internalDate,sizeEstimate,payload/headers"

# Etiquetas de sistema que se pueden añadir/quitar. TRASH/SPAM/SENT/DRAFT quedan prohibidas.
ALLOWED_SYSTEM_LABELS = {"INBOX", "UNREAD", "STARRED", "IMPORTANT"}

# Ritmo adaptativo (AIMD): sube despacio mientras todo pasa, baja a la mitad si Gmail rechaza.
# Cuotas de Gmail para proyectos creados desde mayo 2026 (Standard Tier):
#   6.000 unidades/min por usuario; messages.get = 20 unidades => máx. 300 msg/min = 5 msg/s.
# Se apunta a ~4,5 msg/s para dejar margen a listados y otras llamadas.
BATCH_SIZE = 10
RATE_START = 4.0    # mensajes/segundo
RATE_MIN = 0.5
RATE_MAX = 4.5
RATE_STEP = 0.25


# ---------------------------------------------------------------- auth

def _save_token(creds: Credentials) -> None:
    ensure_dir()
    fd = os.open(GOOGLE_TOKEN, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    with os.fdopen(fd, "w") as f:
        f.write(creds.to_json())


def authorize() -> Credentials:
    """Always opens Google's consent page and saves a new token (the old one stays until this succeeds).

    prompt=consent makes Google show every requested permission again and issue a new refresh token,
    which is what picks up newly added scopes and leaves 'Testing' mode's 7-day expiry behind."""
    if not GOOGLE_CREDENTIALS.exists():
        raise FileNotFoundError(f"Falta {GOOGLE_CREDENTIALS}")
    flow = InstalledAppFlow.from_client_secrets_file(str(GOOGLE_CREDENTIALS), GMAIL_SCOPES)
    print("Abriendo el navegador para autorizar Gmail. Si no se abre, copia en el navegador la URL que aparece abajo.",
          file=sys.stderr, flush=True)
    creds = flow.run_local_server(port=0, open_browser=True, prompt="consent")
    _save_token(creds)
    return creds


def get_credentials(interactive: bool = False) -> Credentials:
    creds = None
    if GOOGLE_TOKEN.exists():
        # Sin `scopes`: se usan los permisos guardados en el token. Pedir aquí permisos que el token no
        # tiene haría que Google rechazara la renovación y se cortara la sincronización.
        creds = Credentials.from_authorized_user_file(str(GOOGLE_TOKEN))
    if creds and creds.valid:
        return creds
    if creds and creds.expired and creds.refresh_token:
        try:
            creds.refresh(Request())
            _save_token(creds)
            return creds
        except RefreshError:
            if not interactive:
                raise AuthRequired(
                    "La sesión de Gmail expiró. Ejecuta en una terminal: uv run email-mcp auth gmail"
                )
    if not interactive:
        raise AuthRequired("Gmail no está autorizado. Ejecuta en una terminal: uv run email-mcp auth gmail")
    return authorize()


def has_settings_scope() -> bool:
    """True if the saved token can manage Gmail filters (gmail.settings.basic)."""
    return SCOPE_SETTINGS in (get_credentials().scopes or [])


def service(interactive: bool = False):
    return build("gmail", "v1", credentials=get_credentials(interactive), cache_discovery=False)


def _retryable(e: HttpError) -> bool:
    status = e.resp.status
    if status in (429, 500, 502, 503, 504):
        return True
    return status == 403 and b"ateLimit" in (e.content or b"")


def _wait_time(e: HttpError, attempt: int) -> float:
    retry_after = e.resp.get("retry-after") if e.resp else None
    if retry_after and str(retry_after).isdigit():
        return float(retry_after) + 1
    # La cuota de Gmail se mide por minuto: escalar hasta ~60 s, con algo de aleatoriedad.
    return min(60.0, 2.0 ** (attempt + 1)) + random.uniform(0, 2)


def execute(req, tries: int = 10):
    for attempt in range(tries):
        try:
            return req.execute()
        except HttpError as e:
            if not _retryable(e) or attempt == tries - 1:
                raise
            wait = _wait_time(e, attempt)
            log(f"\n  Gmail pidió bajar el ritmo (HTTP {e.resp.status}); esperando {wait:.0f}s y reintentando…")
            time.sleep(wait)


# ---------------------------------------------------------------- parse

_AUTH_RE = re.compile(r"\b(spf|dkim|dmarc)=([a-z]+)", re.I)


def parse_message(msg: dict) -> dict:
    h: dict[str, list[str]] = {}
    for hdr in msg.get("payload", {}).get("headers", []):
        h.setdefault(hdr["name"].lower(), []).append(hdr.get("value", ""))

    def first(name):
        return h.get(name, [""])[0]

    name, addr = parseaddr(decode_mime(first("from")))
    addr = clean(addr, 200).lower()
    domain = addr.rsplit("@", 1)[1] if "@" in addr else ""
    _, reply = parseaddr(decode_mime(first("reply-to")))
    rcpts = [
        a.lower()
        for _, a in getaddresses([decode_mime(v) for v in h.get("to", []) + h.get("cc", [])])
        if a
    ]
    # El primer Authentication-Results lo agrega Gmail (los de abajo podrían ser falsificados).
    auth: dict[str, str] = {}
    for mech, res in _AUTH_RE.findall(first("authentication-results")):
        auth.setdefault(mech.lower(), res.lower())
    prec = first("precedence").strip().lower()
    autosub = first("auto-submitted").strip().lower()
    labels = msg.get("labelIds", [])
    return dict(
        account=ACCOUNT,
        id=msg["id"],
        thread_id=msg.get("threadId"),
        date=int(msg.get("internalDate", 0)) // 1000,
        from_name=clean(name, 100),
        from_addr=addr,
        from_domain=clean(domain, 100),
        reply_to=clean(reply, 200).lower(),
        to_addrs=clean(",".join(rcpts), 1000),
        subject=clean(first("subject"), 200),
        labels="," + ",".join(labels) + ",",
        size=int(msg.get("sizeEstimate", 0)),
        list_unsubscribe=int(bool(first("list-unsubscribe"))),
        list_id=clean(first("list-id"), 150),
        bulk=int(prec in ("bulk", "list", "junk") or autosub not in ("", "no")),
        spf=auth.get("spf", ""),
        dkim=auth.get("dkim", ""),
        dmarc=auth.get("dmarc", ""),
    )


# ---------------------------------------------------------------- fetch

def fetch_metadata(svc, con, ids, progress=None) -> int:
    """Descarga metadatos de `ids` en lotes y los guarda. Devuelve cuántos se guardaron.

    Los mensajes rechazados por cuota vuelven al frente de la cola y se espera antes de seguir;
    así nunca se pierde ninguno y el ritmo se adapta al límite por minuto de Gmail.
    """
    queue = deque(ids)
    total = len(queue)
    saved = 0
    removed = 0  # ya no existen en Gmail (404)
    strikes = 0  # lotes seguidos rechazados por completo por cuota
    rate = RATE_START
    while queue:
        size = max(1, min(BATCH_SIZE, int(rate), len(queue)))
        chunk = [queue.popleft() for _ in range(size)]
        failed: list[str] = []
        gone: list[str] = []

        def cb(rid, resp, exc):
            nonlocal saved
            if exc is None:
                store.upsert_message(con, parse_message(resp))
                saved += 1
            elif isinstance(exc, HttpError) and exc.resp.status == 404:
                gone.append(rid)
            elif isinstance(exc, HttpError) and _retryable(exc):
                failed.append(rid)
            else:
                raise exc

        started = time.monotonic()
        batch = svc.new_batch_http_request(callback=cb)
        for mid in chunk:
            batch.add(
                svc.users().messages().get(
                    userId="me", id=mid, format="metadata",
                    metadataHeaders=HEADERS, fields=FIELDS,
                ),
                request_id=mid,
            )
        execute(batch)
        removed += store.delete_messages(con, ACCOUNT, gone)
        con.commit()
        if progress:
            progress("descargando", saved + removed, total)

        if failed:
            queue.extendleft(reversed(failed))
            rate = max(RATE_MIN, rate / 2)
            if len(failed) == len(chunk):
                # Nada pasó: la cuota del minuto está agotada; dejar que se recupere.
                strikes += 1
                if strikes > 12:
                    raise RuntimeError(
                        f"Gmail sigue rechazando por cuota; quedan {len(queue)} mensajes. "
                        "Lo descargado quedó guardado: reintenta en unos minutos."
                    )
                wait = min(65.0, 5.0 * 2 ** (strikes - 1)) + random.uniform(0, 2)
                log(f"\n  Cuota de Gmail agotada; esperando {wait:.0f}s (ritmo → {rate:.0f}/s)…")
                time.sleep(wait)
                continue
            strikes = 0
        else:
            strikes = 0
            rate = min(RATE_MAX, rate + RATE_STEP)
        # Espaciar los lotes para sostener `rate` mensajes/segundo.
        time.sleep(max(0.0, len(chunk) / rate - (time.monotonic() - started)))
    return saved


def list_ids(svc, q: str | None = None, limit: int | None = None, progress=None,
             include_spam_trash: bool = False) -> list[str]:
    ids: list[str] = []
    token = None
    while True:
        kw = dict(userId="me", maxResults=500, fields="messages/id,nextPageToken")
        if include_spam_trash:
            kw["includeSpamTrash"] = True
        if q:
            kw["q"] = q
        if token:
            kw["pageToken"] = token
        r = execute(svc.users().messages().list(**kw))
        ids += [m["id"] for m in r.get("messages", [])]
        if progress:
            progress("listando", len(ids), None)
        token = r.get("nextPageToken")
        if not token or (limit and len(ids) >= limit):
            break
    return ids[:limit] if limit else ids


def sync_labels(svc, con) -> None:
    r = execute(svc.users().labels().list(userId="me"))
    con.execute("DELETE FROM labels WHERE account=?", (ACCOUNT,))
    for lb in r.get("labels", []):
        con.execute(
            "INSERT INTO labels(account,id,name,type) VALUES(?,?,?,?)",
            (ACCOUNT, lb["id"], clean(lb["name"], 100), lb.get("type", "user")),
        )
    con.commit()


# ---------------------------------------------------------------- sync

def sync(svc, con, max_fetch: int = 2000, progress=None) -> dict:
    """Sincroniza; solo un proceso a la vez (candado de archivo) para no gastar cuota doble."""
    ensure_dir()
    fd = os.open(CONFIG_DIR / "gmail-sync.lock", os.O_RDWR | os.O_CREAT, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise SyncBusy("Ya hay una sincronización de Gmail en curso (probablemente en la terminal).")
        return _sync(svc, con, max_fetch, progress)
    finally:
        os.close(fd)  # libera el candado


def _sync(svc, con, max_fetch, progress) -> dict:
    sync_labels(svc, con)
    if not store.get_state(con, "gmail.address"):
        # For Gmail web links (/mail/u/<address>/), which open the right account even with several signed in.
        prof = execute(svc.users().getProfile(userId="me"))
        store.set_state(con, "gmail.address", clean(prof.get("emailAddress", ""), 200).lower() or None)
    if store.get_state(con, "gmail.full_done") == "1":
        try:
            res = _incremental(svc, con)
            if store.get_state(con, "gmail.spam_trash_indexed") != "1":
                res["spam_trash_backfill"] = _backfill_spam_trash(svc, con, max_fetch)
            return res
        except HttpError as e:
            if e.resp.status != 404:
                raise
            # historyId demasiado viejo: hay que volver a comparar todo
            store.set_state(con, "gmail.full_done", "0")
    return _full(svc, con, max_fetch, progress)


def _full(svc, con, max_fetch, progress) -> dict:
    if not store.get_state(con, "gmail.pending_history"):
        prof = execute(svc.users().getProfile(userId="me"))
        store.set_state(con, "gmail.pending_history", prof["historyId"])
    remote = set(list_ids(svc, progress=progress, include_spam_trash=True))
    local = {r[0] for r in con.execute("SELECT id FROM messages WHERE account=?", (ACCOUNT,))}
    removed = store.delete_messages(con, ACCOUNT, local - remote)
    con.commit()
    missing = sorted(remote - local)
    todo = missing[:max_fetch]
    fetched = fetch_metadata(svc, con, todo, progress) if todo else 0
    remaining = len(missing) - len(todo)
    if remaining == 0:
        store.set_state(con, "gmail.history_id", store.get_state(con, "gmail.pending_history"))
        store.set_state(con, "gmail.pending_history", None)
        store.set_state(con, "gmail.full_done", "1")
        store.set_state(con, "gmail.spam_trash_indexed", "1")  # the full listing included them
    store.set_state(con, "gmail.last_sync", int(time.time()))
    return {
        "mode": "full",
        "total_in_mailbox": len(remote),
        "fetched_now": fetched,
        "removed_from_index": removed,
        "remaining": remaining,
    }


def _backfill_spam_trash(svc, con, max_fetch: int) -> dict:
    """One-time catch-up for indexes built before Spam and Trash were indexed."""
    remote = list_ids(svc, q="in:spam OR in:trash", include_spam_trash=True)
    known = set(store.get_labels_of(con, ACCOUNT, remote))
    missing = sorted(set(remote) - known)
    todo = missing[:max_fetch]
    fetched = fetch_metadata(svc, con, todo) if todo else 0
    remaining = len(missing) - len(todo)
    if remaining == 0:
        store.set_state(con, "gmail.spam_trash_indexed", "1")
    return {"fetched": fetched, "remaining": remaining}


def _incremental(svc, con) -> dict:
    start = store.get_state(con, "gmail.history_id")
    latest = start
    added: set[str] = set()
    deleted: set[str] = set()
    label_events: list[tuple[str, str, list[str]]] = []
    token = None
    while True:
        kw = dict(userId="me", startHistoryId=start, maxResults=500)
        if token:
            kw["pageToken"] = token
        r = execute(svc.users().history().list(**kw))
        latest = r.get("historyId", latest)
        for hist in r.get("history", []):
            for e in hist.get("messagesAdded", []):
                added.add(e["message"]["id"])
            for e in hist.get("messagesDeleted", []):
                deleted.add(e["message"]["id"])
            for e in hist.get("labelsAdded", []):
                label_events.append(("add", e["message"]["id"], e.get("labelIds", [])))
            for e in hist.get("labelsRemoved", []):
                label_events.append(("remove", e["message"]["id"], e.get("labelIds", [])))
        token = r.get("nextPageToken")
        if not token:
            break

    # Cambios de etiquetas: se aplican localmente sin volver a descargar el mensaje.
    current = store.get_labels_of(con, ACCOUNT, {mid for _, mid, _ in label_events})
    for op, mid, lbls in label_events:
        if mid not in current:
            added.add(mid)  # no lo teníamos: descargarlo
            continue
        if op == "add":
            current[mid] |= set(lbls)
        else:
            current[mid] -= set(lbls)
    for mid, lbls in current.items():
        if mid not in deleted:
            store.set_labels(con, ACCOUNT, mid, lbls)  # Spam/Trash stay indexed, with their label
    # Only messages Gmail really deleted leave the index; history lists many that were never in it
    # (e.g. spam that arrived and was purged), so count the rows actually removed.
    removed = store.delete_messages(con, ACCOUNT, deleted)
    con.commit()
    added -= deleted
    fetched = fetch_metadata(svc, con, sorted(added)) if added else 0
    store.set_state(con, "gmail.history_id", latest)
    store.set_state(con, "gmail.last_sync", int(time.time()))
    return {
        "mode": "incremental",
        "new_or_changed_fetched": fetched,
        "label_changes": len(label_events),
        "removed_from_index": removed,
        "deleted_events": len(deleted),
        "remaining": 0,
    }


# ---------------------------------------------------------------- modify

def batch_modify(svc, ids: list[str], add: list[str], remove: list[str]) -> None:
    bad = {x for x in add + remove if x.isupper() and x not in ALLOWED_SYSTEM_LABELS}
    if bad:
        raise ValueError(f"Etiquetas de sistema no permitidas: {sorted(bad)}")
    for chunk in store.chunks(ids, 1000):
        execute(
            svc.users().messages().batchModify(
                userId="me",
                body={"ids": chunk, "addLabelIds": add, "removeLabelIds": remove},
            )
        )


def list_filters(svc) -> list[dict]:
    return execute(svc.users().settings().filters().list(userId="me")).get("filter", [])


def create_filter(svc, criteria: dict, action: dict) -> dict:
    # Only labels, archive, read and important ever reach here: never forward, trash or spam.
    allowed = {"addLabelIds", "removeLabelIds"}
    if set(action) - allowed or "TRASH" in action.get("addLabelIds", []) or "SPAM" in action.get("addLabelIds", []):
        raise ValueError("Only label, archive, mark-read and important actions are allowed in filters.")
    return execute(svc.users().settings().filters().create(userId="me", body={"criteria": criteria, "action": action}))


def delete_filter(svc, filter_id: str) -> None:
    """Only used to undo a filter this server created."""
    execute(svc.users().settings().filters().delete(userId="me", id=filter_id))


def rename_label(svc, label_id: str, name: str) -> dict:
    return execute(svc.users().labels().patch(userId="me", id=label_id, body={"name": name}))


def create_label(svc, name: str) -> dict:
    return execute(
        svc.users().labels().create(
            userId="me",
            body={"name": name, "labelListVisibility": "labelShow", "messageListVisibility": "show"},
        )
    )


def log(msg: str) -> None:
    print(msg, file=sys.stderr, flush=True)
