"""In-memory stand-in for the Gmail API client, so tests never reach a real mailbox.

Only the calls the server makes are implemented. Every mutating call is recorded in `calls`.
"""

from googleapiclient.errors import HttpError
from httplib2 import Response


class _Req:
    def __init__(self, fn):
        self._fn = fn

    def execute(self):
        return self._fn()


def http_error(status: int, message: str = "") -> HttpError:
    body = ('{"error": {"message": "%s"}}' % message).encode()
    return HttpError(Response({"status": status}), body)


class FakeGmail:
    def __init__(self, labels: dict[str, str] | None = None):
        self.msgs: dict[str, set[str]] = {}  # id -> label ids
        self.label_names: dict[str, str] = {  # id -> name
            "INBOX": "INBOX", "UNREAD": "UNREAD", "IMPORTANT": "IMPORTANT", "SENT": "SENT",
            "TRASH": "TRASH", "SPAM": "SPAM", **(labels or {}),
        }
        self.calls: list[tuple] = []
        self.fail_with: HttpError | None = None
        self.saved_filters: dict[str, dict] = {}

    # chain: svc.users().messages().batchModify(...).execute()
    def users(self):
        return self

    def messages(self):
        return _Messages(self)

    def labels(self):  # noqa: F811 - API method name
        return _Labels(self)

    def settings(self):
        return self

    def filters(self):  # noqa: F811 - API method name
        return _Filters(self)


class _Filters:
    def __init__(self, g: FakeGmail):
        self.g = g

    def list(self, userId):
        return _Req(lambda: {"filter": list(self.g.saved_filters.values())} if self.g.saved_filters else {})

    def create(self, userId, body):
        def run():
            fid = f"F{len(self.g.saved_filters) + 1}"
            self.g.saved_filters[fid] = {"id": fid, **body}
            self.g.calls.append(("filters.create", fid))
            return self.g.saved_filters[fid]
        return _Req(run)

    def delete(self, userId, id):
        def run():
            if id not in self.g.saved_filters:
                raise http_error(404, "Filter not found")
            del self.g.saved_filters[id]
            self.g.calls.append(("filters.delete", id))
            return {}
        return _Req(run)


class _Messages:
    def __init__(self, g: FakeGmail):
        self.g = g

    def batchModify(self, userId, body):
        def run():
            if self.g.fail_with:
                raise self.g.fail_with
            self.g.calls.append(("batchModify", tuple(body["ids"]), tuple(body["addLabelIds"]),
                                 tuple(body["removeLabelIds"])))
            for i in body["ids"]:
                lbls = self.g.msgs.setdefault(i, set())
                lbls |= set(body["addLabelIds"])
                lbls -= set(body["removeLabelIds"])
            return {}
        return _Req(run)


class _Labels:
    def __init__(self, g: FakeGmail):
        self.g = g

    def list(self, userId):
        return _Req(lambda: {"labels": [
            {"id": i, "name": n, "type": "system" if i.isupper() else "user"} for i, n in self.g.label_names.items()
        ]})

    def patch(self, userId, id, body):
        def run():
            if self.g.fail_with:
                raise self.g.fail_with
            self.g.label_names[id] = body["name"]
            self.g.calls.append(("labels.patch", id, body["name"]))
            return {"id": id, "name": body["name"]}
        return _Req(run)

    def create(self, userId, body):
        def run():
            lid = f"Label_{len(self.g.label_names)}"
            self.g.label_names[lid] = body["name"]
            self.g.calls.append(("labels.create", body["name"]))
            return {"id": lid, "name": body["name"]}
        return _Req(run)
