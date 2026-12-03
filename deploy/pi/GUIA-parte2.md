# Parte 2: el MCP de correo en la Raspberry Pi

Resultado: `https://mcp-obedcloud.duckdns.org/mcp`, usable desde claude.ai (web, móvil y Claude Desktop),
que solo acepta tokens de tu Pocket ID (login con YubiKey).

```
claude.ai ──HTTPS──▶ NPM ──▶ email-mcp:8000  (verifica el JWT de Pocket ID en cada petición) ──▶ Gmail API / Microsoft Graph
                             email-mcp-sync   (sincroniza las dos cuentas cada 15 min)       ──▶ Gmail API / Microsoft Graph
                                   └── ./data: google_credentials.json, google_token.json,
                                               outlook_token_cache.json, index.sqlite3
```

Outlook se agrega en el paso 11 (mismo servidor, sin cambios en NPM ni Pocket ID).

Requisitos: parte 1 terminada (Pocket ID con YubiKey + cliente OIDC "Claude - Email MCP" con su
Client ID / secret y el grupo `mcp-users`), y el nombre `mcp-obedcloud` creado en DuckDNS.

---

## 1. Esperar a que termine la descarga inicial en el PC

Así no hay que repetir las ~3 horas en el Pi. Comprueba:

```bash
cd "/home/obed/Projects/Email MCP" && uv run email-mcp status    # full_sync_done: true
```

(Si prefieres no esperar, sáltate el índice en el paso 3: el Pi lo descargará solo, a ~4 correos/s.)

## 2. Clonar el proyecto en el Pi

En el Pi (el repo es público, no hace falta llave):

```bash
git clone https://github.com/obeddiaz/safe-mail-mcp.git ~/email-mcp
```

> **Si ya lo habías copiado con `rsync`**, convierte esa carpeta en un clon sin mover nada.
> `.env` y `data/` están en `.gitignore`, así que git no los toca:
>
> ```bash
> cd ~/email-mcp
> ls -la deploy/pi/email-mcp/          # confirma que están .env y data/
> git init -b main
> git remote add origin https://github.com/obeddiaz/safe-mail-mcp.git
> git fetch origin
> git reset --hard origin/main         # el código queda igual a GitHub
> git branch -u origin/main
> git clean -nd                        # muestra lo que sobró de la copia vieja…
> git clean -fd                        # …y lo borra (sin -x nunca toca .env ni data/)
> ```

## 3. Copiar credenciales, token e índice

Desde el PC. Para el índice se hace una copia consistente con `.backup` (no copies el archivo a mano
mientras algo escribe en él):

```bash
B=/tmp/email-mcp-export && mkdir -p $B && chmod 700 $B
cp ~/.config/email-mcp/google_credentials.json ~/.config/email-mcp/google_token.json $B/
sqlite3 ~/.config/email-mcp/index.sqlite3 ".backup '$B/index.sqlite3'"
ssh pi@192.168.50.201 'mkdir -p ~/email-mcp/deploy/pi/email-mcp/data'
scp $B/* pi@192.168.50.201:~/email-mcp/deploy/pi/email-mcp/data/
rm -rf $B
```

En el Pi, dale los archivos al usuario del contenedor (uid 10001) y ciérralos al resto:

```bash
cd ~/email-mcp/deploy/pi/email-mcp
sudo chown -R 10001:10001 data && sudo chmod 700 data && sudo sh -c 'chmod 600 data/*'
```

> El token de Gmail funciona en cualquier máquina. Desde ahora el **Pi es la copia principal**:
> ver el paso 8 para retirar la versión local del PC.

## 4. Configurar y levantar

En el Pi:

```bash
cd ~/email-mcp/deploy/pi/email-mcp
cp .env.example .env && chmod 600 .env
nano .env       # NPM_NETWORK, OIDC_CLIENT_ID (de la parte 1). Deja ALLOWED_SUBJECTS vacío por ahora.
docker compose up -d --build        # la primera vez tarda unos minutos (compila la imagen arm64)
docker compose logs -f              # Ctrl+C para salir
```

Debes ver `email-mcp remoto en https://mcp-obedcloud.duckdns.org/mcp` y, en `email-mcp-sync`,
líneas `sync ok`.

## 5. Proxy Host en Nginx Proxy Manager

`http://192.168.50.201:81` → **Proxy Hosts → Add Proxy Host**

**Details**
- Domain Names: `mcp-obedcloud.duckdns.org`
- Scheme: `http` · Forward Hostname: `email-mcp` · Forward Port: `8000`
- ✅ Block Common Exploits · ✅ Websockets Support

**SSL**: Request a new SSL Certificate · ✅ Force SSL · ✅ HTTP/2 · ✅ HSTS

**Advanced** (el MCP usa respuestas en streaming; sin esto pueden cortarse):
```nginx
proxy_buffering off;
proxy_cache off;
proxy_read_timeout 3600s;
proxy_send_timeout 3600s;
```

Prueba desde el PC (JSON, luego 401, luego 200 y 200):

```bash
curl -s https://mcp-obedcloud.duckdns.org/.well-known/oauth-protected-resource/mcp; echo
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://mcp-obedcloud.duckdns.org/mcp
curl -s -o /dev/null -w '%{http_code}\n' https://mcp-obedcloud.duckdns.org/
curl -s -o /dev/null -w '%{http_code}\n' https://mcp-obedcloud.duckdns.org/privacy
```

`/` y `/privacy` son las páginas públicas (inicio y política de privacidad) que pide Google;
las sirve el mismo contenedor. Solo `/mcp` exige token.

## 6. Agregar el conector en claude.ai

claude.ai → **Settings → Connectors → Add custom connector**
- Name: `Email MCP`
- URL: `https://mcp-obedcloud.duckdns.org/mcp`
- **Advanced settings**: OAuth Client ID y Client Secret de la parte 1.

Al conectar te llevará a Pocket ID → toca la YubiKey → vuelve a Claude.

**El primer intento fallará a propósito** (ALLOWED_SUBJECTS vacío). En el Pi:

```bash
docker compose logs email-mcp | grep "sub="
```

Copia el valor de `sub=...`, ponlo en `ALLOWED_SUBJECTS` en `.env` y aplica:

```bash
docker compose up -d --force-recreate email-mcp
```

Vuelve a conectar en claude.ai. Si el error dice algo de *callback / redirect_uri*, revisa las
Callback URLs del cliente en Pocket ID.

## 7. Probar

En un chat de claude.ai (o Claude Desktop, que usa los mismos conectores):
*"¿Cómo está mi índice de correo?"* → debe responder con los totales.

## 8. Retirar la versión local del PC

Para no tener dos índices distintos:
1. Detén cualquier `email-mcp sync` en el PC.
2. Quita `email-mcp` de `~/.config/Claude/claude_desktop_config.json` (sección `mcpServers`) y reinicia
   Claude Desktop: el conector remoto ya aparece ahí.
3. Opcional: borra `~/.config/email-mcp/index.sqlite3*` del PC (el token puedes conservarlo como respaldo).

## 9. Pantalla de consentimiento de Google

Para que el token de Gmail no caduque cada 7 días, la app debe estar **In production** (en *Testing*
caduca). Google Cloud Console → **Google Auth Platform**:

1. **Branding**
   - Application home page: `https://mcp-obedcloud.duckdns.org/`
   - Application privacy policy link: `https://mcp-obedcloud.duckdns.org/privacy`
   - Authorized domains: `mcp-obedcloud.duckdns.org`
2. **Audience** → *Publish app*. Al ser para uso propio no hace falta pasar la verificación: al
   autorizar verás el aviso "Google hasn't verified this app" → *Advanced* → continuar.
3. Vuelve a autorizar una vez (`email-mcp auth gmail` en el PC) y copia el token nuevo a `data/` en el
   Pi, como en el paso 3.

## 10. Actualizar

```bash
cd ~/email-mcp && git pull && cd deploy/pi/email-mcp && docker compose up -d --build
```

Los cambios de la base de datos (tablas o columnas nuevas) se aplican solos al arrancar. Si una
sincronización estaba a medias, sigue donde quedó (el avance se guarda página a página).

## 11. Outlook (cuenta personal de Microsoft)

El mismo servidor atiende las dos cuentas: un solo contenedor, el mismo `/mcp`, el mismo cliente de
Pocket ID y el mismo conector de claude.ai. **No hay cambios en Nginx Proxy Manager ni en Pocket ID.**
Las herramientas reciben `account="outlook"` (por defecto `"gmail"`).

**1. App en Microsoft Entra** (una vez, en https://entra.microsoft.com → *App registrations* → *New
registration*):
- Supported account types: *Personal Microsoft accounts only*.
- Sin Redirect URI. En *Authentication* → *Advanced settings* → **Allow public client flows: Yes**
  (el inicio de sesión usa un código de dispositivo).
- En *API permissions* (delegados, Microsoft Graph): `User.Read`, `Mail.ReadWrite`,
  `MailboxSettings.ReadWrite` (este último es para las reglas de bandeja de entrada).
- Copia el *Application (client) ID*. No es secreto.

**2. Variables y archivos.** En `.env`: `OUTLOOK_CLIENT_ID=<client id>`. Después de iniciar sesión, en
`data/` aparece `outlook_token_cache.json` (0600) junto a `google_token.json` e `index.sqlite3`. No hay
que copiar nada desde el PC.

**3. Iniciar sesión y primera sincronización:**

```bash
cd ~/email-mcp/deploy/pi/email-mcp
docker compose up -d --build                                  # toma OUTLOOK_CLIENT_ID del .env
docker compose exec email-mcp safe-mail-mcp auth outlook      # muestra una URL y un código: ábrela en cualquier equipo
docker compose logs -f email-mcp-sync                         # sync-loop baja las dos cuentas; verás líneas [outlook]
```

`sync-loop` sincroniza Gmail y Outlook cada 15 minutos; si una cuenta falla (por ejemplo, la sesión de
Microsoft caducó), la otra sigue y el log dice qué comando correr. La primera descarga de Outlook es
larga (decenas de miles de correos) y se puede interrumpir: continúa donde quedó.

**4. Comprobar** (en una conversación nueva de claude.ai, que es cuando aparecen las herramientas
nuevas): `index_status(account="outlook")` debe llegar a `full_sync_done: true` con `indexed` cerca de
`mailbox_total`.

**5. Primeras pruebas de cambios: con UN correo y con UNA regla**, siguiendo los pasos de
`docs/outlook-plan.md` (Handoff notes de M4 y M5).

**Si la sesión de Microsoft caduca** (mucho tiempo sin uso), el log de `email-mcp-sync` lo dice: repite
`docker compose exec email-mcp safe-mail-mcp auth outlook`.

---

## Seguridad

| Capa | Qué hace |
|---|---|
| Pocket ID + YubiKey | Nadie obtiene un token sin tu llave física |
| Verificación del token en el MCP | Firma (JWKS), emisor, audiencia (tu Client ID), vencimiento y `sub` permitido; si falta algo, 401 |
| `ALLOWED_SUBJECTS` | Aunque alguien más tuviera cuenta en Pocket ID, el MCP lo rechaza |
| Contenedor | Usuario sin privilegios, solo lectura, sin capacidades, sin puertos publicados |
| `EMAIL_MCP_REMOTE_WRITE=false` | Opcional: en remoto solo buscar/estadísticas/planes |
| Páginas públicas `/` y `/privacy` | HTML fijo sin scripts ni datos del buzón, con CSP `default-src 'none'` |
| Botón de pánico | Revocar Gmail en https://myaccount.google.com/permissions · revocar Outlook en https://account.live.com/consent/Manage · `docker compose down` |

**Capa extra opcional:** en NPM, *Access Lists* permitiendo solo las IPs de salida de Anthropic
(`160.79.104.0/21`, `153.61.208.0/20`, según https://platform.claude.com/docs/en/api/ip-addresses).
Anthropic no confirma que esa lista cubra los conectores de claude.ai: actívala solo después de que todo
funcione, y si el conector deja de responder, quítala.

**Actualizar** tras cambios en el código: ver el paso 10 (`git pull` y `docker compose up -d --build`).
