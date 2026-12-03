"""Modo remoto: MCP por HTTP (streamable-http) protegido con OAuth (tokens JWT de Pocket ID).

Cada petición debe traer `Authorization: Bearer <token>`. El token se acepta solo si:
  - su firma es válida según las claves públicas (JWKS) del emisor configurado,
  - `iss` es exactamente OIDC_ISSUER,
  - `aud` es el client ID de Claude en Pocket ID (o la URL pública de este MCP),
  - no está vencido,
  - `sub` está en ALLOWED_SUBJECTS (si la lista está vacía se rechaza todo: falla cerrado).

Configuración (variables de entorno):
  EMAIL_MCP_PUBLIC_URL   https://mcp-obedcloud.duckdns.org   (sin barra final)
  OIDC_ISSUER            https://auth-obedcloud.duckdns.org
  OIDC_CLIENT_ID         client ID del cliente "Claude - Email MCP" en Pocket ID
  ALLOWED_SUBJECTS       IDs de usuario (claim `sub`) permitidos, separados por comas
  EMAIL_MCP_REMOTE_WRITE true/false: exponer create_labels/apply_action/undo_action (default true)
  PORT                   puerto interno (default 8000)
"""

import logging
import os
import sys
from importlib.resources import files
from urllib.parse import urlparse

import anyio
import jwt
from mcp.server.auth.provider import AccessToken
from mcp.server.auth.settings import AuthSettings
from mcp.server.transport_security import TransportSecuritySettings
from starlette.requests import Request
from starlette.responses import HTMLResponse

from .server import build_server

log = logging.getLogger("safe_mail_mcp.remote")
ALGORITHMS = ["RS256", "RS384", "RS512", "ES256", "ES384", "PS256", "EdDSA"]


def _env(name: str, default: str | None = None) -> str:
    v = os.environ.get(name, default)
    if not v:
        sys.exit(f"Falta la variable de entorno {name}")
    return v.strip()


class JWTVerifier:
    def __init__(self, issuer: str, audiences: list[str], allowed_subjects: set[str], resource: str):
        self.issuer = issuer
        self.audiences = audiences
        self.allowed = allowed_subjects
        self.resource = resource
        self.jwks = jwt.PyJWKClient(f"{issuer}/.well-known/jwks.json", cache_keys=True, lifespan=3600)

    async def verify_token(self, token: str) -> AccessToken | None:
        try:
            key = await anyio.to_thread.run_sync(self.jwks.get_signing_key_from_jwt, token)
            claims = jwt.decode(
                token,
                key.key,
                algorithms=ALGORITHMS,
                audience=self.audiences,
                issuer=self.issuer,
                leeway=30,
                options={"require": ["exp", "iss", "sub", "aud"]},
            )
        except jwt.PyJWTError as e:
            log.warning("Token rechazado: %s", e)
            return None
        except Exception as e:  # JWKS inaccesible, etc.: fallar cerrado
            log.error("No se pudo verificar el token: %s", e)
            return None

        sub = claims["sub"]
        if sub not in self.allowed:
            log.warning(
                "Token válido pero el usuario sub=%s no está en ALLOWED_SUBJECTS. "
                "Si eres tú, agrega ese valor a ALLOWED_SUBJECTS y reinicia.", sub,
            )
            return None

        aud = claims["aud"]
        auds = aud if isinstance(aud, list) else [aud]
        return AccessToken(
            token=token,
            client_id=str(claims.get("client_id") or claims.get("azp") or auds[0]),
            scopes=str(claims.get("scope", "")).split(),
            expires_at=int(claims["exp"]),
            resource=self.resource if self.resource in auds else None,
            subject=sub,
        )


# Public pages (home and privacy policy) for Google's OAuth consent screen. Static, no scripts,
# nothing from the mailbox: only /mcp needs a token.
PAGE_HEADERS = {
    "Content-Security-Policy": "default-src 'none'; style-src 'unsafe-inline'; base-uri 'none'; form-action 'none'; frame-ancestors 'none'",
    "X-Content-Type-Options": "nosniff",
    "Referrer-Policy": "no-referrer",
    "Cache-Control": "public, max-age=3600",
}


def add_site_routes(server) -> None:
    site = files("safe_mail_mcp") / "site"
    pages = {"/": "index.html", "/privacy": "privacy.html", "/privacy.html": "privacy.html"}
    for path, name in pages.items():
        html = (site / name).read_text(encoding="utf-8")

        async def page(request: Request, html: str = html) -> HTMLResponse:
            return HTMLResponse(html, headers=PAGE_HEADERS)

        server.custom_route(path, methods=["GET", "HEAD"], name=f"page:{path}")(page)


def main() -> None:
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    public = _env("EMAIL_MCP_PUBLIC_URL").rstrip("/")
    issuer = _env("OIDC_ISSUER").rstrip("/")
    client_id = _env("OIDC_CLIENT_ID")
    allowed = {s.strip() for s in os.environ.get("ALLOWED_SUBJECTS", "").split(",") if s.strip()}
    allow_write = os.environ.get("EMAIL_MCP_REMOTE_WRITE", "true").lower() in ("1", "true", "yes")
    port = int(os.environ.get("PORT", "8000"))
    resource = f"{public}/mcp"
    host = urlparse(public).hostname

    if not allowed:
        log.warning(
            "ALLOWED_SUBJECTS está vacío: se rechazarán TODOS los tokens. Conéctate una vez desde Claude, "
            "busca 'sub=' en estos logs y agrega ese valor."
        )

    server = build_server(
        allow_write=allow_write,
        # JWTVerifier already checks the audience (client ID or this server's URL), so the SDK's own
        # resource check stays off; set explicitly so an SDK upgrade does not change the default.
        auth=AuthSettings(issuer_url=issuer, resource_server_url=resource, validate_token_resource=False),
        token_verifier=JWTVerifier(issuer, [client_id, resource, public], allowed, resource),
    )
    add_site_routes(server)
    log.info("email-mcp remoto en %s (escritura %s)", resource, "habilitada" if allow_write else "deshabilitada")
    anyio.run(
        lambda: server.run_streamable_http_async(
            host="0.0.0.0",
            port=port,
            transport_security=TransportSecuritySettings(
                allowed_hosts=[host, f"{host}:*"],
                allowed_origins=["https://claude.ai", "https://claude.com"],
            ),
        )
    )
