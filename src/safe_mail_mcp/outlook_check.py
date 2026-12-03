"""Read-only checks of the real Outlook account, for docs/outlook-plan.md "Things to verify early".

Only GET requests (and $batch of GETs). The report has counts, field names and formats only: no
subjects, senders, addresses, custom folder names or category names, so it can be pasted anywhere.
"""

import re
import time
from collections import Counter
from urllib.parse import parse_qsl, unquote, urlsplit

from . import graph

WELL_KNOWN = ["inbox", "archive", "sentitems", "drafts", "deleteditems", "junkemail", "outbox",
              "conversationhistory", "scheduled", "clutter", "searchfolders"]
FOLDER_FIELDS = ["id", "parentFolderId", "childFolderCount", "totalItemCount", "unreadItemCount", "isHidden"]
META_FIELDS = ["id", "conversationId", "parentFolderId", "receivedDateTime", "isRead", "importance", "flag",
               "categories", "inferenceClassification", "hasAttachments", "isDraft"]
_AUTH_RE = re.compile(r"\b(spf|dkim|dmarc|compauth|arc)=([a-z]+)", re.I)
SIGNAL_HEADERS = ["authentication-results", "arc-authentication-results", "received-spf", "list-unsubscribe",
                  "list-unsubscribe-post", "list-id", "precedence", "auto-submitted", "x-ms-exchange-organization-authas",
                  "x-ms-exchange-organization-scl", "x-forefront-antispam-report"]


def _err(e: Exception) -> dict:
    if isinstance(e, graph.GraphError):
        return {"error": e.status, "code": e.code}
    return {"error": type(e).__name__}


def _shape(value: str) -> str:
    """Format of a value without the value: e.g. 'base64url, 152 chars'."""
    if re.fullmatch(r"[A-Za-z0-9_-]+=*", value):
        kind = "base64url"
    elif re.fullmatch(r"[A-Za-z0-9+/]+=*", value):
        kind = "base64"
    elif re.fullmatch(r"\d+", value):
        kind = "digits"
    else:
        kind = "text"
    return f"{kind}, {len(value)} chars"


# ---------------------------------------------------------------- checks

def check_folders(c: graph.GraphClient) -> dict:
    """4. Folder list: well-known folders with counts; custom folders only as counts and depth."""
    known: dict[str, str] = {}
    missing = []
    for wk in WELL_KNOWN:
        try:
            known[c.get(f"me/mailFolders/{wk}", select=["id"])["id"]] = wk
        except graph.GraphError as e:
            missing.append(f"{wk} ({e.status})")
    folders: list[dict] = []

    def walk(path: str, depth: int):
        for page in c.pages(path, select=FOLDER_FIELDS, params={"includeHiddenFolders": "true", "$top": "100"}):
            for f in page.get("value", []):
                f["_depth"] = depth
                folders.append(f)
                if f.get("childFolderCount"):
                    walk(f"me/mailFolders/{f['id']}/childFolders", depth + 1)

    walk("me/mailFolders", 0)
    well_known, custom = {}, []
    for f in folders:
        info = {"items": f.get("totalItemCount", 0), "unread": f.get("unreadItemCount", 0)}
        if f["id"] in known:
            well_known[known[f["id"]]] = info | ({"depth": f["_depth"]} if f["_depth"] else {})
        else:
            custom.append(info | {"depth": f["_depth"], "hidden": bool(f.get("isHidden")),
                                  "children": f.get("childFolderCount", 0)})
    return {
        "folders_total": len(folders),
        "archive_exists": "archive" in known.values(),
        "well_known": well_known,
        "well_known_missing": missing,
        "custom_folders": len(custom),
        "custom_folders_detail": custom,   # no names
        "messages_total": sum(f.get("totalItemCount", 0) for f in folders),
    }


def _raw_ids_without_immutable(c: graph.GraphClient, n: int) -> list[str]:
    """Same listing without Prefer: IdType, only to show that the header changes the ids (read-only)."""
    r = c._session.request("GET", graph.BASE + "/me/mailFolders/inbox/messages",
                           params={"$top": str(n), "$select": "id", "$orderby": "receivedDateTime desc"},
                           headers={"Authorization": f"Bearer {c._token()}", "Accept": "application/json"},
                           timeout=graph.TIMEOUT)
    r.raise_for_status()
    return [m["id"] for m in r.json().get("value", [])]


def check_immutable_ids(c: graph.GraphClient) -> dict:
    """1. Prefer: IdType="ImmutableId" with a normal list, delta and $batch."""
    out: dict = {}
    listed = c.get("me/mailFolders/inbox/messages", select=["id"],
                   params={"$top": "5", "$orderby": "receivedDateTime desc"})["value"]
    ids = [m["id"] for m in listed]
    out["list_ids"] = len(ids)
    if ids:
        out["id_format"] = _shape(ids[0])
    try:
        plain = _raw_ids_without_immutable(c, 5)
        out["ids_differ_without_header"] = sum(a != b for a, b in zip(ids, plain))
    except Exception as e:  # noqa: BLE001 - report, do not stop
        out["ids_differ_without_header"] = _err(e)
    try:
        page = c.get("me/mailFolders/inbox/messages/delta", select=["id", "parentFolderId"],
                     prefer=("odata.maxpagesize=10",))
        delta_ids = [m["id"] for m in page.get("value", []) if "@removed" not in m]
        out["delta_ok"] = True
        out["delta_page_size"] = len(delta_ids)
        out["delta_has_next_or_delta_link"] = bool(page.get("@odata.nextLink") or page.get("@odata.deltaLink"))
        out["delta_id_format"] = _shape(delta_ids[0]) if delta_ids else None
        sample = (ids + delta_ids)[:20]
        got = c.batch([{"id": i, "url": f"me/messages/{mid}", "select": ["id"]} for i, mid in enumerate(sample)])
        same = sum(1 for i, mid in enumerate(sample) if got.get(str(i), {}).get("body", {}).get("id") == mid)
        out["batch_returns_same_ids"] = f"{same}/{len(sample)}"
        out["batch_statuses"] = dict(Counter(str(v["status"]) for v in got.values()))
    except Exception as e:  # noqa: BLE001
        out["delta_or_batch"] = _err(e)
    return out


def _safe_header_name(name: str) -> bool:
    return not name.startswith("x-") or name.startswith(("x-ms-", "x-microsoft-", "x-forefront-", "x-originating"))


def _header_stats(messages: list[dict]) -> dict:
    with_headers = [m for m in messages if m.get("internetMessageHeaders")]
    names: Counter = Counter()
    present: Counter = Counter()
    auth_count: Counter = Counter()
    mech: Counter = Counter()
    starts_with_mech = 0
    for m in with_headers:
        hs = m["internetMessageHeaders"]
        lower = [h.get("name", "").lower() for h in hs]
        names.update(set(lower))
        present.update(n for n in SIGNAL_HEADERS if n in lower)
        auth = [h.get("value", "") for h in hs if h.get("name", "").lower() == "authentication-results"]
        auth_count[str(len(auth))] += 1
        if auth:
            first = auth[0].strip()
            starts_with_mech += bool(_AUTH_RE.match(first))
            for k, v in _AUTH_RE.findall(first):
                mech[f"{k.lower()}={v.lower()}"] += 1
    return {
        "messages": len(messages),
        "with_headers": len(with_headers),
        "avg_headers_per_message": round(sum(len(m["internetMessageHeaders"]) for m in with_headers)
                                         / max(1, len(with_headers)), 1),
        "signal_headers_present": dict(present),
        "authentication_results_headers_per_message": dict(auth_count),
        "first_auth_results_starts_with_mechanism": starts_with_mech,   # no authserv-id prefix
        "first_auth_results_tokens": dict(mech.most_common()),
        # Vendor X- headers could reveal who writes to the user: only Microsoft's are named.
        "header_names_top": [n for n, _ in names.most_common() if _safe_header_name(n)][:40],
        "other_x_header_names": sum(1 for n in names if not _safe_header_name(n)),
    }


def check_headers(c: graph.GraphClient) -> dict:
    """2 and 6. internetMessageHeaders in delta, in a list, and via $batch; Authentication-Results format."""
    out: dict = {}
    try:
        page = c.get("me/mailFolders/inbox/messages/delta", select=["id", "internetMessageHeaders"],
                     prefer=("odata.maxpagesize=10",))
        vals = page.get("value", [])
        out["delta_with_headers"] = {"ok": True, "messages": len(vals),
                                     "with_headers": sum(bool(m.get("internetMessageHeaders")) for m in vals)}
    except Exception as e:  # noqa: BLE001
        out["delta_with_headers"] = _err(e)
    try:
        vals = c.get("me/mailFolders/inbox/messages", select=["id", "internetMessageHeaders"],
                     params={"$top": "10"})["value"]
        out["list_with_headers"] = {"ok": True, "messages": len(vals),
                                    "with_headers": sum(bool(m.get("internetMessageHeaders")) for m in vals)}
    except Exception as e:  # noqa: BLE001
        out["list_with_headers"] = _err(e)

    for folder, n in (("inbox", 40), ("junkemail", 20)):
        try:
            ids = [m["id"] for m in c.get(f"me/mailFolders/{folder}/messages", select=["id"],
                                          params={"$top": str(n), "$orderby": "receivedDateTime desc"})["value"]]
        except graph.GraphError:
            continue
        t0, before = time.monotonic(), c.requests_made
        got = c.batch([{"id": i, "url": f"me/messages/{mid}", "select": ["id", "internetMessageHeaders"]}
                       for i, mid in enumerate(ids)])
        msgs = [v["body"] for v in got.values() if v["status"] == 200]
        stats = _header_stats(msgs)
        stats["batch_seconds"] = round(time.monotonic() - t0, 2)
        stats["http_requests"] = c.requests_made - before
        out[f"batch_headers_{folder}"] = stats
    return out


def check_categories(c: graph.GraphClient) -> dict:
    """3. Categories: how many exist. Renaming is not tried (it would be a write)."""
    try:
        cats = c.get("me/outlook/masterCategories")["value"]
        return {"master_categories": len(cats),
                "display_name_rename": "not tried (write); Graph docs say a category's displayName "
                                       "cannot be changed after it is created"}
    except Exception as e:  # noqa: BLE001
        return {"master_categories": _err(e)}


def check_weblink(c: graph.GraphClient) -> dict:
    """5. webLink format, with every value replaced by its shape."""
    msgs = c.get("me/mailFolders/inbox/messages", select=["id", "webLink"], params={"$top": "1"})["value"]
    if not msgs or not msgs[0].get("webLink"):
        return {"weblink": None}
    m = msgs[0]
    u = urlsplit(m["webLink"])
    params = {}
    for k, v in parse_qsl(u.query, keep_blank_values=True):
        if k.lower() == "itemid":
            params[k] = f"<{_shape(unquote(v))}; equals immutable message id: {unquote(v) == m['id']}>"
        elif re.fullmatch(r"[A-Za-z0-9]{1,20}", v):
            params[k] = v   # short flags like exvsurl=1, viewmodel=ReadMessageItem
        else:
            params[k] = f"<{_shape(v)}>"
    return {"scheme_host_path": f"{u.scheme}://{u.netloc}{u.path}", "query": params,
            "fragment": f"<{_shape(u.fragment)}>" if u.fragment else ""}


def check_message_fields(c: graph.GraphClient) -> dict:
    """Mapping details: read state, importance, flags, categories, Focused/Other, threads (counts only)."""
    out = {}
    for folder, n in (("inbox", 200), ("sentitems", 50)):
        try:
            msgs = c.get(f"me/mailFolders/{folder}/messages", select=META_FIELDS + (["toRecipients"] if folder == "sentitems" else []),
                         params={"$top": str(n), "$orderby": "receivedDateTime desc"})["value"]
        except graph.GraphError as e:
            out[folder] = _err(e)
            continue
        out[folder] = {
            "messages": len(msgs),
            "fields_returned": sorted({k for m in msgs for k in m if not k.startswith("@")}),
            "unread": sum(not m.get("isRead", True) for m in msgs),
            "importance": dict(Counter(m.get("importance", "?") for m in msgs)),
            "flag_status": dict(Counter((m.get("flag") or {}).get("flagStatus", "?") for m in msgs)),
            "with_categories": sum(bool(m.get("categories")) for m in msgs),
            "inference_classification": dict(Counter(m.get("inferenceClassification", "?") for m in msgs)),
            "distinct_conversations": len({m.get("conversationId") for m in msgs}),
        }
        if folder == "sentitems":
            out[folder]["with_to_recipients"] = sum(bool(m.get("toRecipients")) for m in msgs)
    return out


CHECKS = [
    ("1_immutable_ids", check_immutable_ids),
    ("2_6_headers_and_authentication_results", check_headers),
    ("3_categories", check_categories),
    ("4_folders", check_folders),
    ("5_weblink", check_weblink),
    ("extra_message_fields", check_message_fields),
]


def run(c: graph.GraphClient) -> dict:
    report: dict = {}
    for name, fn in CHECKS:
        t0 = time.monotonic()
        try:
            report[name] = fn(c)
        except Exception as e:  # noqa: BLE001 - one failing check must not hide the others
            report[name] = _err(e)
        report[name + "_seconds"] = round(time.monotonic() - t0, 1)
    report["graph_http_requests"] = c.requests_made
    return report
