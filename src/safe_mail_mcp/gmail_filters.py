"""Turning saved rules into Gmail filters (for the API and for Gmail's XML import format).

Gmail filters only see a message when it arrives, only understand Gmail search syntax, and have no
order: every matching filter applies. So a rule converts only if all of its conditions have a Gmail
search equivalent, and each filter excludes the messages that earlier overlapping rules take first.

Never produced: forwarding, deleting, sending to trash or to spam.
"""

from dataclasses import dataclass, field
from xml.sax.saxutils import quoteattr

from . import query, rules

# Conditions Gmail search cannot express, with the reason shown to the user.
_UNSUPPORTED = {
    "auth_fail": "needs SPF/DKIM/DMARC results, which Gmail search cannot see",
    "has_list_unsubscribe": "needs the List-Unsubscribe header, which Gmail search cannot see",
    "bulk": "needs the Precedence/Auto-Submitted headers, which Gmail search cannot see",
    "subject_regex": "uses a regular expression; Gmail search has none (use subject_preset or subject_any)",
    "ids": "lists specific messages; a filter applies to future mail",
    "in_inbox": "depends on the inbox state, but a filter runs when mail arrives",
    "unread": "depends on read state, but a filter runs when mail arrives",
    "in_spam": "Gmail filters do not act on Spam",
    "in_trash": "Gmail filters do not act on Trash",
    "after": "depends on dates, but a filter runs when mail arrives",
    "before": "depends on dates, but a filter runs when mail arrives",
    "no_user_labels": "depends on labels added later, but a filter runs when mail arrives",
}
# Gmail documents no limit for a filter's search; reports put it between 1500 and 2000 characters.
MAX_QUERY = 1500

# Short, broad words for LEAVING OUT security/code mail. Broader than the exact phrases on purpose:
# leaving out too much only means the filter skips a message, and run_rules handles it locally.
# (The exact phrases in query.PRESET_PHRASES are used where a filter SELECTS mail.)
BROAD_TERMS = {
    "codes": ["code", "código", "codigo", "otp", "one-time", "verification", "verificación", "verify", "verifica"],
    "security": ["password", "contraseña", "security", "seguridad", "sign-in", "sign in", "inicio de sesión",
                 "account deletion", "delete your account", "eliminación"],
}
GUARD = BROAD_TERMS["codes"] + BROAD_TERMS["security"]


@dataclass
class Conversion:
    rule: rules.Rule
    query: str = ""                       # full criteria, including exclusions and guard
    core: str = ""                        # the rule's own conditions (what later filters exclude)
    blockers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blockers


def _q(text: str) -> str:
    """A Gmail search term: bare if it is a single safe word, otherwise a quoted phrase."""
    text = text.replace('"', " ").strip()
    if text and all(c.isalnum() or c in "@.-_+" for c in text):
        return text
    return f'"{text}"'


def _any(op: str, values: list[str]) -> str:
    terms = [_q(v) for v in values]
    return f"{op}:{terms[0]}" if len(terms) == 1 else f"{op}:({' OR '.join(terms)})"


def _grouped(q: str) -> bool:
    """True if q is one parenthesised group, e.g. '(a OR b)' but not '(a) OR (b)'."""
    if not (q.startswith("(") and q.endswith(")")):
        return False
    depth = 0
    for i, ch in enumerate(q):
        depth += ch == "("
        depth -= ch == ")"
        if depth == 0 and i < len(q) - 1:
            return False
    return True


def _neg(q: str) -> str:
    return "-" + (q if _grouped(q) else f"({q})")


def _label_term(name: str) -> str:
    return "label:" + name.strip().lower().replace("/", "-").replace(" ", "-")


def to_query(f: query.Filters, broad_presets: bool = False) -> tuple[str, list[str], list[str]]:
    """(gmail_query, blockers, notes) for one filter, recursively.

    broad_presets=True writes subject presets with BROAD_TERMS: only for queries that are negated."""
    blockers, notes, parts = [], [], []
    for name, why in _UNSUPPORTED.items():
        if getattr(f, name) is not None:
            blockers.append(f"{name}: {why}")
    if f.from_addr:
        parts.append(_any("from", f.from_addr))
    if f.from_domain:
        parts.append(_any("from", [d.strip().lstrip("@") for d in f.from_domain]))
    if f.subject_contains:
        parts.append(_any("subject", [f.subject_contains]))
    if f.subject_any:
        parts.append(_any("subject", f.subject_any))
    if f.subject_preset and broad_presets:
        parts.append(_any("subject", BROAD_TERMS[f.subject_preset]))
    elif f.subject_preset:
        parts.append(_any("subject", query.PRESET_PHRASES[f.subject_preset]))
        notes.append(f"subject_preset '{f.subject_preset}' becomes a list of exact phrases, "
                     "slightly narrower than the local pattern")
    if f.has_label:
        parts.append(_label_term(f.has_label))
    if f.not_label:
        parts.append("-" + _label_term(f.not_label))
    if f.category:
        parts.append(" OR ".join(f"category:{c.strip().lower()}" for c in f.category))
        if len(f.category) > 1:
            parts[-1] = f"({parts[-1]})"
    if f.gmail_query:
        parts.append(f"({f.gmail_query})")
    if f.any_of:
        alts = []
        for sub in f.any_of:
            q, b, n = to_query(sub, broad_presets)
            blockers += b
            notes += n
            alts.append(f"({q})" if q else "")
        parts.append(alts[0] if len(alts) == 1 else "(" + " OR ".join(alts) + ")")
    if f.exclude:
        q, b, n = to_query(f.exclude)  # exclude is negated here: keep it exact so the rule stays narrow
        blockers += b
        notes += n
        if q:
            parts.append(_neg(q))
    return " ".join(p for p in parts if p), blockers, notes


# ---------------------------------------------------------------- overlap between rules

def _within_guard(f: query.Filters) -> bool:
    """True if every message f matches has a security/code subject phrase.

    Archiving filters already leave those out (the guard), so excluding f again is redundant."""
    if f.subject_preset:
        return True
    return bool(f.any_of) and all(_within_guard(b) for b in f.any_of)


def _without_guarded_branches(f: query.Filters) -> query.Filters | None:
    """f minus the any_of branches the guard already covers; None if nothing is left to exclude."""
    if _within_guard(f):
        return None
    if f.any_of:
        kept = [b for b in f.any_of if not _within_guard(b)]
        if len(kept) != len(f.any_of):
            return f.model_copy(update={"any_of": kept})
    return f


def _scope(f: query.Filters) -> set[str] | None:
    """Sender domains a filter can match, or None if it can match any sender."""
    domains = {a.rsplit("@", 1)[-1].lower() for a in f.from_addr or []}
    domains |= {d.strip().lower().lstrip("@") for d in f.from_domain or []}
    if domains:
        return domains
    if f.any_of:
        out: set[str] = set()
        for sub in f.any_of:
            s = _scope(sub)
            if s is None:
                return None
            out |= s
        return out
    return None


def _overlap(a: set[str] | None, b: set[str] | None) -> bool:
    if a is None or b is None:
        return True
    return any(x == y or x.endswith("." + y) or y.endswith("." + x) for x in a for y in b)


def _restrict(f: query.Filters, scope: set[str] | None) -> query.Filters | None:
    """The part of f that can match a sender inside `scope`; None if no part can.

    Exact for leaving mail out of a filter whose own senders are limited to `scope`: senders outside
    it never reach that filter, so listing them in the exclusion changes nothing."""
    if scope is None:
        return f
    upd: dict = {}
    if f.from_addr:
        kept = [a for a in f.from_addr if _overlap({a.rsplit("@", 1)[-1].lower()}, scope)]
        if not kept:
            return None
        upd["from_addr"] = kept
    if f.from_domain:
        kept = [d for d in f.from_domain if _overlap({d.strip().lower().lstrip("@")}, scope)]
        if not kept:
            return None
        upd["from_domain"] = kept
    if f.any_of:
        branches = [b for b in (_restrict(x, scope) for x in f.any_of) if b is not None]
        if not branches:
            return None
        upd["any_of"] = branches
    return f.model_copy(update=upd) if upd else f


# ---------------------------------------------------------------- whole rule set

def convert_all(con) -> list[Conversion]:
    """Converts every saved rule, in priority order, so each filter can defer to earlier rules."""
    done: list[Conversion] = []
    for rule in rules.load(con):
        if not rules.applies_to(rule, "gmail"):
            continue  # a rule limited to other accounts never becomes a Gmail filter
        c = Conversion(rule)
        c.core, c.blockers, notes = to_query(rule.filters)
        c.notes += list(dict.fromkeys(notes))
        if any(rules._is_named(x, rules.PROTECTED_TARGETS) for x in rule.add_labels):
            c.blockers.append("adds Cleanup/Suspicious, which must skip senders you have written to; "
                              "a Gmail filter cannot know that")
        if rule.remove_labels:
            c.notes.append("remove_labels has no filter equivalent and is left out")
        if not c.core:
            c.blockers.append("has no condition Gmail search can express")
        if not rule.enabled:
            c.blockers.append("rule is disabled")
        if c.ok:
            q = c.core
            # No order in Gmail: leave out what earlier, overlapping rules take first.
            scope = _scope(rule.filters)
            cannot_defer = []
            for prev in done:
                if not (prev.rule.enabled and prev.rule.stop_processing):
                    continue
                prev_f = _without_guarded_branches(prev.rule.filters) if rule.archive else prev.rule.filters
                prev_f = _restrict(prev_f, scope) if prev_f is not None else None
                if prev_f is None:
                    continue
                if prev.ok:
                    q += " " + _neg(to_query(prev_f, broad_presets=True)[0])
                else:
                    cannot_defer.append(prev.rule.name)
            if cannot_defer:
                c.notes.append(f"Gmail cannot leave out messages that {', '.join(cannot_defer)} take first "
                               "(those rules cannot become filters), so such messages may also get this filter")
            if rule.archive:
                q += " -" + _any("subject", GUARD)
                c.notes.append("never archives mail whose subject has a security or login-code phrase")
            c.query = q
            if len(q) > MAX_QUERY:
                c.blockers.append(f"the Gmail search would be {len(q)} characters; Gmail's limit is about {MAX_QUERY}")
        done.append(c)
    return done


def action(con, rule: rules.Rule) -> dict:
    """Gmail API filter action (label IDs). Only labels, archive, read and important."""
    add = [query.resolve_label(con, x) for x in rule.add_labels]
    if rule.mark_important:
        add.append("IMPORTANT")
    remove = (["INBOX"] if rule.archive else []) + (["UNREAD"] if rule.mark_read else [])
    out: dict = {}
    if add:
        out["addLabelIds"] = add
    if remove:
        out["removeLabelIds"] = remove
    return out


def report_item(c: Conversion) -> dict:
    item = {"rule": c.rule.name, "can_be_filter": c.ok}
    if c.ok:
        item["gmail_search"] = c.query
    if c.blockers:
        item["why_not"] = c.blockers
    if c.notes:
        item["notes"] = c.notes
    return item


def to_xml(convs: list[Conversion]) -> str:
    """Gmail's filter import format (Settings → Filters and Blocked Addresses → Import filters).

    One label per entry in this format, so a rule with several labels becomes several entries."""
    entries = []
    for c in convs:
        if not c.ok:
            continue
        r = c.rule
        labels = r.add_labels or [None]
        for i, label in enumerate(labels):
            props = [("hasTheWord", c.query)]
            if label:
                props.append(("label", label))
            if i == 0:
                if r.archive:
                    props.append(("shouldArchive", "true"))
                if r.mark_read:
                    props.append(("shouldMarkAsRead", "true"))
                if r.mark_important:
                    props.append(("shouldAlwaysMarkAsImportant", "true"))
            body = "\n".join(f"  <apps:property name={quoteattr(k)} value={quoteattr(v)}/>" for k, v in props)
            entries.append(f"<entry>\n  <category term='filter'></category>\n  <title>{_xml_text(r.name)}</title>\n"
                           f"  <content></content>\n{body}\n</entry>")
    return ("<?xml version='1.0' encoding='UTF-8'?>\n"
            "<feed xmlns='http://www.w3.org/2005/Atom' xmlns:apps='http://schemas.google.com/apps/2006'>\n"
            "<title>Mail Filters</title>\n" + "\n".join(entries) + "\n</feed>\n")


def _xml_text(s: str) -> str:
    return s.replace("&", "&amp;").replace("<", "&lt;").replace(">", "&gt;")
