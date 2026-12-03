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
- ~~Siguiente: M3~~ hecho, ver abajo.

## M3: lectura completa para Outlook

- **Decisión confirmada.** Las reglas guardadas son compartidas por las dos cuentas (`accounts` las
  limita) y en Outlook las etiquetas son **carpetas**, no categorías: el nombre de etiqueta de una regla
  se busca entre las carpetas de Outlook (`Jobs/Recruiters` = subcarpeta Recruiters dentro de Jobs).
- **Una carpeta por correo.** En Outlook, añadir una etiqueta es **mover** el correo (sale de la Bandeja
  de entrada o de la carpeta donde estaba); archivar es mover a Archivo; quitar la carpeta donde está lo
  devuelve a la Bandeja de entrada. Enviados, Borradores, Correo no deseado y Elementos eliminados nunca
  se mueven. Una regla puede añadir como máximo una carpeta (si añade más, en Outlook se salta y se
  explica por qué); con varias reglas, la primera que elige carpeta decide.
- **Protección de seguridad.** Mover a una carpeta saca el correo de la bandeja, así que cuenta como
  archivar: los avisos de seguridad y códigos se quedan en la bandeja, salvo que la carpeta destino sea
  Security.
- **Herramientas.** `run_rules`, `describe_rules` y `preview_action` funcionan con `account="outlook"`
  como vista previa (`preview_only`); `apply_action` sigue rechazando cambios en Outlook hasta M4.
  `sender_stats` da `focused` (correos en Prioritarios) en lugar de la categoría de Gmail y
  `user_wrote_to_them` a partir de Enviados. `digest(account="outlook")` usa carpetas y enlaces de
  Outlook web; `digest(account="all")` junta las dos cuentas, cada una con su propia "última revisión".
  Si la sincronización previa del digest falla, el digest sale igual con un aviso.
- **Tests.** 17 nuevos con filas tipo Outlook (273 en total).

## M4: cambios en Outlook (aplicar y deshacer)

- **Decisiones del dueño al empezar.** Se sigue con **carpetas** (no categorías, aunque el prompt de M4
  las mencione). Las carpetas nuevas se crean **dentro de la Bandeja de entrada**. La pregunta "¿en los
  dos buzones o solo en este?" para reglas compartidas se hace en M4.
- **Qué puede escribir el servidor en Outlook (lista cerrada).** Marcar leído/no leído, importancia
  normal/alta, mover un correo a una carpeta (nunca a Elementos eliminados, Correo no deseado, Enviados,
  Borradores ni Bandeja de salida), crear una carpeta y renombrar una carpeta. Cualquier otra cosa se
  rechaza antes de enviar nada. No se borra nada ni se envía nada.
- **Aplicar.** Los cambios van en `$batch` de 20, con reintentos si Microsoft pide esperar. Primero
  leído/importancia, luego el movimiento (si lo primero falla, el correo no se mueve). Los correos que
  fallan se informan en `failed` y no entran en la acción. Si un correo se movió desde la vista previa, no
  se toca.
- **Deshacer.** Cada correo vuelve a la carpeta de donde salió y recupera leído/importancia, solo si sigue
  donde lo dejó la acción; si no, se deja como está y se informa.
- **Carpetas.** `create_labels` crea carpetas dentro de la bandeja (`A/B` = B dentro de A). Los nombres en
  el índice ahora van desde la bandeja (`Finance`, no `Inbox/Finance`); si hay una carpeta de primer
  nivel con el mismo nombre, la de la bandeja queda como `Inbox/Finance`. `rename_label` renombra la
  carpeta sin moverla; `merge_labels` mueve todos los correos de una carpeta a otra (la vacía se queda).
- **Reglas compartidas.** Al renombrar o fusionar una etiqueta que usa una regla que corre en las dos
  cuentas, la primera respuesta es una pregunta. `rules_scope="both"`: la regla sigue compartida con el
  nombre nuevo y la etiqueta del otro buzón con el mismo nombre también cambia. `rules_scope="this"`: la
  regla original se queda con el nombre viejo para la otra cuenta y una copia con el nombre nuevo corre
  solo en esta. Deshacer revierte todo junto.
- **Tests.** 20 nuevos con el Graph simulado (292 en total): lista cerrada de escrituras, carpetas,
  mover y deshacer, archivar + leído, importancia, fallo parcial, reintentos y lotes de 20, deshacer con
  un correo movido después, nunca a Correo no deseado, reglas, renombrar, fusionar y reglas compartidas.

## M5: reglas de Outlook a partir de las reglas guardadas

- **Carpetas, no categorías.** Las reglas de Outlook mueven a la carpeta de la regla (o a Archivo si
  archiva), marcan como leído o importante, y pueden detener las reglas siguientes. Nunca asignan
  categorías, borran, reenvían ni mueven a Elementos eliminados o Correo no deseado.
- **Prioridad.** En Outlook las reglas sí tienen orden: `sequence` es la prioridad de la regla guardada y
  "detener reglas" equivale a `stop_processing`.
- **Qué no se puede convertir** (con el motivo): autenticación (`auth_fail`), envío masivo, expresiones
  regulares, fechas, etiquetas, categorías de Gmail, "cualquiera de" entre condiciones de distinto tipo,
  dos condiciones de asunto a la vez, y la protección "le has escrito" (Cleanup/Suspicious).
- **Protección de seguridad.** Una regla que saca correo de la bandeja lleva como excepción las palabras
  de seguridad y códigos. Si además tiene una excepción de otro tipo (por ejemplo un remitente), no se
  convierte: no está comprobado cómo combina Outlook varias excepciones y la protección no puede depender
  de eso.
- **Herramientas.** `outlook_rules_report()` (solo lectura) dice qué reglas se pueden convertir y qué
  harían. `create_outlook_rule(rule_id)` es una vista previa con `plan_id`; `apply_action` la crea (nunca
  dos veces) y `undo_action` borra esa regla y solo esa.
- **Arreglo de M4.** Al crear una carpeta se pedía a Microsoft una respuesta mínima, que podía llegar sin el
  id de la carpeta nueva. Ahora eso solo se pide al cambiar correos.
- **Tests.** 19 nuevos (311 en total).

## M6: despliegue y documentación (fin del plan de Outlook)

- **Despliegue.** Se mantiene la decisión de M0: un solo servidor para las dos cuentas. No hay cambios
  en Nginx Proxy Manager ni en Pocket ID. Lo único propio de Outlook es `OUTLOOK_CLIENT_ID` en `.env`, la
  sesión `data/outlook_token_cache.json` (la crea `auth outlook` dentro del contenedor) y `sync-loop`,
  que ya sincroniza las dos cuentas. La guía del Pi tiene un paso 11 nuevo con todo eso.
- **Página de privacidad.** Ahora dice qué se lee de Microsoft campo por campo, que la sesión de
  Microsoft se guarda en el Pi, que los metadatos de cada petición pasan a Claude (para las dos cuentas)
  y dónde revocar el acceso de Microsoft. La página de inicio menciona las dos cuentas.
- **README y CLAUDE.md.** Instalación de Outlook, principios y permisos de Microsoft; en CLAUDE.md, que
  la página de privacidad debe seguir a lo que hace el código, y lo que queda pendiente.
- **Plan terminado** (M0–M6).

## Corrección: ids de `$batch` que solo difieren en mayúsculas

- **Qué pasó.** Al fusionar Bancomer en Bancos (Outlook), `apply_action` falló con "Request Id … has to be
  unique in a batch": se movieron 242 de 350 correos y no quedó acción para deshacer.
- **Causa confirmada.** Dentro de un `$batch`, el servidor usaba el id del correo como id de cada petición.
  Microsoft compara esos ids sin distinguir mayúsculas, y en Bancomer había 3 pares de correos distintos
  cuyos ids solo difieren en eso. No eran duplicados en el índice ni un problema de la consulta.
- **Arreglo.** Ids de petición "1".."20" dentro de cada lote (y repetidos enviados una sola vez). Si
  Microsoft rechaza un lote entero, sus correos cuentan como fallidos con el motivo y los demás lotes
  siguen. La acción se registra con lo que sí cambió (deshacer funciona) y el índice queda igual que el
  buzón. Un plan con fallos se puede volver a aplicar: solo intenta lo que falta.
- **Aviso en `merge_labels`.** La vista previa ahora dice cuántos avisos de seguridad o códigos se van a
  mover, con ejemplos. No se bloquean: la fusión solo mueve correo que ya estaba archivado.
- **Tests.** 6 nuevos (317 en total).

## Pendiente (después de M5)

- El dueño prueba con UNA regla (pasos en el mensaje final) y con UN correo (M4).
- M6: despliegue final y documentación (hecho, ver arriba).

## Pendiente (después de M4)

- El dueño prueba con UN correo (pasos en el mensaje final de la sesión) y revisa los puntos "To check on
  the real account" del plan.
- M5: reglas de Outlook (`messageRules`) a partir de las reglas guardadas.

## Pendiente (después de M3)

- Probar las llamadas de solo lectura en una conversación nueva de claude.ai (después de desplegar).
- M4: aplicar/deshacer en Outlook, y la pregunta "¿renombrar en ambos buzones o solo en este?" para
  reglas compartidas (hecho en M4, ver arriba).
