# Parte 1: servidor de identidad (Pocket ID + YubiKey) en la Raspberry Pi

Resultado: `https://auth-obedcloud.duckdns.org` con login **solo por passkey** (tu YubiKey).
Después, el MCP (`https://mcp-obedcloud.duckdns.org`) aceptará solo tokens emitidos aquí.

```
Internet ──443──▶ Nginx Proxy Manager (proxy-npm-1) ──red docker──▶ pocket-id:1411
```

Dominios: `auth-obedcloud.duckdns.org` (Pocket ID) y `mcp-obedcloud.duckdns.org` (MCP), cada uno creado como nombre propio en DuckDNS.

---

## 0. Antes de empezar (seguridad)

- En el **router**, reenvía al Pi **solo los puertos 80 y 443**. Nunca el 81 (panel de NPM),
  el 9000 (Portainer) ni los demás: Docker se salta `ufw`, así que el router es la barrera real.
- Crea el nombre en https://www.duckdns.org y **agrégalo al actualizador de IP** del Pi (la URL de
  actualización acepta varios nombres separados por comas: `domains=obedcloud,auth-obedcloud,mcp-obedcloud`).
  Si no, cuando cambie tu IP pública ese dominio dejará de funcionar. Compruébalo:
  `getent hosts auth-obedcloud.duckdns.org`

## 1. Averiguar la red de Docker de NPM

En el Pi:

```bash
docker inspect -f '{{range $k,$v := .NetworkSettings.Networks}}{{$k}} {{end}}' proxy-npm-1
```

Anota el nombre (por ejemplo `proxy_default`).

## 2. Copiar los archivos al Pi

Desde tu PC:

```bash
cd "/home/obed/Projects/Email MCP"
scp -r deploy/pi/pocket-id pi@192.168.50.201:~/pocket-id
```

## 3. Configurar y levantar Pocket ID

En el Pi:

```bash
cd ~/pocket-id
cp .env.example .env
nano .env        # pon NPM_NETWORK (paso 1) y tu dominio en APP_URL
sed -i "s|ENCRYPTION_KEY=CAMBIAR|ENCRYPTION_KEY=$(openssl rand -base64 32)|" .env
chmod 600 .env
mkdir -p data
docker compose up -d
docker compose logs -f      # Ctrl+C cuando veas que arrancó
```

Comprueba que NPM lo alcanza por la red interna:

```bash
docker exec proxy-npm-1 curl -s -o /dev/null -w '%{http_code}\n' http://pocket-id:1411/.well-known/openid-configuration
# debe imprimir 200
```

Respaldo: guarda `.env` (sobre todo `ENCRYPTION_KEY`) y la carpeta `data/`.
Sin ellos pierdes la configuración y las passkeys registradas.

## 4. Proxy Host en Nginx Proxy Manager

Abre el panel: `http://192.168.50.201:81` → **Hosts → Proxy Hosts → Add Proxy Host**

**Pestaña Details**
- Domain Names: `auth-obedcloud.duckdns.org`
- Scheme: `http`
- Forward Hostname / IP: `pocket-id`
- Forward Port: `1411`
- ✅ Block Common Exploits
- ✅ Websockets Support

**Pestaña SSL**
- SSL Certificate: **Request a new SSL Certificate** (Let's Encrypt)
- ✅ Force SSL  ✅ HTTP/2 Support  ✅ HSTS Enabled
- Acepta los términos → **Save**

**Pestaña Advanced** (opcional, evita errores con cabeceras grandes):
```nginx
proxy_buffer_size 128k;
proxy_buffers 4 256k;
proxy_busy_buffers_size 256k;
```

Prueba desde tu PC:

```bash
curl -s https://auth-obedcloud.duckdns.org/.well-known/openid-configuration | python3 -m json.tool | head
```

## 5. Crear tu usuario con la YubiKey (¡enseguida!)

`/setup` está abierto a cualquiera hasta que exista la primera cuenta: hazlo justo después del paso 4.

1. Abre **`https://auth-obedcloud.duckdns.org/setup`**
2. Crea tu usuario administrador.
3. Al registrar la passkey elige **"llave de seguridad / security key"** y toca la YubiKey.
4. **Registra una segunda llave** (otra YubiKey o una passkey de respaldo) en tu perfil.
   Pocket ID no usa contraseñas: si pierdes la única llave, pierdes el acceso.

## 6. Grupo y cliente OIDC para Claude

En el panel de Pocket ID:

1. **User Groups → Add:** `mcp-users`, y agrégate.
2. **OIDC Clients → Add:**
   - Name: `Claude – Email MCP`
   - Callback URL: la que muestre Claude al crear el conector (probablemente
     `https://claude.ai/api/mcp/auth_callback`; se confirma en la parte 2).
   - **Access → Selected user groups → `mcp-users`** (un cliente nuevo empieza sin grupos: nadie entra).
   - Access token: 60 min. Refresh token: 30 días de inactividad por defecto; bájalo (p.ej. 7 días)
     si quieres que te pida la YubiKey más seguido.
3. Guarda **Client ID** y **Client secret** en tu gestor de contraseñas.

Este paso puede esperar a la parte 2.

---

## Qué queda expuesto y cómo se protege

| Expuesto | Protección |
|---|---|
| Página de login de Pocket ID | Solo passkey (sin contraseñas que adivinar), TLS de NPM, "Block Common Exploits" |
| Contenedor `pocket-id` | Sin puertos publicados: solo accesible desde la red de NPM |
| `/setup` | Se cierra solo al crear la primera cuenta |
| Actualizaciones | `cd ~/pocket-id && docker compose pull && docker compose up -d` |
