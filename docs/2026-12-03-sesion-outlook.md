# Sesión del 3 de diciembre de 2026: Outlook, hito M2 (sincronización, index_status, search)

Continúa [`2026-12-02-sesion-outlook.md`](2026-12-02-sesion-outlook.md). El plan y las notas de
traspaso están en [`outlook-plan.md`](outlook-plan.md).

## Nueva forma de trabajar

A partir de ahora Claude **no hace commits** al terminar una tarea: deja los cambios sin confirmar para
que el dueño los revise y hace el commit solo cuando se lo pide. Quedó escrito en `CLAUDE.md`.
Los cambios de M2 están **sin commit**, listos para revisar.

## M2: el buzón de Outlook entra al índice

- **Sincronización por carpeta.** Se recorren todas las carpetas de correo (también las personalizadas,
  Correo no deseado y Elementos eliminados). La primera pasada de cada carpeta descarga todo, página a
  página, y se puede interrumpir: continúa donde quedó. Después, cada carpeta usa su consulta delta
  (solo los cambios). No se sincronizan las carpetas ocultas, las carpetas de búsqueda ni "Elementos
  recuperables".
- **Equivalencias.** Bandeja de entrada → `INBOX`, Enviados → `SENT`, Borradores → `DRAFT`, Correo no
  deseado → `SPAM`, Elementos eliminados → `TRASH`, Archivo → `ARCHIVE`. Cada carpeta personalizada es
  una etiqueta `Folder:<id>` cuyo nombre es la ruta (`Padre/Hija`). Además: no leído → `UNREAD`,
  importancia alta → `IMPORTANT`, categorías → `Cat:<nombre>`, Prioritarios → `FOCUSED`.
  Conversación → `thread_id`; de los encabezados salen newsletter, List-Id, envío masivo y SPF/DKIM/DMARC
  (lo mismo que en Gmail, ahora en un módulo compartido).
- **Mover no borra.** En la consulta delta, mover un correo aparece como "quitado" de una carpeta y
  "añadido" en otra, en cualquier orden. Un "quitado" nunca borra por sí solo: al final se le pregunta a
  Microsoft por esos correos. Solo sale del índice si ya no existe o está en una carpeta que no se
  sincroniza (por ejemplo, después de vaciar Elementos eliminados). Si la respuesta es dudosa, el correo
  se queda y se cuenta como `unverified`. `removed_from_index` cuenta filas realmente borradas;
  `delta_events.removed` cuenta los avisos de Microsoft.
- **Enlaces.** Cada correo guarda su enlace de Outlook web (`webLink`), y `search` lo devuelve como `url`.
- **Herramientas.** `index_status(account="outlook")` muestra el desglose por carpeta (inbox, archive,
  custom_folders, sent, drafts, trash, spam, other) y `mailbox_total`, el total que informa Outlook, para
  compararlo con `indexed`. `search` y `list_labels` funcionan con `account="outlook"`. Correo no deseado
  y Elementos eliminados quedan fuera de las búsquedas salvo que se pidan (`in_spam`, `in_trash`).
  Las herramientas que cambian el buzón responden con un error claro para Outlook hasta M4.
- **Terminal y Pi.** Nuevo `safe-mail-mcp sync outlook` (con barra de progreso). `sync-loop` sincroniza
  las dos cuentas; si una falla, la otra sigue.
- **Tests.** 26 nuevos con un buzón de Microsoft Graph simulado en memoria (256 en total), sin red:
  páginas, reutilización del deltaLink, reanudación, movimientos en los dos órdenes, borrado real,
  "Elementos recuperables", respuestas dudosas, encabezados, recuento de borrados, enlace expirado (410),
  carpeta movida a Elementos eliminados, búsquedas sin Spam/Papelera, `index_status` y `sync-loop`.

## Pendiente

- El dueño despliega en el Pi, hace la primera sincronización completa y revisa
  `index_status(account="outlook")`.
- Sin comprobar con la cuenta real: que `parentFolderId` use el mismo formato de ID que la lista de
  carpetas. Si `unverified` sale alto después de mover correos, es eso (detalle en el plan).
- Siguiente: M3 (sender_stats, reglas en vista previa, digest para Outlook).
