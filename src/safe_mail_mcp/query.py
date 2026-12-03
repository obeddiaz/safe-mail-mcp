"""Filters over the local index, shared by search, sender_stats, preview_action and the rules engine."""

import itertools
from datetime import datetime
from typing import Literal

from pydantic import BaseModel, Field

from . import providers, store
from .sanitize import clean

AUTH_FAIL_SQL = "(m.dmarc='fail' OR (m.spf IN ('fail','softfail') AND m.dkim<>'pass'))"
# Gmail's inbox categories: the only ones a filter can name (other providers have none).
CATEGORIES = providers.GmailProvider.categories

# Codes: the user's terms (code, verification, OTP, one-time) only inside phrases that real code
# e-mails use. Bare "code" / "your code" / "verification" match promos, webinars and blog posts.
CODES_RE = (
    r"\b(otp|one[- ]time (pass(word|code)?|code|pin)|"
    r"(security|login|log[- ]in|sign[- ]in|access|confirmation|authentication|2fa|verification|one[- ]time) code|"
    r"\d{4,8} is your( \w+)? code|"
    r"(e-?mail|account|identity|login|sign[- ]in|2-step|two[- ]step|2fa) verification|"
    r"verification (code|required|needed|link|pending)|verify your (e-?mail|account|identity|login)|"
    r"c[oó]digo de (verificaci[oó]n|seguridad|acceso|confirmaci[oó]n)|"
    r"verificaci[oó]n (de|en) dos pasos|verifica tu (correo|cuenta))\b"
)
SECURITY_RE = (
    r"\b(password|contraseña|security alert|alerta de seguridad|new sign[- ]in|"
    r"nuevo inicio de sesi[oó]n|inicio de sesi[oó]n detectado|sign[- ]in (attempt|detected)|"
    r"account deletion|delete your account|eliminaci[oó]n de (tu|la) cuenta)\b"
)
# Named patterns, so a rule can say "looks like a login code" without spelling out the regex.
SUBJECT_PRESETS = {"codes": CODES_RE, "security": SECURITY_RE}

# Gmail search has no regex: the same presets as exact phrases, for Gmail filters. Each phrase must
# match its pattern (tested), so the filter version is a narrower version of the local one.
PRESET_PHRASES = {
    "codes": [
        "otp", "one-time code", "one-time password", "one-time passcode", "one-time pin",
        "verification code", "security code", "login code", "sign-in code", "access code",
        "confirmation code", "authentication code", "2fa code",
        "email verification", "account verification", "identity verification", "2-step verification",
        "two-step verification", "verify your email", "verify your account", "verification required",
        "código de verificación", "código de seguridad", "código de acceso", "código de confirmación",
        "verificación en dos pasos", "verificación de dos pasos", "verifica tu cuenta", "verifica tu correo",
    ],
    "security": [
        "password", "contraseña", "security alert", "alerta de seguridad", "new sign-in", "new sign in",
        "nuevo inicio de sesión", "inicio de sesión detectado", "sign-in attempt", "sign-in detected",
        "account deletion", "delete your account", "eliminación de tu cuenta", "eliminación de la cuenta",
    ],
}


class Filters(BaseModel):
    from_domain: list[str] | None = Field(None, description="Dominios del remitente; incluye subdominios (amazon.com cubre mail.amazon.com)")
    from_addr: list[str] | None = Field(None, description="Direcciones exactas del remitente")
    subject_contains: str | None = Field(None, description="Texto contenido en el asunto (índice local)")
    subject_any: list[str] | None = Field(None, description="Subject contains ANY of these texts (case-insensitive)")
    subject_regex: str | None = Field(None, description="Python regular expression matched against the subject, case-insensitive (local index only; cannot become a Gmail filter)")
    subject_preset: Literal["codes", "security"] | None = Field(None, description="Built-in subject pattern: 'codes' = login/verification codes and OTPs; 'security' = password changes, security alerts, new sign-ins, account deletion (English and Spanish)")
    has_label: str | None = Field(None, description="Nombre o ID de etiqueta que debe tener")
    not_label: str | None = Field(None, description="Nombre o ID de etiqueta que NO debe tener")
    category: list[str] | None = Field(None, description="Gmail inbox category, any of: primary, social, promotions, updates, forums")
    no_user_labels: bool | None = Field(None, description="true: message has no user label; false: it has at least one")
    in_inbox: bool | None = None
    in_spam: bool | None = Field(None, description="Spam and Trash are left out unless asked for: true = only Spam, false = not Spam")
    in_trash: bool | None = Field(None, description="true = only Trash, false = not Trash (Trash is left out unless asked for)")
    unread: bool | None = None
    after: str | None = Field(None, description="Fecha YYYY-MM-DD (inclusive)")
    before: str | None = Field(None, description="Fecha YYYY-MM-DD (exclusiva)")
    has_list_unsubscribe: bool | None = Field(None, description="Tiene encabezado List-Unsubscribe (newsletter/marketing)")
    bulk: bool | None = Field(None, description="Marcado como envío masivo o automático")
    auth_fail: bool | None = Field(None, description="Falló DMARC, o SPF sin DKIM válido (posible suplantación)")
    gmail_query: str | None = Field(None, description="Búsqueda hecha por Gmail con su sintaxis (p.ej. 'factura has:attachment'); busca también en el cuerpo pero solo devuelve IDs, el cuerpo nunca se lee")
    ids: list[str] | None = Field(None, description="IDs de mensajes concretos")
    any_of: "list[Filters] | None" = Field(None, description="Message must match AT LEAST ONE of these nested filters (OR); combined with the other fields by AND")
    exclude: "Filters | None" = Field(None, description="Messages matching this nested filter are left out (e.g. a sender exception)")


Filters.model_rebuild()


def label_maps(con, account: str = "gmail"):
    by_id, by_name = {}, {}
    for r in con.execute("SELECT id, name FROM labels WHERE account=?", (account,)):
        by_id[r["id"]] = r["name"]
        by_name[r["name"].lower()] = r["id"]
    return by_id, by_name


def resolve_label(con, name_or_id: str, account: str = "gmail") -> str:
    by_id, by_name = label_maps(con, account)
    if name_or_id in by_id:
        return name_or_id
    lid = by_name.get(name_or_id.strip().lower())
    if not lid:
        raise ValueError(f"Label '{clean(name_or_id, 80)}' does not exist; create it with create_labels.")
    return lid


def _day(s: str) -> int:
    return int(datetime.strptime(s, "%Y-%m-%d").timestamp())


def _esc_like(s: str) -> str:
    return s.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


_tmp_names = itertools.count()


def where(con, f: Filters | None, include_sent: bool = False, account: str = "gmail") -> tuple[str, list]:
    prov = providers.get(account)
    w = ["m.account=?"]
    p: list = [prov.account]
    if not include_sent:
        w.append("instr(m.labels, ',SENT,')=0 AND instr(m.labels, ',DRAFT,')=0")
    # Spam and Trash are indexed but stay out of searches, stats, rules and plans unless a filter
    # (or a nested one) asks about that folder.
    for fld, lbl in (("in_spam", "SPAM"), ("in_trash", "TRASH")):
        if f is None or not _asks(f, fld):
            w.append(f"instr(m.labels, ',{lbl},')=0")
    if f is None:
        return " AND ".join(w), p
    cw, cp = _conditions(con, f, prov)
    return " AND ".join(w + cw), p + cp


def _asks(f: Filters, fld: str) -> bool:
    """True if f or a nested filter sets `fld` (in_spam / in_trash)."""
    if getattr(f, fld) is not None:
        return True
    return any(_asks(s, fld) for s in (f.any_of or []) + ([f.exclude] if f.exclude else []))


def _conditions(con, f: Filters, prov: providers.Provider) -> tuple[list[str], list]:
    account = prov.account
    w: list[str] = []
    p: list = []
    if f.from_domain:
        parts = []
        for d in f.from_domain:
            d = d.strip().lower().lstrip("@")
            parts.append("(m.from_domain=? OR m.from_domain LIKE ? ESCAPE '\\')")
            p += [d, "%." + _esc_like(d)]
        w.append("(" + " OR ".join(parts) + ")")
    if f.from_addr:
        w.append(f"m.from_addr IN ({','.join('?' * len(f.from_addr))})")
        p += [a.strip().lower() for a in f.from_addr]
    if f.subject_contains:
        w.append("m.subject LIKE ? ESCAPE '\\'")
        p.append("%" + _esc_like(f.subject_contains) + "%")
    if f.subject_any:
        w.append("(" + " OR ".join("m.subject LIKE ? ESCAPE '\\'" for _ in f.subject_any) + ")")
        p += ["%" + _esc_like(s) + "%" for s in f.subject_any]
    if f.subject_regex:
        store.check_regex(f.subject_regex)
        w.append("regexp(?, m.subject)")
        p.append(f.subject_regex)
    if f.subject_preset:
        w.append("regexp(?, m.subject)")
        p.append(SUBJECT_PRESETS[f.subject_preset])
    if f.has_label:
        w.append("instr(m.labels, ?)>0")
        p.append(f",{resolve_label(con, f.has_label, account)},")
    if f.not_label:
        w.append("instr(m.labels, ?)=0")
        p.append(f",{resolve_label(con, f.not_label, account)},")
    if f.category:
        ids = []
        for c in f.category:
            if not prov.categories:
                raise ValueError(f"{prov.display} has no inbox categories; the 'category' filter is Gmail only.")
            cid = prov.categories.get(c.strip().lower())
            if not cid:
                raise ValueError(f"Unknown category '{clean(c, 40)}'; use one of: {', '.join(sorted(set(prov.categories)))}.")
            ids.append(cid)
        w.append("(" + " OR ".join("instr(m.labels, ?)>0" for _ in ids) + ")")
        p += [f",{c}," for c in ids]
    if f.no_user_labels is not None:
        # User label IDs start with the provider's prefix (Gmail "Label_"); system labels are upper-case words.
        w.append(f"instr(m.labels, ?){'=' if f.no_user_labels else '>'}0")
        p.append("," + prov.user_label_prefix)
    for flag, lbl in ((f.in_inbox, "INBOX"), (f.unread, "UNREAD"), (f.in_spam, "SPAM"), (f.in_trash, "TRASH")):
        if flag is not None:
            w.append(f"instr(m.labels, ',{lbl},'){'>' if flag else '='}0")
    if f.after:
        w.append("m.date>=?")
        p.append(_day(f.after))
    if f.before:
        w.append("m.date<?")
        p.append(_day(f.before))
    if f.has_list_unsubscribe is not None:
        w.append("m.list_unsubscribe=?")
        p.append(int(f.has_list_unsubscribe))
    if f.bulk is not None:
        w.append("m.bulk=?")
        p.append(int(f.bulk))
    if f.auth_fail is not None:
        w.append(AUTH_FAIL_SQL if f.auth_fail else f"NOT {AUTH_FAIL_SQL}")

    id_set: set[str] | None = set(f.ids) if f.ids else None
    if f.gmail_query:
        found = prov.remote_search_ids(prov.client(), con, f.gmail_query)
        id_set = found if id_set is None else (id_set & found)
    if id_set is not None:
        # One temp table per filter: nested filters and several rules in one run must not share it.
        t = f"sel_{next(_tmp_names)}"
        con.execute(f"CREATE TEMP TABLE {t}(id TEXT PRIMARY KEY)")
        con.executemany(f"INSERT OR IGNORE INTO {t}(id) VALUES(?)", [(i,) for i in id_set])
        w.append(f"m.id IN (SELECT id FROM {t})")
    if f.any_of:
        alts = []
        for sub in f.any_of:
            sw, sp = _conditions(con, sub, prov)
            alts.append("(" + (" AND ".join(sw) or "1") + ")")
            p += sp
        w.append("(" + " OR ".join(alts) + ")")
    if f.exclude is not None:
        ew, ep = _conditions(con, f.exclude, prov)
        if ew:
            w.append("NOT (" + " AND ".join(ew) + ")")
            p += ep
    return w, p
