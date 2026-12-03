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
- Para M3/M4: qué hacer cuando se renombra una etiqueta usada por una regla compartida solo en un buzón.
