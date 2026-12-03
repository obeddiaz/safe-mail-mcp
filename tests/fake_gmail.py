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
        self.labels: dict[str, str] = {      # id -> name
            "INBOX": "INBOX", "UNREAD": "UNREAD", "IMPORTANT": "IMPORTANT", "SENT": "SENT",
            "TRASH": "TRASH", "SPAM": "SPAM", **(labels or {}),
        }
        self.calls: list[tuple] = []
        self.fail_with: HttpError | None = None

    # chain: svc.users().messages().batchModify(...).execute()
    def users(self):
        return self

    def messages(self):
        return _Messages(self)

    def labels(self):  # noqa: F811 - API method name
        return _Labels(self)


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
            {"id": i, "name": n, "type": "system" if i.isupper() else "user"} for i, n in self.g.labels.items()
        ]})

    def create(self, userId, body):
        def run():
            lid = f"Label_{len(self.g.labels)}"
            self.g.labels[lid] = body["name"]
            self.g.calls.append(("labels.create", body["name"]))
            return {"id": lid, "name": body["name"]}
        return _Req(run)
