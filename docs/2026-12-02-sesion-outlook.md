# Sesión del 2 de diciembre de 2026: Outlook, hito M0 (capa de proveedores)

Registro de la preparación para añadir Outlook. El plan completo y las notas de traspaso están en
[`outlook-plan.md`](outlook-plan.md); el detalle técnico, en cada commit.

## M0: capa de proveedores (commit da83a50)

Objetivo: dejar Gmail detrás de una interfaz de proveedor y hacer que índice, planes, deshacer, reglas
y digest sepan de qué cuenta se trata, **sin cambiar nada para Gmail**. Sin código de Outlook.

### Decisiones (confirmadas por el dueño)

| Decisión | Motivo |
|---|---|
| Un solo servidor para las dos cuentas (un `/mcp`, un conector, `account="gmail"` por defecto) | Sin otra ruta en Nginx Proxy Manager, otro cliente de Pocket ID ni otro conector. |
| Reglas compartidas entre cuentas, con alcance opcional `accounts` | La misma organización en los dos buzones; los nombres de etiqueta se buscan en cada cuenta (en Outlook serán categorías). Sin cambio de esquema. |
| Gmail conserva sus claves de estado (`rules.cursor`, `rules.auto_preview`, `digest.*`); otras cuentas usan `<cuenta>.<clave>` | Nada que migrar en el Pi. |
| Todos los proveedores escriben las mismas etiquetas de sistema (`INBOX`, `UNREAD`, `SENT`, `SPAM`, `TRASH`...) en el índice | Filtros, reglas, recuentos por carpeta y digest sirven igual para Outlook. |
| `account` solo admite `"gmail"` por ahora | Claude no ofrecerá Outlook hasta que su sincronización funcione (M2). |

### Qué cambió

- Nuevos `providers.py` (interfaz, registro, proveedor de Gmail, enlaces) y `errors.py`.
- Las herramientas que trabajan sobre un buzón aceptan `account`; `apply_action`/`undo_action` toman la
  cuenta del plan o de la acción; `index_status()` sin cuenta muestra todas.
- Las reglas tienen `accounts` opcional; una regla con condiciones solo de Gmail (`category`,
  `gmail_query`) se salta en otras cuentas explicando por qué.
- `sync-loop` sincroniza cada cuenta por separado: si una falla, las demás siguen.
- `gmail.py` solo cambió para importar los errores compartidos.

### Cómo se comprobó

- Los 185 tests existentes pasan **sin editarlos**; 18 tests nuevos (`tests/test_providers.py`) con una
  segunda cuenta ficticia: aislamiento entre cuentas, planes y deshacer por cuenta, reglas con alcance,
  claves de estado, digest por cuenta y `sync-loop` tolerante a fallos. Total: 203.
- Sobre una copia del índice real (en una carpeta temporal, borrada después): salida de `index_status`,
  `list_labels`, `search`, `sender_stats`, `describe_rules`, `run_rules`, `digest` y
  `export_filters_xml` idéntica antes y después del cambio, con las 12 reglas de partida cargadas
  (unos 20.000 mensajes evaluados).

### Pendiente

- M1: inicio de sesión de Outlook (MSAL, código de dispositivo) y comprobaciones de Graph.
- Para M3/M4: implementar la decisión sobre renombrar etiquetas usadas por reglas compartidas.

### Decisión posterior: renombrar una etiqueta usada por una regla compartida

Al renombrar o fusionar una etiqueta que usa una regla compartida, la vista previa pregunta si aplicarlo
a ambos correos o solo a uno:

- **Ambos**: se renombra la etiqueta en los dos buzones (si el otro la tiene) y la regla sigue compartida
  con el nombre nuevo.
- **Solo uno** (p. ej. Outlook): la regla original conserva el nombre viejo y queda solo para Gmail; se crea
  una copia con el nombre nuevo solo para Outlook, llamada p. ej. `Promos (outlook)` (los nombres de
  regla no se repiten; se puede cambiar).
- `undo_action` lo revierte todo junto. Si la regla ya era de una sola cuenta, no se pregunta nada.

## M1: inicio de sesión de Outlook y comprobaciones de Graph (commit 4b06e33, en curso)

### Qué cambió

- `safe-mail-mcp auth outlook`: inicio de sesión con código de dispositivo (muestra una URL y un código
  que se escriben en cualquier dispositivo; funciona dentro de `docker compose exec`). La sesión se
  guarda en `outlook_token_cache.json` dentro de la carpeta de datos, con permisos 0600, y se renueva
  sola. Si caduca, el error dice qué comando ejecutar.
- El Client ID de la app de Entra va en la variable `OUTLOOK_CLIENT_ID` (añadida a `.env.example`), no
  en el repositorio.
- Cliente de Microsoft Graph que **no puede** pedir contenido: toda petición de mensajes lleva `$select`
  explícito sin cuerpo, vista previa ni adjuntos (se rechaza antes de llegar a la red), siempre con IDs
  inmutables, con esperas ante limitación (429/503) y lotes `$batch` de 20. Por ahora solo lee.
- `safe-mail-mcp outlook-check`: comprobaciones de solo lectura que responden la lista "Things to verify
  early" con recuentos y formatos, sin asuntos, remitentes, direcciones ni nombres de carpetas o
  categorías.
- 27 tests nuevos con MSAL y HTTP simulados (230 en total).

### Resultado (M1 terminado)

- `auth outlook` funcionó en el PC con los tres permisos. Microsoft no lista `offline_access` en la
  respuesta aunque sí entrega el token de renovación; el comando ahora comprueba el token guardado
  (commit 95757d8).
- `outlook-check` respondió todo (detalle en el plan, Handoff notes):
  - Los IDs inmutables funcionan con delta y `$batch`.
  - Las cabeceras se pueden pedir directamente en la consulta delta.
  - Existe la carpeta Archivo.
  - Hay 58 carpetas personalizadas muy usadas y casi ninguna categoría.
  - El `webLink` no usa el ID inmutable, así que hay que guardarlo por mensaje.
  - Cada mensaje trae un único Authentication-Results de Microsoft (spf, dkim, dmarc, compauth).
- Se corrigió la tabla de equivalencias Gmail → Outlook.

### Decisión: en Outlook las etiquetas son carpetas

El dueño organiza Outlook con carpetas, así que en Outlook una "etiqueta" es una carpeta:

- Una regla que etiqueta **mueve** el mensaje a esa carpeta (y con eso sale de la bandeja de entrada).
- Como un mensaje solo puede estar en una carpeta, una regla puede tener como máximo una etiqueta-carpeta en
  Outlook, y si varias reglas coinciden manda la de mayor prioridad.
- Deshacer devuelve cada mensaje a la carpeta donde estaba.
- Renombrar una etiqueta renombra la carpeta; fusionar mueve todos los mensajes de una carpeta a otra (la
  vieja queda vacía, nunca se borra).
- No se usan categorías para las reglas.

Detalle en el plan, tabla Decisions.

### Pendiente

- Hecho: el Pi se desplegó con M0 y M1, tiene `OUTLOOK_CLIENT_ID` en `.env` y la sesión de Outlook iniciada
  allí. Siguiente: M2 (sincronizar Outlook al índice).
