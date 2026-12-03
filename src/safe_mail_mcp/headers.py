"""Signals taken from technical headers, shared by every provider (newsletter, bulk, authentication).

`h` maps lower-case header names to their values in message order. Only the first
Authentication-Results counts: the receiving provider (Gmail, Microsoft) puts its own on top, and the
ones further down could be forged by the sender."""

import re

from .sanitize import clean

_AUTH_RE = re.compile(r"\b(spf|dkim|dmarc)=([a-z]+)", re.I)


def signals(h: dict[str, list[str]]) -> dict:
    def first(name):
        return h.get(name, [""])[0]

    auth: dict[str, str] = {}
    for mech, res in _AUTH_RE.findall(first("authentication-results")):
        auth.setdefault(mech.lower(), res.lower())
    prec = first("precedence").strip().lower()
    autosub = first("auto-submitted").strip().lower()
    return dict(
        list_unsubscribe=int(bool(first("list-unsubscribe"))),
        list_id=clean(first("list-id"), 150),
        bulk=int(prec in ("bulk", "list", "junk") or autosub not in ("", "no")),
        spf=auth.get("spf", ""),
        dkim=auth.get("dkim", ""),
        dmarc=auth.get("dmarc", ""),
    )
