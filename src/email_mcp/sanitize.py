"""Limpieza de texto controlado por terceros (asunto, nombre del remitente, etc.).

Estos valores los escribe quien envía el correo, así que pueden contener intentos de
inyección de prompts. Aquí se eliminan caracteres invisibles/de control y se recortan;
el modelo además recibe la advertencia de tratarlos como datos y no como instrucciones.
"""

import re
import unicodedata
from email.header import decode_header, make_header

_WS = re.compile(r"\s+")
# Cc: control, Cf: formato (zero-width, bidi overrides), Co: uso privado, Cs: surrogates, Cn: sin asignar
_DROP = {"Cf", "Co", "Cs", "Cn"}


def decode_mime(value: str) -> str:
    if value and "=?" in value:
        try:
            return str(make_header(decode_header(value)))
        except Exception:
            return value
    return value or ""


def clean(value, max_len: int = 150) -> str:
    if not value:
        return ""
    v = unicodedata.normalize("NFKC", decode_mime(str(value)))
    out = []
    for ch in v:
        cat = unicodedata.category(ch)
        if cat == "Cc":
            out.append(" ")
        elif cat not in _DROP:
            out.append(ch)
    v = _WS.sub(" ", "".join(out)).strip()
    if len(v) > max_len:
        v = v[: max_len - 1] + "…"
    return v
