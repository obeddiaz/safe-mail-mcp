"""Saved rules: evaluated against the local index, they only ever produce a PLAN.

Nothing here talks to a mailbox: run() returns label groups that the server stores as a plan, and
apply_action applies it after the user confirms. In Outlook (one folder per message) adding a label is
a move, so a rule may add at most one folder and the first rule that picks a folder decides.

Two guards hold no matter how a rule is written:
  1. A rule that adds Cleanup or Suspicious never touches mail from addresses the user has written to.
  2. A rule that archives never archives a message whose subject looks like a security notice or a
     login code, or that already carries the Security / Security/Codes label. In Outlook, moving to a
     folder other than Security counts as archiving.
"""

import re
import secrets
import time
from datetime import datetime

from pydantic import BaseModel, Field

from . import providers, query, store
from .sanitize import clean

CODES_RE = query.CODES_RE
SECURITY_RE = query.SECURITY_RE
_GUARD = re.compile(f"{CODES_RE}|{SECURITY_RE}", re.IGNORECASE)

PROTECTED_TARGETS = ("cleanup", "suspicious")      # guard 1: label names (and their sub-labels)
SECURITY_LABELS = ("security", "security/codes")   # guard 2


class Rule(BaseModel):
    id: str | None = Field(None, description="Omit to create; give an existing id to replace that rule")
    name: str = Field(description="Unique name, e.g. 'Jobs/Alerts'")
    priority: int = Field(100, description="Lower runs first. A message claimed by a stop_processing rule is not seen by later rules")
    enabled: bool = True
    filters: query.Filters
    add_labels: list[str] = Field(default_factory=list)
    remove_labels: list[str] = Field(default_factory=list)
    archive: bool = Field(False, description="Remove from inbox")
    mark_read: bool = False
    mark_important: bool = False
    stop_processing: bool = Field(True, description="Later rules skip messages this rule matched, so one message never gets conflicting labels")
    accounts: list[str] | None = Field(None, description="Accounts the rule runs on (e.g. ['gmail']); omit for every account. Label names are looked up in each account")


def applies_to(rule: Rule, account: str) -> bool:
    return rule.accounts is None or account in {a.strip().lower() for a in rule.accounts}


def unsupported_conditions(f: query.Filters, prov: providers.Provider) -> list[str]:
    """Conditions of f (nested too) that this provider cannot evaluate, e.g. Gmail categories elsewhere."""
    out = []
    if f.category and not prov.categories:
        out.append("category (Gmail inbox categories)")
    if f.gmail_query and type(prov).remote_search_ids is providers.Provider.remote_search_ids:
        out.append("gmail_query (Gmail search)")
    for sub in (f.any_of or []) + ([f.exclude] if f.exclude else []):
        out += [x for x in unsupported_conditions(sub, prov) if x not in out]
    return out


# ---------------------------------------------------------------- storage

def save(con, rule: Rule) -> Rule:
    rule = rule.model_copy(update={"name": clean(rule.name, 80)})
    if not rule.name:
        raise ValueError("A rule needs a name.")
    same_name = con.execute("SELECT id FROM rules WHERE name=?", (rule.name,)).fetchone()
    if same_name and same_name["id"] != rule.id:
        if rule.id:
            raise ValueError(f"Another rule is already called '{rule.name}'.")
        rule.id = same_name["id"]  # saving by name replaces that rule
    if rule.id and not con.execute("SELECT 1 FROM rules WHERE id=?", (rule.id,)).fetchone():
        raise ValueError(f"Rule '{clean(rule.id, 40)}' does not exist; omit id to create a new rule.")
    validate(rule)
    now = int(time.time())
    rule.id = rule.id or secrets.token_hex(4)
    spec = rule.model_dump(exclude={"id", "name", "priority", "enabled"}, exclude_none=True)
    con.execute(
        "INSERT INTO rules(id,name,priority,enabled,spec,created,updated) VALUES(?,?,?,?,?,?,?) "
        "ON CONFLICT(id) DO UPDATE SET name=excluded.name, priority=excluded.priority, "
        "enabled=excluded.enabled, spec=excluded.spec, updated=excluded.updated",
        (rule.id, rule.name, rule.priority, int(rule.enabled), store.dumps(spec), now, now),
    )
    con.commit()
    return rule


def _from_row(r) -> Rule:
    return Rule(id=r["id"], name=r["name"], priority=r["priority"], enabled=bool(r["enabled"]),
                **store.loads(r["spec"]))


def load(con, enabled_only: bool = False) -> list[Rule]:
    q = "SELECT * FROM rules" + (" WHERE enabled=1" if enabled_only else "") + " ORDER BY priority, name"
    return [_from_row(r) for r in con.execute(q)]


def get(con, rule_id: str) -> Rule:
    r = con.execute("SELECT * FROM rules WHERE id=? OR name=?", (rule_id, rule_id)).fetchone()
    if not r:
        raise ValueError(f"Rule '{clean(rule_id, 40)}' does not exist; see list_rules.")
    return _from_row(r)


def delete(con, rule_id: str) -> Rule:
    rule = get(con, rule_id)
    con.execute("DELETE FROM rules WHERE id=?", (rule.id,))
    con.commit()
    return rule


def export(con) -> list[dict]:
    """Rules as plain dicts, without ids, ready for import_ on this or another account."""
    return [r.model_dump(exclude={"id"}, exclude_none=True) for r in load(con)]


def import_(con, items: list, replace_existing: bool = False) -> dict:
    """Saves each rule; by default a rule whose name already exists is left as it is.
    Everything is validated before anything is saved."""
    parsed = [r if isinstance(r, Rule) else Rule(**r) for r in items]
    for r in parsed:
        validate(r)
    existing = {r.name.lower() for r in load(con)}
    added, replaced, skipped = [], [], []
    for r in parsed:
        r = r.model_copy(update={"id": None})
        if r.name.lower() in existing:
            if not replace_existing:
                skipped.append(r.name)
                continue
            replaced.append(r.name)
        else:
            added.append(r.name)
        save(con, r)
    return {"added": added, "replaced": replaced, "skipped_existing": skipped}


def validate(rule: Rule) -> None:
    if not (rule.add_labels or rule.remove_labels or rule.archive or rule.mark_read or rule.mark_important):
        raise ValueError("The rule does nothing: give add_labels, remove_labels, archive, mark_read or mark_important.")
    if not rule.filters.model_dump(exclude_none=True):
        raise ValueError("The rule has no filters, so it would match every message.")
    if rule.accounts is not None:
        if not rule.accounts:
            raise ValueError("accounts is empty, so the rule would never run; omit it for every account.")
        for a in rule.accounts:
            providers.get(a)
    _walk_filters(rule.filters)


def _walk_filters(f: query.Filters) -> None:
    if f.subject_regex:
        store.check_regex(f.subject_regex)
    for c in f.category or []:
        if c.strip().lower() not in query.CATEGORIES:
            raise ValueError(f"Unknown category '{clean(c, 40)}'.")
    for sub in (f.any_of or []) + ([f.exclude] if f.exclude else []):
        _walk_filters(sub)


def missing_labels(con, rule: Rule, account: str = "gmail") -> list[str]:
    by_id, by_name = query.label_maps(con, account)
    return [x for x in rule.add_labels + rule.remove_labels if x not in by_id and x.strip().lower() not in by_name]


# ---------------------------------------------------------------- label renames

def _rename_in_filters(f: query.Filters, mapping: dict[str, str]) -> query.Filters:
    upd: dict = {}
    for fld in ("has_label", "not_label"):
        v = getattr(f, fld)
        if v and v.strip().lower() in mapping:
            upd[fld] = mapping[v.strip().lower()]
    if f.any_of:
        upd["any_of"] = [_rename_in_filters(b, mapping) for b in f.any_of]
    if f.exclude:
        upd["exclude"] = _rename_in_filters(f.exclude, mapping)
    return f.model_copy(update=upd)


def rename_label_refs(con, mapping: dict[str, str], dry_run: bool = False, account: str = "gmail") -> list[str]:
    """Replaces label names in saved rules (actions and has_label/not_label conditions, nested too).
    mapping: old name -> new name, case-insensitive on the old side. Returns the rules that change.
    Only rules that run on `account` change (rules shared by several accounts change too)."""
    low = {k.lower(): v for k, v in mapping.items()}
    changed = []
    for r in load(con):
        if not applies_to(r, account):
            continue
        new = r.model_copy(update={
            "add_labels": [low.get(x.lower(), x) for x in r.add_labels],
            "remove_labels": [low.get(x.lower(), x) for x in r.remove_labels],
            "filters": _rename_in_filters(r.filters, low),
        })
        if new.model_dump() != r.model_dump():
            changed.append(r.name)
            if not dry_run:
                save(con, new)
    return changed


def _uses(rule: Rule, low: dict[str, str]) -> bool:
    new = rule.model_copy(update={
        "add_labels": [low.get(x.lower(), x) for x in rule.add_labels],
        "remove_labels": [low.get(x.lower(), x) for x in rule.remove_labels],
        "filters": _rename_in_filters(rule.filters, low),
    })
    return new.model_dump() != rule.model_dump()


def _has_labels(con, account: str) -> bool:
    return con.execute("SELECT 1 FROM labels WHERE account=? LIMIT 1", (account,)).fetchone() is not None


def other_accounts(con, rule: Rule, account: str) -> list[str]:
    """Other synced accounts this rule also runs on (empty: the rule is effectively this account's)."""
    return [a for a in providers.PROVIDERS if a != account and applies_to(rule, a) and _has_labels(con, a)]


def rename_impact(con, mapping: dict[str, str], account: str) -> dict:
    """Which rules a label rename/merge in `account` touches: {"local": [names], "shared": [{rule,
    other_accounts, copy_name}]}. Shared rules also run on another synced account, so the user chooses
    whether the new name applies to both mailboxes or only to this one."""
    low = {k.lower(): v for k, v in mapping.items()}
    taken = {r.name.lower() for r in load(con)}
    out: dict = {"local": [], "shared": []}
    for r in load(con):
        if not applies_to(r, account) or not _uses(r, low):
            continue
        others = other_accounts(con, r, account)
        if not others:
            out["local"].append(r.name)
            continue
        copy = base = clean(f"{r.name} ({account})", 80)
        n = 2
        while copy.lower() in taken:
            copy = clean(f"{base} {n}", 80)
            n += 1
        taken.add(copy.lower())
        out["shared"].append({"rule": r.name, "other_accounts": others, "copy_name": copy})
    return out


def apply_label_renames(con, mapping: dict[str, str], account: str, scope: str | None = None,
                        copy_names: dict[str, str] | None = None) -> dict:
    """Applies a label rename/merge to the saved rules and returns what undo needs.
    scope 'both' (or no shared rule): every rule running on `account` switches to the new names, so
    shared rules stay shared. scope 'this': each shared rule keeps the old names and stops running on
    `account`; a copy with the new names runs only on `account`."""
    low = {k.lower(): v for k, v in mapping.items()}
    split = []
    if scope == "this":
        names = {x["rule"]: x["copy_name"] for x in rename_impact(con, mapping, account)["shared"]}
        names.update({k: v for k, v in (copy_names or {}).items() if k in names})
        for r in load(con):
            if r.name not in names:
                continue
            old_accounts = r.accounts
            keep = [a for a in providers.PROVIDERS if a != account and applies_to(r, a)]
            copy = r.model_copy(update={
                "id": None, "name": names[r.name], "accounts": [account],
                "add_labels": [low.get(x.lower(), x) for x in r.add_labels],
                "remove_labels": [low.get(x.lower(), x) for x in r.remove_labels],
                "filters": _rename_in_filters(r.filters, low),
            })
            if con.execute("SELECT 1 FROM rules WHERE lower(name)=?", (copy.name.lower(),)).fetchone():
                raise ValueError(f"A rule called '{copy.name}' already exists; choose another name for the copy.")
            saved = save(con, copy)
            save(con, r.model_copy(update={"accounts": keep}))
            split.append({"original_id": r.id, "rule": r.name, "old_accounts": old_accounts,
                          "copy_id": saved.id, "copy_name": saved.name})
    changed = rename_label_refs(con, mapping, account=account)
    return {"mapping": mapping, "changed": changed, "split": split, "scope": scope or "both"}


def undo_label_renames(con, record: dict | None, account: str) -> list[str]:
    """Reverts apply_label_renames: copies deleted, originals back on their accounts, names back."""
    if not record or not (record.get("changed") or record.get("split")):
        return []
    out = []
    for sp in record.get("split", []):
        con.execute("DELETE FROM rules WHERE id=?", (sp["copy_id"],))
        row = con.execute("SELECT * FROM rules WHERE id=?", (sp["original_id"],)).fetchone()
        if row:
            save(con, _from_row(row).model_copy(update={"accounts": sp["old_accounts"]}))
        out.append(sp["rule"])
    con.commit()
    back = {new: old for old, new in record["mapping"].items()}
    out += [x for x in rename_label_refs(con, back, account=account) if x not in out]
    return out


# ---------------------------------------------------------------- description

_PRESET_TEXT = {"codes": "subject looks like a login/verification code",
                "security": "subject looks like a security notice (password, new sign-in, security alert, account deletion)"}


def _quote(items) -> str:
    return ", ".join(f'"{x}"' for x in items)


def describe_filters(f: query.Filters) -> str:
    """Plain-language version of a filter, e.g. 'sender domain is a.com AND subject contains "x"'."""
    parts: list[str] = []
    if f.from_addr:
        parts.append(f"sender is {_quote(f.from_addr)}" if len(f.from_addr) > 1 else f'sender is "{f.from_addr[0]}"')
    if f.from_domain:
        parts.append(f"sender domain is {_quote(f.from_domain)} (or a subdomain)")
    if f.subject_contains:
        parts.append(f'subject contains "{f.subject_contains}"')
    if f.subject_any:
        parts.append(f"subject contains any of {_quote(f.subject_any)}")
    if f.subject_preset:
        parts.append(_PRESET_TEXT[f.subject_preset])
    if f.subject_regex:
        preset = next((k for k, v in query.SUBJECT_PRESETS.items() if v == f.subject_regex), None)
        parts.append(_PRESET_TEXT[preset] if preset else f"subject matches the pattern /{f.subject_regex}/")
    if f.has_label:
        parts.append(f'has label "{f.has_label}"')
    if f.not_label:
        parts.append(f'does not have label "{f.not_label}"')
    if f.category:
        parts.append(f"Gmail category is {' or '.join(f.category)}")
    if f.no_user_labels is not None:
        parts.append("has no labels of yours" if f.no_user_labels else "already has one of your labels")
    if f.in_inbox is not None:
        parts.append("is in the inbox" if f.in_inbox else "is archived")
    if f.unread is not None:
        parts.append("is unread" if f.unread else "is read")
    if f.in_spam is not None:
        parts.append("is in Spam" if f.in_spam else "is not in Spam")
    if f.in_trash is not None:
        parts.append("is in Trash" if f.in_trash else "is not in Trash")
    if f.after:
        parts.append(f"date on or after {f.after}")
    if f.before:
        parts.append(f"date before {f.before}")
    if f.has_list_unsubscribe is not None:
        parts.append("has an unsubscribe link (newsletter/marketing)" if f.has_list_unsubscribe else "has no unsubscribe link")
    if f.bulk is not None:
        parts.append("is bulk/automated mail" if f.bulk else "is not bulk mail")
    if f.auth_fail is not None:
        parts.append("FAILS sender authentication (possible spoofing)" if f.auth_fail else "passes sender authentication")
    if f.gmail_query:
        parts.append(f'Gmail search "{f.gmail_query}" finds it')
    if f.ids:
        parts.append(f"is one of {len(f.ids)} specific messages")
    if f.any_of:
        alts = [describe_filters(a) for a in f.any_of]
        parts.append(alts[0] if len(alts) == 1 else "(" + ") OR (".join(alts) + ")")
    text = " AND ".join(parts) or "any message"
    if f.exclude:
        text += f", EXCEPT when {describe_filters(f.exclude)}"
    return text


def describe(con, rule: Rule, account: str = "gmail") -> str:
    prov = providers.get(account)
    actions = []
    if prov.one_folder:
        # Outlook: labels are folders and a message is in one of them.
        if rule.add_labels:
            actions.append(f"move it to folder {_quote(rule.add_labels)}")
        if rule.remove_labels:
            actions.append(f"move it from folder {_quote(rule.remove_labels)} back to the inbox")
    else:
        if rule.add_labels:
            actions.append(f"label it {_quote(rule.add_labels)}")
        if rule.remove_labels:
            actions.append(f"remove label {_quote(rule.remove_labels)}")
    if rule.mark_important:
        actions.append("mark it important")
    if rule.mark_read:
        actions.append("mark it read")
    if prov.one_folder and rule.add_labels:
        pass  # the move already takes it out of the inbox
    elif rule.archive:
        actions.append("move it to Archive" if prov.one_folder else "archive it")
    else:
        actions.append("leave it in the inbox")
    text = f"If {describe_filters(rule.filters)}: {', '.join(actions)}."
    if rule.stop_processing:
        text += " Later rules skip these messages."
    notes = []
    if any(_is_named(x, PROTECTED_TARGETS) for x in rule.add_labels):
        notes.append("never touches senders you have written to")
    moves_out = prov.one_folder and any(x.strip().lower() not in SECURITY_LABELS for x in rule.add_labels)
    if rule.archive or moves_out:
        notes.append("never archives security notices or login codes")
    if rule.accounts is not None:
        notes.append(f"only on {', '.join(rule.accounts)}")
    if not applies_to(rule, account):
        notes.append(f"does not run on {account}")
    else:
        missing = missing_labels(con, rule, account)
        if missing:
            notes.append(f"SKIPPED until these labels exist: {_quote(missing)}")
        elif prov.one_folder:
            n = len(prov.folders_in({query.resolve_label(con, x, account) for x in rule.add_labels}))
            if n > 1:
                notes.append(f"SKIPPED on {prov.display}: a message is in one folder and this rule adds {n}")
    if not rule.enabled:
        notes.append("DISABLED")
    if notes:
        text += " (" + "; ".join(notes) + ")"
    return text


# ---------------------------------------------------------------- evaluation

def correspondents(con, account: str = "gmail") -> set[str]:
    """Exact addresses the user has written to (To/Cc of SENT mail) from this account."""
    out: set[str] = set()
    for (to,) in con.execute(
        "SELECT to_addrs FROM messages WHERE account=? AND instr(labels, ',SENT,')>0", (account,)
    ):
        out.update(a for a in to.split(",") if a)
    return out


def _is_named(name: str | None, names: tuple[str, ...]) -> bool:
    n = (name or "").lower()
    return any(n == x or n.startswith(x + "/") for x in names)


def _since_sql(con, since: str, account: str = "gmail") -> tuple[str, list, str | None]:
    if since == "all":
        return "", [], None
    if since == "last_sync":
        cursor = store.get_state(con, providers.account_key(account, "rules.cursor"))
        if cursor is None:
            return "", [], "Rules have never been applied, so last_sync covers the whole index."
        return " AND m.indexed_at>?", [int(cursor)], None
    try:
        day = int(datetime.strptime(since, "%Y-%m-%d").timestamp())
    except ValueError:
        raise ValueError("since must be 'last_sync', 'all' or a date YYYY-MM-DD.") from None
    return " AND m.date>=?", [day], None


def run(con, since: str = "last_sync", rule_ids: list[str] | None = None, sample: int = 3,
        account: str = "gmail") -> dict:
    """Evaluates the enabled rules on one account and returns {"groups", "report", ...}; changes nothing."""
    prov = providers.get(account)
    account = prov.account
    by_id, _ = query.label_maps(con, account)
    rules = load(con, enabled_only=True)
    if rule_ids:
        wanted = {get(con, r).id for r in rule_ids}
        rules = [r for r in rules if r.id in wanted]
    since_sql, since_params, note = _since_sql(con, since, account)
    corr = correspondents(con, account)
    sec_ids = {lid for lid, n in by_id.items() if n.lower() in SECURITY_LABELS}

    claimed: set[str] = set()
    per_msg: dict[str, dict] = {}
    report, skipped = [], []
    for rule in rules:
        if not applies_to(rule, account):
            if rule_ids:
                skipped.append({"rule": rule.name, "reason": f"the rule does not run on {account} (accounts={rule.accounts})"})
            continue
        unsupported = unsupported_conditions(rule.filters, prov)
        if unsupported:
            skipped.append({"rule": rule.name, "reason": f"{prov.display} cannot evaluate: {', '.join(unsupported)}"})
            continue
        missing = missing_labels(con, rule, account)
        if missing:
            skipped.append({"rule": rule.name, "reason": f"labels do not exist: {missing}; create them with create_labels"})
            continue
        add = {query.resolve_label(con, x, account) for x in rule.add_labels}
        rem = {query.resolve_label(con, x, account) for x in rule.remove_labels}
        folders = prov.folders_in(add)
        if len(folders) > 1:
            skipped.append({"rule": rule.name, "reason": f"{prov.display} keeps a message in one folder; "
                            f"this rule adds {len(folders)}: {[by_id.get(x, x) for x in folders]}"})
            continue
        if rule.archive:
            rem.add("INBOX")
        if rule.mark_read:
            rem.add("UNREAD")
        if rule.mark_important:
            add.add("IMPORTANT")
        protect = any(_is_named(by_id.get(x), PROTECTED_TARGETS) for x in add)
        # In a one-folder mailbox, adding a folder moves the message out of the Inbox: that archives too,
        # unless the folder is a Security one (security mail must be able to go there).
        archives = "INBOX" in rem or bool(folders and not set(folders) & sec_ids)

        w, p = query.where(con, rule.filters, account=account)
        rows = con.execute(
            f"SELECT m.id, m.from_addr, m.subject, m.labels FROM messages m WHERE {w}{since_sql} ORDER BY m.date DESC",
            p + since_params,
        ).fetchall()
        matched = guarded_sender = guarded_security = 0
        for r in rows:
            if r["id"] in claimed:
                continue
            matched += 1
            labels = {x for x in r["labels"].split(",") if x}
            if protect and r["from_addr"] in corr:
                guarded_sender += 1
                continue
            if archives and (labels & sec_ids or _GUARD.search(r["subject"] or "")):
                guarded_security += 1
                continue
            if rule.stop_processing:
                claimed.add(r["id"])
            pm = per_msg.setdefault(r["id"], {"add": set(), "remove": set(), "rules": [], "labels": labels})
            # Earlier (higher-priority) rules win: a later rule cannot undo what an earlier one decided,
            # and in a one-folder mailbox the first rule that picks a folder decides where it goes.
            mine = add - set(folders) if prov.folders_in(pm["add"]) else add
            pm["add"] |= {x for x in mine if x not in pm["remove"]}
            pm["remove"] |= {x for x in rem if x not in pm["add"]}
            pm["rules"].append(rule.name)
        report.append({"rule": rule.name, "rule_id": rule.id, "matched": matched,
                       "skipped_wrote_to_sender": guarded_sender, "skipped_security_subject": guarded_security})

    # Keep only real changes, grouped by identical change so each group is one batchModify.
    groups: dict[tuple, list[str]] = {}
    changed_by_rule: dict[str, list[str]] = {}
    for mid, pm in per_msg.items():
        want_add, want_rem = prov.settle(pm["labels"], pm["add"], pm["remove"])
        add = sorted(want_add - pm["labels"])
        rem = sorted(want_rem & pm["labels"])
        if not add and not rem:
            continue
        groups.setdefault((tuple(add), tuple(rem)), []).append(mid)
        changed_by_rule.setdefault(pm["rules"][0], []).append(mid)

    for item in report:
        ids = changed_by_rule.get(item["rule"], [])
        item["will_change"] = len(ids)
        if ids and sample:
            item["sample"] = _samples(con, ids[:sample], account)
    return {
        "groups": [{"ids": ids, "add": list(a), "remove": list(r)} for (a, r), ids in groups.items()],
        "report": report,
        "skipped_rules": skipped,
        "note": note,
    }


def _samples(con, ids: list[str], account: str = "gmail") -> list[str]:
    q = f"SELECT date, from_addr, subject FROM messages WHERE account=? AND id IN ({','.join('?' * len(ids))}) ORDER BY date DESC"
    return [
        f"{datetime.fromtimestamp(r['date']):%Y-%m-%d} {r['from_addr']} | {clean(r['subject'], 70)}"
        for r in con.execute(q, [account, *ids])
    ]
