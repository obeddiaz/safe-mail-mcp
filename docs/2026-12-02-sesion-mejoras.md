# Sesión del 2 de diciembre de 2026: mejoras al MCP de correo

Registro de lo que se cambió en esta sesión, qué cubre cada cambio, qué se decidió y qué queda
pendiente. El detalle técnico de cada paso está en su commit (`git show <commit>`).

## Punto de partida

- Servidor MCP de Gmail (`email-mcp`), solo metadatos, con índice local en SQLite, desplegado en una
  Raspberry Pi con Docker, Nginx Proxy Manager y Pocket ID.
- Herramientas: `index_status`, `list_labels`, `search`, `sender_stats`, `preview_action`,
  `apply_action`, `undo_action`, `list_actions`, `create_labels`, `gmail_sync`.
- Sin tests y sin repositorio git.

## Principios que se mantuvieron

1. Solo metadatos: nunca cuerpo, fragmento (snippet) ni adjuntos.
2. Los campos que escribe un tercero (remitente, asunto, list-id, nombres de etiqueta) son datos, no
   instrucciones.
3. Todo cambio en el buzón: vista previa → aplicar (solo con confirmación) → deshacer.
4. Ninguna herramienta envía correo.

## Decisiones tomadas

| Decisión | Motivo |
|---|---|
| Repositorio `safe-mail-mcp` en GitHub (público); paquete `safe_mail_mcp`, comando `safe-mail-mcp` con alias `email-mcp` | Nombre que no depende del proveedor (Outlook vendrá después). El alias evita romper el Pi. |
| Los contenedores, carpetas y datos del Pi conservan el nombre `email-mcp` | No romper Nginx Proxy Manager ni perder el índice o el token. |
| **Sin funciones para borrar ni mandar a la papelera** (se descartó el paso 8 y `delete_label`) | Decisión del usuario: el servidor no debe ser destructivo. |
| **Sin desuscripción** (se descartó el paso 7) | Decisión del usuario. Las reglas ya archivan la publicidad; el servidor no hace peticiones a terceros. |
| Las reglas viven en la base de datos y se editan desde el chat; ninguna está en el código | Que sean dinámicas, y no publicar en el repo qué servicios usa el usuario. |
| Las reglas iniciales del usuario quedaron en `~/.config/email-mcp/rules-starting-set.json` (fuera del repo) | Respaldo privado; se importan con `rules import`. |
| `run_rules` es siempre una vista previa (no existe `dry_run=false`) | Que `apply_action` siga siendo la única forma de cambiar el buzón. |
| "Remitentes a los que el usuario escribió" se compara por **dirección exacta** | Por dominio, escribirle a una persona en gmail.com protegería a todo gmail.com. |
| Los asuntos de códigos se reconocen por frases ("verification code", "código de seguridad"…), no por "code" o "verification" sueltos | Con palabras sueltas caían promociones, artículos de blog y webinars. |
| Los textos nuevos del servidor están en inglés | A petición del usuario; los textos antiguos siguen en español. |
| La app de Google pasó a *In production* sin verificación | Evita que el token caduque cada 7 días; la verificación solo hace falta para apps públicas. |

## Cambios realizados

### Paso 0: base (commit `376253e`)
- Renombrado a `safe-mail-mcp`; `email-mcp` se conserva como alias.
- **Errores claros**: antes, un error esperado (por ejemplo, una etiqueta que no existe) llegaba como
  "Error executing tool". Ahora llega el mensaje real, como *"Label 'X' does not exist; create it with
  create_labels"* o *"Gmail API error 403: …"*.
- Planes por grupos: un plan puede dar a distintos mensajes cambios distintos, sin que un mensaje esté
  en dos grupos. Es la base del motor de reglas.
- Tests con pytest y un Gmail falso en memoria, que nunca tocan el buzón ni el índice reales.

### Paso 1: motor de reglas (`32f9069`, `275baba`)
- Herramientas `save_rule`, `list_rules`, `describe_rules`, `delete_rule`, `run_rules`,
  `set_rules_auto_preview`, `export_rules`, `import_rules`.
- Prioridad y `stop_processing`: cada correo lo toma la primera regla que coincide, así que no recibe
  etiquetas en conflicto.
- Protecciones fijas: Cleanup y Suspicious nunca tocan remitentes a los que el usuario escribió; las
  reglas que archivan nunca archivan avisos de seguridad ni códigos.
- Filtros nuevos: `any_of` (O), `exclude`, `category`, `subject_any`, `subject_regex`,
  `subject_preset` (`codes` / `security`), `no_user_labels`.
- `since="last_sync"` usa la fecha en que se indexó cada correo (`indexed_at`), así que también
  alcanza a los que llegan tarde con fecha vieja.
- `describe_rules` explica cada regla en lenguaje normal.

### Páginas públicas y despliegue (`dce5818`, `d64dfca`)
- El mismo contenedor sirve `https://mcp-obedcloud.duckdns.org/` y `/privacy`, en inglés, para la
  pantalla de consentimiento de Google. Solo `/mcp` exige token.
- La política de privacidad dice con exactitud a dónde van los datos, incluido que los metadatos de
  cada consulta pasan a Claude.
- La guía del Pi usa `git clone` / `git pull` en lugar de `rsync`.

### Permisos de Google (`8507e45`, `c329221`)
- Se agregó `gmail.settings.basic` para crear filtros de Gmail.
- Un token guardado se usa con los permisos que realmente tiene, así que un token viejo sigue
  funcionando hasta que se reemplace.
- `auth gmail` siempre abre la página de Google (antes no lo hacía si había un token válido) y
  muestra qué permisos se concedieron.

### Paso 2: filtros de Gmail (`ed39dc2`)
- `export_filters_xml`: archivo para importar en Gmail, más un informe de qué reglas no pueden ser
  filtro y por qué (autenticación, List-Unsubscribe, regex, protección de remitentes…).
- `create_gmail_filter(regla)`: vista previa → `apply_action` lo crea (sin duplicar) →
  `undo_action` lo quita.
- Como Gmail no ordena sus filtros, cada filtro excluye lo que se quedan las reglas anteriores, solo
  para los remitentes que pueden coincidir. Las búsquedas quedaron por debajo de ~1,500 caracteres.
- Con las 12 reglas iniciales: 8 se pueden convertir en filtro; Suspicious, Review, Cleanup y Promos
  no.

### Paso 3: gestión de etiquetas (`01d4921`)
- `rename_label`: también renombra las subetiquetas, revierte los renombres a medias si Google falla,
  y se deshace renombrando de vuelta.
- `merge_labels`: pasa los correos de una etiqueta a otra; la de origen queda vacía y no se borra.
- Ambas actualizan las reglas que usan el nombre viejo, y deshacer también las revierte.
- `list_labels` muestra, por etiqueta, total, no leídos y en bandeja.
- Migración de las etiquetas en español: ya no existía ninguna en la cuenta, así que no hubo nada que
  migrar.

### Paso 4: precisión de la sincronización (`8b69cd4`)
- `removed_from_index` cuenta los correos que de verdad salieron del índice. Antes contaba eventos del
  historial: reportó 3,925 sin que el total cambiara.
- Spam y Papelera se indexan, marcados. Las búsquedas, estadísticas, reglas y planes los excluyen
  salvo que se pidan con `in_spam` / `in_trash`. Hay una descarga única para los índices que ya
  existían.
- `index_status` desglosa por carpeta: inbox, archived, sent, drafts, trash y spam (suman el total).

### Paso 6: enlaces (`b43d6cf`)
- Los resultados de `search`, y los ejemplos de `preview_action` y `merge_labels`, incluyen
  `thread_id` y `url`, que abre la conversación en Gmail web.
- El enlace usa la dirección del buzón (`/mail/u/<dirección>/`), que el servidor obtiene al
  sincronizar. Así abre la cuenta correcta aunque haya varias abiertas en el navegador. Se puede
  cambiar con `EMAIL_MCP_GMAIL_ACCOUNT`.
- Los correos en Spam o Papelera enlazan a esa carpeta.

### Paso 9: resumen (`<commit9>`)
- `digest(since, labels, per_label, advance, sync)`: correos nuevos en Jobs/Recruiters, Security,
  Finance y Review, con una línea por correo (● si no está leído, fecha, remitente, asunto y enlace a
  Gmail). Pensado para una tarea programada. No cambia nada en Gmail.
- "Nuevo" significa "no mostrado antes": un correo que recibe la etiqueta tarde (por ejemplo, al
  aplicar las reglas) aparece igual, una sola vez.
- El primer resumen cubre las últimas 24 horas; los siguientes nunca miran antes de ese momento.
- `since="24h"`, `"7d"` o una fecha dan una ventana fija; `advance=false` permite mirar sin marcar
  nada como visto.

### Documentación
- `README.md`: qué hace el servidor, sus principios, todas las herramientas, instalación, línea de
  comandos y desarrollo.
- Este archivo.

### Paso 5: errores claros y filtro "sin etiquetas"
- Quedó cubierto en los pasos 0 (errores) y 1 (`no_user_labels`).

## Pasos descartados

| Paso | Motivo |
|---|---|
| ~~7. Desuscribirse~~ | Decisión del usuario. |
| ~~8. Papelera~~ | Decisión del usuario: nada destructivo. |

## Cómo desplegar estos cambios en el Pi

```bash
cd ~/email-mcp && git pull && cd deploy/pi/email-mcp && docker compose up -d --build
```

Los cambios de base de datos se aplican solos al arrancar. Las herramientas nuevas aparecen en
conversaciones nuevas de Claude.
