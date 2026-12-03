"""Turning saved rules into Outlook inbox rules (Microsoft Graph `messageRule`).

Outlook rules run when mail arrives in the Inbox, in `sequence` order, and a rule can stop the ones after
it (`stopProcessingRules`), so the saved rules' priority carries over directly (unlike Gmail filters).
What does not carry over:
  * Inside one predicate a list means OR (any of the strings); different predicates are ANDed. So a
    rule converts only if each kind of condition appears once, and `any_of` only if every branch is the
    same single kind of condition (then the lists are merged).
  * Only conditions an incoming message can be tested on with substrings: sender, subject, a header.
  * Labels are folders: the action is `moveToFolder` (the rule's one folder, or Archive when it archives),
    plus `markAsRead` / `markImportance`. Never delete, forward, redirect, or move to Deleted Items / Junk.
  * The guards: a rule adding Cleanup/Suspicious cannot know whom the user wrote to, so it does not
    convert; a rule that takes mail out of the Inbox (archive, or a folder other than Security) gets the
    security/code subject words as an exception. Because how Outlook combines several exception
    predicates is not verified, an archiving rule whose own exception is not about the subject does not
    convert (the guard must hold on its own).
"""

from dataclasses import dataclass, field

from . import gmail_filters, providers, query, rules, store

ACCOUNT = "outlook"

_UNSUPPORTED = {
    "auth_fail": "needs SPF/DKIM/DMARC results, which an Outlook rule cannot read",
    "bulk": "needs the Precedence/Auto-Submitted values, which an Outlook rule cannot compare",
    "subject_regex": "uses a regular expression; Outlook rules only match words (use subject_preset or subject_any)",
    "ids": "lists specific messages; a rule applies to future mail",
    "unread": "depends on read state, but a rule runs when mail arrives",
    "in_spam": "Outlook inbox rules do not act on Junk Email",
    "in_trash": "Outlook inbox rules do not act on Deleted Items",
    "after": "depends on dates, but a rule runs when mail arrives",
    "before": "depends on dates, but a rule runs when mail arrives",
    "no_user_labels": "depends on folders, but a rule runs when mail arrives in the Inbox",
    "has_label": "depends on folders, but a rule runs when mail arrives in the Inbox",
    "not_label": "depends on folders, but a rule runs when mail arrives in the Inbox",
    "category": "Gmail inbox categories do not exist in Outlook",
    "gmail_query": "is a Gmail search",
}
GUARD = gmail_filters.GUARD   # broad security/code words: leaving out too much only means run_rules does it
MAX_SEQUENCE = 2_000_000


@dataclass
class Conversion:
    rule: rules.Rule
    body: dict = field(default_factory=dict)       # the messageRule to create
    blockers: list[str] = field(default_factory=list)
    notes: list[str] = field(default_factory=list)

    @property
    def ok(self) -> bool:
        return not self.blockers


def _merge(into: dict, more: dict, blockers: list[str]) -> None:
    for k, v in more.items():
        if k in into:
            blockers.append(f"two conditions of the same kind ({k}) must both hold, but an Outlook rule reads a "
                            "list as 'any of'")
        else:
            into[k] = v


def predicates(f: query.Filters) -> tuple[dict, dict, list[str], list[str]]:
    """(conditions, exceptions, blockers, notes) for one filter."""
    cond: dict = {}
    exc: dict = {}
    blockers: list[str] = []
    notes: list[str] = []
    for name, why in _UNSUPPORTED.items():
        if getattr(f, name) is not None:
            blockers.append(f"{name}: {why}")
    if f.in_inbox is False:
        blockers.append("in_inbox=false: an inbox rule only sees mail arriving in the Inbox")
    elif f.in_inbox:
        notes.append("in_inbox is always true for an inbox rule")
    if f.from_addr:
        _merge(cond, {"fromAddresses": [{"emailAddress": {"address": a.strip().lower()}} for a in f.from_addr]},
               blockers)
    if f.from_domain:
        doms = [d.strip().lower().lstrip("@") for d in f.from_domain]
        _merge(cond, {"senderContains": [f"@{d}" for d in doms] + [f".{d}" for d in doms]}, blockers)
        notes.append("sender domains become 'sender contains @domain or .domain' (subdomains included, as "
                     "locally; Outlook also matches those words in the sender's name)")
    subj = []
    if f.subject_contains:
        subj.append([f.subject_contains])
    if f.subject_any:
        subj.append(list(f.subject_any))
    if f.subject_preset:
        subj.append(list(query.PRESET_PHRASES[f.subject_preset]))
        notes.append(f"subject_preset '{f.subject_preset}' becomes a list of exact phrases, slightly narrower "
                     "than the local pattern")
    for s in subj:
        _merge(cond, {"subjectContains": s}, blockers)
    if f.has_list_unsubscribe is True:
        _merge(cond, {"headerContains": ["List-Unsubscribe"]}, blockers)
        notes.append("has_list_unsubscribe becomes 'a header contains List-Unsubscribe'")
    elif f.has_list_unsubscribe is False:
        _merge(exc, {"headerContains": ["List-Unsubscribe"]}, blockers)
    if f.any_of:
        merged, why = _merge_any_of(f.any_of)
        if why:
            blockers.append(why)
        else:
            _merge(cond, merged, blockers)
    if f.exclude:
        ec, ee, eb, en = predicates(f.exclude)
        blockers += eb
        notes += en
        if ee:
            blockers.append("an exception inside an exception cannot be expressed")
        elif len(ec) > 1:
            blockers.append("the exception combines several kinds of conditions; an Outlook rule cannot require "
                            "all of them for the exception")
        else:
            _merge(exc, ec, blockers)
    return cond, exc, blockers, notes


def _merge_any_of(branches: list[query.Filters]) -> tuple[dict, str | None]:
    out: dict = {}
    for b in branches:
        c, e, bl, _ = predicates(b)
        if bl or e or len(c) != 1:
            return {}, ("any_of: Outlook rules can only say 'any of' within one kind of condition (e.g. several "
                        "senders), not between different kinds")
        (k, v), = c.items()
        if out and k not in out:
            return {}, "any_of: the branches use different kinds of conditions; an Outlook rule cannot OR them"
        out.setdefault(k, [])
        out[k] += [x for x in v if x not in out[k]]
    return out, None


def _folder_id(con, label: str) -> str | None:
    """Graph id of a custom folder label (refusing Junk/Deleted Items sub-folders)."""
    folders = store.loads(store.get_state(con, "outlook.folders") or "{}")
    if label.startswith(providers.OutlookProvider.user_label_prefix):
        fid = label[len(providers.OutlookProvider.user_label_prefix):]
        f = folders.get(fid)
        if f and not f.get("wk") and not {"SPAM", "TRASH"} & set(f.get("labels", [])):
            return fid
    return None


def _archive_id(con) -> str | None:
    folders = store.loads(store.get_state(con, "outlook.folders") or "{}")
    return next((fid for fid, f in folders.items() if f.get("wk") == "archive"), None)


def convert(con, rule: rules.Rule) -> Conversion:
    c = Conversion(rule)
    if not rules.applies_to(rule, ACCOUNT):
        c.blockers.append(f"the rule does not run on Outlook (accounts={rule.accounts})")
        return c
    if not rule.enabled:
        c.blockers.append("rule is disabled")
    cond, exc, blockers, notes = predicates(rule.filters)
    c.blockers += blockers
    c.notes += list(dict.fromkeys(notes))
    if not cond:
        c.blockers.append("has no condition an Outlook rule can express")
    if any(rules._is_named(x, rules.PROTECTED_TARGETS) for x in rule.add_labels):
        c.blockers.append("adds Cleanup/Suspicious, which must skip senders you have written to; an Outlook "
                          "rule cannot know that")

    actions: dict = {}
    by_id, by_name = query.label_maps(con, ACCOUNT)
    folders = []
    for name in rule.add_labels:
        lid = name if name in by_id else by_name.get(name.strip().lower())
        if not lid:
            c.blockers.append(f"folder '{name}' does not exist in Outlook; create it with create_labels")
        elif lid == "IMPORTANT":
            actions["markImportance"] = "high"
        else:
            folders.append((lid, by_id.get(lid, name)))
    if len(folders) > 1:
        c.blockers.append("adds more than one folder; an Outlook message is in one folder")
    moves_out = False
    if folders and len(folders) == 1:
        fid = _folder_id(con, folders[0][0])
        if not fid:
            c.blockers.append(f"'{folders[0][1]}' is not a folder a rule may move mail to")
        else:
            actions["moveToFolder"] = fid
            moves_out = folders[0][1].strip().lower() not in rules.SECURITY_LABELS
    elif rule.archive:
        aid = _archive_id(con)
        if not aid:
            c.blockers.append("the Archive folder is not known yet; sync Outlook first")
        else:
            actions["moveToFolder"] = aid
            moves_out = True
    if rule.mark_read:
        actions["markAsRead"] = True
    if rule.mark_important:
        actions["markImportance"] = "high"
    if rule.remove_labels:
        c.notes.append("remove_labels has no rule equivalent (new mail is in the Inbox) and is left out")
    if not actions:
        c.blockers.append("does nothing an Outlook rule can do (move, mark read, mark important)")
    if rule.stop_processing:
        actions["stopProcessingRules"] = True

    if moves_out:
        # The security guard. Merged with the rule's own exception only when both are about the subject.
        if exc and set(exc) != {"subjectContains"}:
            c.blockers.append("takes mail out of the Inbox and has an exception that is not about the subject: "
                              "the security/code guard must be the only kind of exception")
        else:
            words = exc.get("subjectContains", [])
            exc["subjectContains"] = words + [w for w in GUARD if w not in words]
            c.notes.append("never moves mail whose subject has a security or login-code word out of the Inbox")
    if c.ok:
        c.body = {
            "displayName": f"safe-mail-mcp: {rule.name}"[:255],
            "sequence": max(1, min(rule.priority, MAX_SEQUENCE)),
            "isEnabled": True,
            "conditions": cond,
            "actions": actions,
        }
        if exc:
            c.body["exceptions"] = exc
    return c


def convert_all(con) -> list[Conversion]:
    return [convert(con, r) for r in rules.load(con) if rules.applies_to(r, ACCOUNT)]


def report_item(c: Conversion, by_id: dict | None = None) -> dict:
    item = {"rule": c.rule.name, "can_be_outlook_rule": c.ok}
    if c.ok:
        item["outlook_rule"] = describe(c.body, by_id or {})
    if c.blockers:
        item["why_not"] = c.blockers
    if c.notes:
        item["notes"] = c.notes
    return item


def describe(body: dict, by_id: dict) -> dict:
    """The messageRule in readable form (folder names instead of ids)."""
    acts = dict(body["actions"])
    if "moveToFolder" in acts:
        fid = acts["moveToFolder"]
        acts["moveToFolder"] = by_id.get(providers.OutlookProvider.user_label_prefix + fid, "Archive")
    return {"order": body["sequence"], "if": body["conditions"], "except_if": body.get("exceptions", {}),
            "then": acts}
