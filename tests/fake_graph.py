"""An in-memory Outlook mailbox behind a fake HTTP session, for the real GraphClient.

Speaks the parts of Microsoft Graph the sync uses: well-known folder lookups, the folder tree,
per-folder message delta (pages with $skiptoken, delta links with $deltatoken, Prefer
odata.maxpagesize), $batch, GET me/messages/{id} and the master category list. Every message
request is checked for a safe $select and the immutable-id Prefer header. Generic data only.

Writes (the closed list of graph.check_write): PATCH a message's isRead/importance, POST move, create a
child folder, rename a folder. `fail` makes chosen messages fail their writes; `throttle_once` answers
429 the first time a message is written."""

import itertools
import json
from urllib.parse import parse_qs, quote, urlsplit

from safe_mail_mcp import graph

BASE = graph.BASE


class Resp:
    def __init__(self, status=200, body=None, headers=None):
        self.status_code = status
        self._body = body if body is not None else {}
        self.headers = headers or {}
        self.content = json.dumps(self._body).encode()

    def json(self):
        return self._body


def headers_for(auth="spf=pass smtp.mailfrom=shop.example; dkim=pass header.d=shop.example; dmarc=pass action=none",
                unsubscribe="<https://shop.example/u>", list_id="", precedence=""):
    hs = [{"name": "Received", "value": "from mx.example"}]
    if auth is not None:
        hs.append({"name": "Authentication-Results", "value": auth})
    if unsubscribe:
        hs.append({"name": "List-Unsubscribe", "value": unsubscribe})
    if list_id:
        hs.append({"name": "List-Id", "value": list_id})
    if precedence:
        hs.append({"name": "Precedence", "value": precedence})
    return hs


class FakeOutlook:
    def __init__(self, page_size: int = 50):
        self.page_size = page_size
        self.folders: dict[str, dict] = {}
        self.msgs: dict[str, dict] = {}
        self.seq = 0
        self.log: list[tuple[int, str, str, str]] = []   # (seq, folder, "up"|"rm", message id)
        self.categories: list[str] = []
        self.skips: dict[str, list] = {}
        self._keys = itertools.count()
        self.calls: list[dict] = []
        self.expired: set[str] = set()      # folders whose delta token answers 410 once
        self.partial: dict[str, list] = {}   # message id -> only these fields in its next delta item
        self.writes: list[tuple] = []        # (method, path, body) of every write that reached the mailbox
        self.fail: dict[str, tuple[int, str]] = {}   # message id -> (status, code) for its writes
        self.throttle_once: set[str] = set()
        self._new_ids = itertools.count(1)
        self.rules: dict[str, dict] = {}      # inbox messageRules by id
        self.reject_batches_with: set[str] = set()  # a $batch with a write to one of these ids is refused whole
        for wk, name in (("inbox", "Inbox"), ("sentitems", "Sent Items"), ("drafts", "Drafts"),
                         ("junkemail", "Junk Email"), ("deleteditems", "Deleted Items"), ("archive", "Archive"),
                         ("searchfolders", "Search Folders")):
            self.add_folder("F-" + wk, name, wk=wk)
        self.add_folder("F-recoverable", "Recoverable Items Deletions", wk="recoverableitemsdeletions", hidden=True)

    # ---------------------------------------------------------------- mailbox changes

    def add_folder(self, fid, name, parent=None, wk=None, hidden=False):
        self.folders[fid] = {"name": name, "parent": parent, "wk": wk, "hidden": hidden}
        return fid

    def _event(self, folder, kind, mid):
        self.seq += 1
        self.log.append((self.seq, folder, kind, mid))

    def add(self, mid, folder="F-inbox", **fields):
        item = {
            "id": mid, "conversationId": "conv-" + mid, "parentFolderId": folder,
            "receivedDateTime": "2026-11-30T10:00:00Z", "sentDateTime": "2026-11-30T09:59:00Z",
            "isRead": False, "importance": "normal", "categories": [], "inferenceClassification": "other",
            "isDraft": False, "from": {"emailAddress": {"name": "Shop", "address": "News@Shop.example"}},
            "replyTo": [], "toRecipients": [{"emailAddress": {"name": "Me", "address": "me@outlook.example"}}],
            "ccRecipients": [], "subject": "Hello " + mid,
            "webLink": f"https://outlook.live.com/owa/?ItemID=item-{mid}&exvsurl=1&viewmodel=ReadMessageItem",
            "internetMessageHeaders": headers_for(),
        }
        item.update(fields)
        self.msgs[mid] = item
        self._event(folder, "up", mid)

    def update(self, mid, only: list[str] | None = None, **fields):
        self.msgs[mid].update(fields)
        if only is not None:
            self.partial[mid] = only
        self._event(self.msgs[mid]["parentFolderId"], "up", mid)

    def move(self, mid, folder):
        old = self.msgs[mid]["parentFolderId"]
        self.msgs[mid]["parentFolderId"] = folder
        self._event(old, "rm", mid)
        self._event(folder, "up", mid)

    def delete(self, mid):
        item = self.msgs.pop(mid)
        self._event(item["parentFolderId"], "rm", mid)

    def move_folder(self, fid, parent):
        self.folders[fid]["parent"] = parent

    # ---------------------------------------------------------------- HTTP

    def client(self):
        return graph.GraphClient(lambda: "tok", session=self)

    def request(self, method, url, params=None, json=None, headers=None, timeout=None):
        assert 'IdType="ImmutableId"' in (headers or {}).get("Prefer", "")
        self.calls.append({"method": method, "url": url, "params": dict(params or {}), "prefer": headers["Prefer"],
                           "json": json})
        if method == "POST" and url == BASE + "/$batch":
            out = []
            assert len(json["requests"]) <= graph.MAX_BATCH
            # Like Graph: request ids must be unique in a batch, compared without regard to case.
            seen = set()
            for req in json["requests"]:
                if req["id"].lower() in seen:
                    return Resp(400, {"error": {"code": "BadRequest",
                                                "message": f"Request Id {req['id']} has to be unique in a batch."}})
                seen.add(req["id"].lower())
            if any(req["method"] != "GET" and req["url"].split("?")[0].split("/")[3] in self.reject_batches_with
                   for req in json["requests"] if req["url"].startswith("/me/messages/")):
                return Resp(400, {"error": {"code": "BadRequest", "message": "batch refused by the fake"}})
            for req in json["requests"]:
                assert 'IdType="ImmutableId"' in req["headers"]["Prefer"]
                if req["method"] == "GET":
                    status, body = self._get(BASE + req["url"], {}, "")
                else:
                    assert "return=minimal" in req["headers"]["Prefer"]
                    status, body = self._write(req["method"], BASE + req["url"], req["body"])
                out.append({"id": req["id"], "status": status, "body": body})
            return Resp(200, {"responses": out})
        if method in ("PATCH", "POST", "DELETE"):
            status, body = self._write(method, url, json)
            return Resp(status, body)
        assert method == "GET", method
        status, body = self._get(url, params or {}, headers.get("Prefer", ""))
        return Resp(status, body)

    def _folder_id(self, ref):
        return next((f for f, x in self.folders.items() if x["wk"] == ref), ref)

    def _write(self, method, url, body):
        parts = urlsplit(url)
        path = parts.path[len(urlsplit(BASE).path) + 1:]
        seg = path.split("/")
        graph.check_write(method, path, body)   # the client must never send anything else
        if "messageRules" in seg:
            self.writes.append((method, path, body))
            if method == "DELETE":
                return (204, {}) if self.rules.pop(seg[-1], None) else (404, {"error": {"code": "ErrorItemNotFound"}})
            rid = f"R-{next(self._new_ids)}"
            self.rules[rid] = {"id": rid, **body}
            return 201, dict(self.rules[rid])
        if seg[1] == "messages":
            q = parse_qs(parts.query)
            assert q.get("$select") == [graph.WRITE_SELECT], url
            mid = seg[2]
            if mid in self.throttle_once:
                self.throttle_once.discard(mid)
                return 429, {"error": {"code": "TooManyRequests"}}
            if mid in self.fail:
                status, code = self.fail[mid]
                return status, {"error": {"code": code, "message": "refused by the fake"}}
            if mid not in self.msgs:
                return 404, {"error": {"code": "ErrorItemNotFound"}}
            if method == "PATCH":
                self.update(mid, **body)
            else:
                dest = self._folder_id(body["destinationId"])
                if dest not in self.folders:
                    return 404, {"error": {"code": "ErrorItemNotFound"}}
                self.move(mid, dest)
            self.writes.append((method, path, dict(body)))
            return 204, {}
        if method == "POST":   # me/mailFolders/{parent}/childFolders
            parent = self._folder_id(seg[2])
            fid = f"F-new{next(self._new_ids)}"
            self.add_folder(fid, body["displayName"], parent=parent)
            self.writes.append((method, path, dict(body)))
            return 201, {"id": fid, "displayName": body["displayName"]}
        fid = self._folder_id(seg[2])                # PATCH me/mailFolders/{id}
        self.folders[fid]["name"] = body["displayName"]
        self.writes.append((method, path, dict(body)))
        return 200, {}

    def _folder_json(self, fid):
        f = self.folders[fid]
        children = [c for c, x in self.folders.items() if x["parent"] == fid]
        total = sum(1 for m in self.msgs.values() if m["parentFolderId"] == fid)
        return {"id": fid, "displayName": f["name"], "parentFolderId": f["parent"] or "root",
                "childFolderCount": len(children), "totalItemCount": total, "isHidden": f["hidden"]}

    def _page(self, items, prefer, final_link):
        size = self.page_size
        for part in prefer.split(","):
            if part.strip().startswith("odata.maxpagesize="):
                size = min(size, int(part.split("=")[1]))
        first, rest = items[:size], items[size:]
        body = {"value": first}
        if rest:
            key = str(next(self._keys))
            self.skips[key] = [rest, final_link]
            body["@odata.nextLink"] = final_link.split("?")[0] + "?$skiptoken=" + key
        else:
            body["@odata.deltaLink"] = final_link
        return body

    def _item(self, mid):
        item = dict(self.msgs[mid])
        only = self.partial.pop(mid, None)
        if only is not None:
            item = {k: v for k, v in item.items() if k in only or k == "id"}
        return item

    def _get(self, url, params, prefer):
        parts = urlsplit(url)
        q = {k: v[-1] for k, v in parse_qs(parts.query).items()}
        q.update(params)
        path = parts.path[len(urlsplit(BASE).path) + 1:]
        seg = path.split("/")
        if "/messages" in path and "$skiptoken" not in q and "$deltatoken" not in q:
            sel = {f.strip().lower() for f in q.get("$select", "").split(",") if f.strip()}
            assert sel and not sel & graph.FORBIDDEN_FIELDS, f"unsafe message request {url} {q}"
        if path == "me/mailFolders/inbox/messageRules":
            return 200, {"value": [dict(r) for r in self.rules.values()]}
        if path == "me/outlook/masterCategories":
            return 200, {"value": [{"displayName": n} for n in self.categories]}
        if path == "me/mailFolders":
            return 200, {"value": [self._folder_json(f) for f, x in self.folders.items() if x["parent"] is None]}
        if len(seg) == 3 and seg[1] == "mailFolders":
            fid = next((f for f, x in self.folders.items() if x["wk"] == seg[2]), seg[2])
            if fid not in self.folders:
                return 404, {"error": {"code": "ErrorItemNotFound"}}
            return 200, {"id": fid, "displayName": self.folders[fid]["name"]}
        if len(seg) == 4 and seg[3] == "childFolders":
            parent = self._folder_id(seg[2])
            return 200, {"value": [self._folder_json(f) for f, x in self.folders.items() if x["parent"] == parent]}
        if len(seg) == 3 and seg[1] == "messages":
            if seg[2] not in self.msgs:
                return 404, {"error": {"code": "ErrorItemNotFound"}}
            return 200, dict(self.msgs[seg[2]])
        if len(seg) == 5 and seg[3] == "messages" and seg[4] == "delta":
            fid = seg[2]
            if "$skiptoken" in q:
                rest, final = self.skips.pop(q["$skiptoken"])
                return 200, self._page(rest, prefer, final)
            if fid not in self.folders:
                return 404, {"error": {"code": "ErrorItemNotFound"}}
            final = f"{BASE}/me/mailFolders/{quote(fid)}/messages/delta?$deltatoken={self.seq}"
            if "$deltatoken" in q:
                if fid in self.expired:
                    self.expired.discard(fid)
                    return 410, {"error": {"code": "SyncStateNotFound", "message": "resync"}}
                since = int(q["$deltatoken"])
                last: dict[str, str] = {}
                for seq, f, kind, mid in self.log:
                    if seq > since and f == fid:
                        last[mid] = kind
                items = []
                for mid, kind in last.items():
                    if kind == "up" and mid in self.msgs and self.msgs[mid]["parentFolderId"] == fid:
                        items.append(self._item(mid))
                    else:
                        items.append({"id": mid, "@removed": {"reason": "deleted"}})
                return 200, self._page(items, prefer, final)
            items = [self._item(m) for m, x in sorted(self.msgs.items()) if x["parentFolderId"] == fid]
            return 200, self._page(items, prefer, final)
        raise AssertionError(f"unexpected Graph request {url}")
