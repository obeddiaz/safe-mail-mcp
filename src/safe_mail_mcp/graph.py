"""Microsoft Graph client for Outlook: metadata only, stable ids, polite with throttling.

Safety rules enforced here, not left to callers:
  * Every request to a message resource carries an explicit $select, and the $select may never
    name body, bodyPreview, uniqueBody or attachments (Graph returns bodyPreview by default
    without $select). $expand and the raw MIME endpoint ($value) are refused for messages.
  * Every request (and every request inside a $batch) sends Prefer: IdType="ImmutableId", so a
    message keeps its id when it moves between folders; the index and undo rely on that.
  * 429/503/504 are retried after Retry-After (or exponential backoff), inside $batch too.
  * Writes are a closed list (check_write): a message's read state and importance, moving a message to
    a folder (never to Deleted Items, Junk Email or Recoverable Items), creating a mail folder and
    renaming one, creating an inbox rule that only moves / marks read / marks important, and deleting an
    inbox rule (the server only does that to undo a rule it created). No message or folder is deleted,
    nothing is sent or forwarded. Message writes ask for `$select=id,parentFolderId` and
    `Prefer: return=minimal`, so Graph has no reason to answer with content.
"""

import random
import re
import time
from urllib.parse import parse_qs, urlsplit

import requests

from .sanitize import clean

BASE = "https://graph.microsoft.com/v1.0"
IMMUTABLE = 'IdType="ImmutableId"'
FORBIDDEN_FIELDS = {"body", "bodypreview", "uniquebody", "attachments", "mimecontent"}
RETRY_STATUS = {429, 503, 504}
MAX_BATCH = 20
TRIES = 8
TIMEOUT = 60

_MESSAGE_PATH = re.compile(r"/messages(/|$)", re.IGNORECASE)
# Writes this client may make: (method, path pattern) -> allowed body keys.
_WRITES = [
    ("PATCH", re.compile(r"^/?me/messages/[^/?]+$"), {"isRead", "importance"}),
    ("POST", re.compile(r"^/?me/messages/[^/?]+/move$"), {"destinationId"}),
    ("POST", re.compile(r"^/?me/mailFolders/[^/?]+/childFolders$"), {"displayName"}),
    ("PATCH", re.compile(r"^/?me/mailFolders/[^/?]+$"), {"displayName"}),
    ("POST", re.compile(r"^/?me/mailFolders/inbox/messageRules$"),
     {"displayName", "sequence", "isEnabled", "conditions", "exceptions", "actions"}),
]
_RULE_PATH = re.compile(r"^/?me/mailFolders/inbox/messageRules/[^/?]+$")
RULE_ACTIONS = {"moveToFolder", "markAsRead", "markImportance", "stopProcessingRules"}
RULE_PREDICATES = {"fromAddresses", "senderContains", "subjectContains", "headerContains"}
FORBIDDEN_DESTINATIONS = {"deleteditems", "junkemail", "recoverableitemsdeletions", "outbox", "sentitems",
                          "drafts", "searchfolders"}
WRITE_SELECT = "id,parentFolderId"


class GraphError(RuntimeError):
    def __init__(self, status: int, code: str = "", message: str = ""):
        self.status, self.code, self.message = status, code, message
        super().__init__(f"Microsoft Graph error {status}" + (f" {code}" if code else "")
                         + (f": {message}" if message else ""))


def _error_from(status: int, body) -> GraphError:
    err = (body or {}).get("error", {}) if isinstance(body, dict) else {}
    return GraphError(status, clean(err.get("code", ""), 80), clean(err.get("message", ""), 200))


def check_request(path: str, params: dict | None = None) -> None:
    """Refuses any message request that could bring back content. `path` may be a full URL
    (e.g. an @odata.nextLink); its query string is checked as well as `params`."""
    parts = urlsplit(path)
    query = {k.lower(): v[-1] for k, v in parse_qs(parts.query).items()}
    query.update({k.lower(): str(v) for k, v in (params or {}).items()})
    route = parts.path.lower()
    if "/attachments" in route or route.rstrip("/").endswith("/$value"):
        raise ValueError("Attachments and raw message content are never requested.")
    if not _MESSAGE_PATH.search(route):
        return
    if "$expand" in query:
        raise ValueError("$expand is not allowed on messages.")
    select = query.get("$select")
    if not select:
        # Delta paging/state links carry the $select of the first request inside the token
        # (that first request was checked here), so they are the only exception.
        if route.rstrip("/").endswith("/delta") and ("$skiptoken" in query or "$deltatoken" in query):
            return
        raise ValueError("Every message request needs an explicit $select (metadata fields only).")
    bad = sorted(f.strip() for f in select.split(",") if f.strip().lower() in FORBIDDEN_FIELDS)
    if bad:
        raise ValueError(f"Content fields are never requested: {sorted(bad)}")


def check_write(method: str, path: str, body: dict) -> None:
    """Refuses any write outside the closed list above (and any body key it does not name)."""
    route = urlsplit(path).path
    if method == "DELETE":
        if _RULE_PATH.match(route) and not body:
            return   # only an inbox rule (the server deletes only the ones it created, to undo them)
        raise ValueError(f"Write refused: DELETE {route} is not something this server does.")
    for m, pattern, keys in _WRITES:
        if method == m and pattern.match(route):
            if not body or set(body) - keys:
                raise ValueError(f"Write refused: {method} {route} may only set {sorted(keys)}.")
            if "importance" in body and body["importance"] not in ("normal", "high"):
                raise ValueError("Write refused: importance must be 'normal' or 'high'.")
            if "isRead" in body and not isinstance(body["isRead"], bool):
                raise ValueError("Write refused: isRead must be true or false.")
            if "destinationId" in body and (not isinstance(body["destinationId"], str)
                                            or body["destinationId"].lower() in FORBIDDEN_DESTINATIONS):
                raise ValueError("Write refused: messages are never moved to Deleted Items, Junk Email, "
                                 "Sent Items, Drafts or Outbox.")
            if "displayName" in body and not str(body["displayName"]).strip():
                raise ValueError("Write refused: a folder needs a name.")
            if "actions" in body:
                _check_rule(body)
            return
    raise ValueError(f"Write refused: {method} {route} is not something this server does.")


def _check_rule(body: dict) -> None:
    acts = body.get("actions") or {}
    if not acts or set(acts) - RULE_ACTIONS:
        raise ValueError(f"Write refused: an inbox rule may only {sorted(RULE_ACTIONS)}.")
    dest = acts.get("moveToFolder")
    if dest is not None and (not isinstance(dest, str) or dest.lower() in FORBIDDEN_DESTINATIONS):
        raise ValueError("Write refused: a rule never moves mail to Deleted Items, Junk Email, Sent Items, "
                         "Drafts or Outbox.")
    if acts.get("markImportance") not in (None, "high", "normal"):
        raise ValueError("Write refused: importance must be 'normal' or 'high'.")
    for part in ("conditions", "exceptions"):
        if set(body.get(part) or {}) - RULE_PREDICATES:
            raise ValueError(f"Write refused: rule {part} may only use {sorted(RULE_PREDICATES)}.")
    if not body.get("conditions"):
        raise ValueError("Write refused: a rule without conditions would act on every message.")


def _write_url(path: str) -> str:
    """Message writes carry a small $select, checked like any message request."""
    url = "/" + path.lstrip("/")
    if _MESSAGE_PATH.search(url):
        url += "?$select=" + WRITE_SELECT
    check_request(url)
    return url


def _wait(resp_headers, attempt: int) -> float:
    ra = (resp_headers or {}).get("Retry-After") or (resp_headers or {}).get("retry-after")
    if ra and str(ra).strip().isdigit():
        return min(float(ra), 300.0) + random.uniform(0, 1)
    return min(60.0, 2.0 ** (attempt + 1)) + random.uniform(0, 1)


def _prefer(extra: tuple[str, ...] = ()) -> str:
    return ", ".join((IMMUTABLE, *extra))


class GraphClient:
    """token: a function returning a valid access token (called per request, so refreshes are picked up)."""

    def __init__(self, token, session=None, log=None):
        self._token = token
        self._session = session or requests.Session()
        self._log = log or (lambda msg: None)
        self.requests_made = 0

    def _url(self, path: str) -> str:
        if path.startswith("https://"):
            if not path.startswith(BASE + "/"):
                raise ValueError("Only Microsoft Graph v1.0 URLs are followed.")
            return path
        return BASE + "/" + path.lstrip("/")

    def _send(self, method: str, url: str, params=None, json=None, prefer: tuple[str, ...] = ()):
        for attempt in range(TRIES):
            headers = {"Authorization": f"Bearer {self._token()}", "Prefer": _prefer(prefer),
                       "Accept": "application/json"}
            self.requests_made += 1
            r = self._session.request(method, url, params=params, json=json, headers=headers, timeout=TIMEOUT)
            if r.status_code in RETRY_STATUS and attempt < TRIES - 1:
                wait = _wait(r.headers, attempt)
                self._log(f"Graph asked to slow down (HTTP {r.status_code}); waiting {wait:.0f}s")
                time.sleep(wait)
                continue
            try:
                body = r.json() if r.content else {}
            except ValueError:
                body = {}
            if r.status_code >= 400:
                raise _error_from(r.status_code, body)
            return body
        raise GraphError(429, "TooManyRetries", "Graph kept throttling; try again later.")  # pragma: no cover

    # ---------------------------------------------------------------- reads

    def get(self, path: str, select: list[str] | None = None, params: dict | None = None,
            prefer: tuple[str, ...] = ()) -> dict:
        p = dict(params or {})
        if select:
            p["$select"] = ",".join(select)
        check_request(path, p)
        return self._send("GET", self._url(path), params=p or None, prefer=prefer)

    def pages(self, path: str, select: list[str] | None = None, params: dict | None = None,
              prefer: tuple[str, ...] = (), max_pages: int | None = None):
        """Yields each page of a collection, following @odata.nextLink. The last page of a delta
        query has @odata.deltaLink instead."""
        page = self.get(path, select, params, prefer)
        n = 1
        while True:
            yield page
            nxt = page.get("@odata.nextLink")
            if not nxt or (max_pages and n >= max_pages):
                return
            page = self.get(nxt, prefer=prefer)  # the link keeps the original $select; checked again
            n += 1

    def batch(self, items: list[dict]) -> dict[str, dict]:
        """Runs GET requests through $batch, at most 20 per call. items: {"id", "url", "select"?}
        (url relative to v1.0). Returns id -> {"status", "body"}; throttled ones are retried.
        A repeated id is sent once. A batch Graph refuses as a whole raises GraphError."""
        reqs = []
        for it in _unique(items):
            url = it["url"]
            if it.get("select"):
                url += ("&" if "?" in url else "?") + "$select=" + ",".join(it["select"])
            check_request("/" + url.lstrip("/"))
            reqs.append((str(it["id"]), {"method": "GET", "url": "/" + url.lstrip("/"),
                                         "headers": {"Prefer": IMMUTABLE}}))
        return self._run_batch(reqs)

    # ---------------------------------------------------------------- writes (closed list)

    def write(self, method: str, path: str, body: dict | None) -> dict:
        """One write from the closed list (check_write). Returns Graph's answer, if any."""
        check_write(method, path, body)
        # return=minimal only for messages: creating a folder or a rule must answer with its id.
        minimal = ("return=minimal",) if _MESSAGE_PATH.search("/" + path.lstrip("/")) else ()
        return self._send(method, self._url(_write_url(path)), json=body, prefer=minimal)

    def write_batch(self, items: list[dict]) -> dict[str, dict]:
        """Writes through $batch, at most 20 per call. items: {"id", "method", "url", "body"}. Every
        item is checked before anything is sent; a repeated id is sent once. Returns
        id -> {"status", "error"?} for every item: the answer's body is not kept (only a failure's code
        and message). A batch Graph refuses as a whole (or a network error) marks each of its items as
        failed instead of raising, so the batches before and after it still count."""
        reqs = []
        for it in _unique(items):
            check_write(it["method"], it["url"], it["body"])
            reqs.append((str(it["id"]), {"method": it["method"], "url": _write_url(it["url"]), "body": it["body"],
                                         "headers": {"Prefer": f"{IMMUTABLE}, return=minimal",
                                                     "Content-Type": "application/json"}}))
        out = {}
        for key, r in self._run_batch(reqs, tolerate=True).items():
            item = {"status": r["status"]}
            if r["status"] >= 400:
                item["error"] = str(_error_from(r["status"], r["body"]))
            out[key] = item
        return out

    def _run_batch(self, reqs: list[tuple[str, dict]], tolerate: bool = False) -> dict[str, dict]:
        """reqs: (caller's key, request without id). Inside each $batch the request ids are "1".."20"
        and mapped back to the keys: Graph compares request ids without regard to case, and two Outlook
        message ids can differ only in case."""
        out: dict[str, dict] = {}
        for i in range(0, len(reqs), MAX_BATCH):
            chunk = reqs[i:i + MAX_BATCH]
            key_of = {str(n): key for n, (key, _) in enumerate(chunk, 1)}
            pending = [{"id": str(n), **req} for n, (_, req) in enumerate(chunk, 1)]
            for attempt in range(TRIES):
                try:
                    body = self._send("POST", BASE + "/$batch", json={"requests": pending})
                except (GraphError, requests.RequestException) as e:
                    if not tolerate:
                        raise
                    status = e.status if isinstance(e, GraphError) else 0
                    err = {"error": {"code": getattr(e, "code", "") or type(e).__name__,
                                     "message": getattr(e, "message", "") or clean(str(e), 200)}}
                    self._log(f"Graph refused a whole batch of {len(pending)}: {clean(str(e), 200)}")
                    for r in pending:
                        out[key_of[r["id"]]] = {"status": status or 599, "body": err}
                    break
                retry, wait = [], 0.0
                by_id = {r["id"]: r for r in pending}
                for resp in body.get("responses", []):
                    rid = str(resp.get("id"))
                    if rid not in by_id:
                        continue
                    status = int(resp.get("status", 0))
                    if status in RETRY_STATUS and attempt < TRIES - 1:
                        retry.append(by_id[rid])
                        wait = max(wait, _wait(resp.get("headers"), attempt))
                    else:
                        out[key_of[rid]] = {"status": status, "body": resp.get("body") or {}}
                if not retry:
                    break
                self._log(f"Graph throttled {len(retry)} request(s) in a batch; waiting {wait:.0f}s")
                time.sleep(wait)
                pending = retry
        return out


def _unique(items: list[dict]) -> list[dict]:
    """The items with a repeated id left out (the first one stays)."""
    seen: set[str] = set()
    out = []
    for it in items:
        if str(it["id"]) not in seen:
            seen.add(str(it["id"]))
            out.append(it)
    return out
