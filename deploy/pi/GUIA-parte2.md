# Parte 2: el MCP de correo en la Raspberry Pi

Resultado: `https://mcp-obedcloud.duckdns.org/mcp`, usable desde claude.ai (web, móvil y Claude Desktop),
que solo acepta tokens de tu Pocket ID (login con YubiKey).

```
claude.ai ──HTTPS──▶ NPM ──▶ email-mcp:8000  (verifica el JWT de Pocket ID en cada petición) ──▶ Gmail API
                             email-mcp-sync   (sincroniza cada 15 min)                       ──▶ Gmail API
                                   └── ./data: google_credentials.json, google_token.json, index.sqlite3
```

Requisitos: parte 1 terminada (Pocket ID con YubiKey + cliente OIDC "Claude - Email MCP" con su
Client ID / secret y el grupo `mcp-users`), y el nombre `mcp-obedcloud` creado en DuckDNS.

---

## 1. Esperar a que termine la descarga inicial en el PC

Así no hay que repetir las ~3 horas en el Pi. Comprueba:

```bash
cd "/home/obed/Projects/Email MCP" && uv run email-mcp status    # full_sync_done: true
```

(Si prefieres no esperar, sáltate el índice en el paso 3: el Pi lo descargará solo, a ~4 correos/s.)

## 2. Copiar el proyecto al Pi

Desde el PC:

```bash
cd "/home/obed/Projects/Email MCP"
rsync -av --exclude .venv --exclude __pycache__ --exclude 'deploy/pi/*/data' --exclude '*.sqlite3*' \
  ./ pi@192.168.50.201:~/email-mcp/
```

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

Prueba desde el PC (debe responder JSON y luego 401):

```bash
curl -s https://mcp-obedcloud.duckdns.org/.well-known/oauth-protected-resource/mcp; echo
curl -s -o /dev/null -w '%{http_code}\n' -X POST https://mcp-obedcloud.duckdns.org/mcp
```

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

---

## Seguridad

| Capa | Qué hace |
|---|---|
| Pocket ID + YubiKey | Nadie obtiene un token sin tu llave física |
| Verificación del token en el MCP | Firma (JWKS), emisor, audiencia (tu Client ID), vencimiento y `sub` permitido; si falta algo, 401 |
| `ALLOWED_SUBJECTS` | Aunque alguien más tuviera cuenta en Pocket ID, el MCP lo rechaza |
| Contenedor | Usuario sin privilegios, solo lectura, sin capacidades, sin puertos publicados |
| `EMAIL_MCP_REMOTE_WRITE=false` | Opcional: en remoto solo buscar/estadísticas/planes |
| Botón de pánico | Revocar Gmail en https://myaccount.google.com/permissions · `docker compose down` |

**Capa extra opcional:** en NPM, *Access Lists* permitiendo solo las IPs de salida de Anthropic
(`160.79.104.0/21`, `153.61.208.0/20`, según https://platform.claude.com/docs/en/api/ip-addresses).
Anthropic no confirma que esa lista cubra los conectores de claude.ai: actívala solo después de que todo
funcione, y si el conector deja de responder, quítala.

**Actualizar** tras cambios en el código: repite el `rsync` del paso 2 y `docker compose up -d --build`.
