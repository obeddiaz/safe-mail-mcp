# Outlook plan

Adding the owner's personal Microsoft account (outlook.com) to safe-mail-mcp, with the same
principles and tools as Gmail. Written so each milestone can run in a fresh Claude Code session.

## Cómo usar este plan (para el dueño)

1. Abre una sesión nueva de Claude Code en este repo (lee `CLAUDE.md` sola).
2. Mira la tabla **Status**, toma el primer hito que no esté `done` y pega su **Prompt** tal cual.
3. Claude se detiene donde el hito lo dice (para tu OK o al terminar) y actualiza la tabla y
   **Handoff notes** antes de cerrar. La siguiente sesión parte de ahí.
4. Si un hito queda a medias, pega el mismo prompt otra vez: las notas dicen dónde quedó.

## Status

**The plan is done** (2026-12-03). Open items on the real account: the one-message test (M4), the
one-rule test (M5) and the checks listed in their Handoff notes.

| Milestone | State | Commit | Notes |
|---|---|---|---|
| M0 Provider layer | done | 8c0f42e | Gmail unchanged (tests untouched, real-index outputs identical) |
| M1 Outlook login + Graph check | done | b318f50, b350955 | Sign-in works on the PC; check results in Handoff notes; mapping table corrected |
| M2 Outlook sync, index_status, search | done (owner check on the Pi pending) | 40b739c | Tests green (256); first full sync on the Pi and `index_status(account="outlook")` still to check |
| M3 sender_stats, rules preview, digest | done | c8de878 | Tests green (273); try the read-only calls in a new claude.ai conversation |
| M4 Changes: folders, archive, read; apply/undo | done (owner's one-message test pending) | bbe64b0 | Tests green (292); folders (not categories) per the owner's decision; shared-rule rename choice included |
| M5 Outlook inbox rules from saved rules | done (owner's one-rule test pending) | f1f0587 | Tests green (311); moveToFolder instead of assignCategories (folders decision) |
| M6 Deploy + docs | done | uncommitted, for review | One server (M0 decision): no NPM/Pocket ID changes; Pi guide §11, privacy page, README |

## Handoff notes

(Each session appends what the next one must know: decisions taken, surprises, what is left.)

### M0 (2026-12-02) — provider layer

Decisions confirmed by the owner: **one server for both accounts**; **saved rules are shared** with an
optional `accounts` scope (no `account` column in `rules`, no schema change).

What exists now:
- `providers.py`: `Provider` base class (all methods the shared code calls), `GmailProvider`, registry
  `PROVIDERS = {"gmail": ...}`, `get(account)`, `Account = Literal["gmail"]` (the tools' `account`
  type), `account_key(account, key)`, `FOLDER_SQL`, Gmail links (`gmail_link`, `gmail_account`).
  Members to implement for Outlook: `client`, `sync(client, con, max_fetch, progress=None)`,
  `full_sync_done`, `status` (index_status block), `modify(client, ids, add, remove)`, `sync_labels`,
  `create_label`, `rename_label`, `link`/`linker`, `user_label_prefix` (e.g. `Cat:`), `categories`
  (`{}` for Outlook), `allowed_system_labels`, optionally `remote_search_ids`.
- `errors.py`: `AuthRequired`, `SyncBusy`; raise these from the Outlook code so `_friendly_errors` and
  sync-loop handle them. Graph HTTP errors still need a readable branch in `_friendly_errors` (M1).
- **Canonical labels**: every provider writes `INBOX`, `UNREAD`, `SENT`, `DRAFT`, `SPAM`, `TRASH`,
  `IMPORTANT` into `messages.labels`; `query.where`, `FOLDER_SQL`, rules and digest rely on it. M2 maps
  Outlook folders onto these (Junk Email → `SPAM`, Deleted Items → `TRASH`, ...); archive in Outlook is a
  move, so `modify` must translate "remove INBOX" into a move to Archive (and undo back) in M4.
- Tools with `account` (default `"gmail"`): list_labels, create_labels, search, sender_stats,
  preview_action, run_rules, describe_rules, list_rules, set_rules_auto_preview, rename_label,
  merge_labels, digest; `index_status(account=None)` = every account; `list_actions(account=None)`.
  apply/undo read `plans.account` / `actions.account`. Gmail-only by name: `gmail_sync`,
  `export_filters_xml`, `create_gmail_filter`.
- State keys: Gmail keeps `rules.cursor`, `rules.auto_preview`, `digest.last_check`, `digest.floor`;
  other accounts get `<account>.<key>` (e.g. `outlook.rules.cursor`). `digest_seen` is per account.
- Rules: `Rule.accounts` (None = all); `rules.run(..., account)` skips rules out of scope and rules with
  conditions the provider cannot evaluate (`category`, `gmail_query`) with a reason; label names resolve
  in that account's labels. `gmail_filters.convert_all` ignores rules not running on Gmail.
- `cli sync-loop` loops over `PROVIDERS`, logging `[account]` when there are several; one failing does
  not stop the others. `auth`/`sync` still accept only `gmail`.

To add Outlook (M1/M2): write `outlook.py` (+ `OutlookProvider` in providers.py), add it to `PROVIDERS`
and `"outlook"` to `Account` only when sync works (so claude.ai never offers a half-working account).
Shared rule + label renamed in one mailbox: decided after M0, see "Shared rules and label renames" in
Decisions. Today `rename_label_refs` renames in every rule that runs on that account (shared ones
included); M3/M4 must replace that with the agreed behavior.

Tests: `tests/test_providers.py` registers a fake second provider (`OtherProvider`) with monkeypatch;
reuse it for Outlook-independent shared behavior.

### M1 (2026-12-02) — sign-in, Graph client, check command (code done, results pending)

- `outlook_auth.py`: `authorize()` (device code, always asks), `access_token()` (silent refresh; raises
  `AuthRequired` with the command to run). Scopes in `config.OUTLOOK_SCOPES` are `User.Read`,
  `Mail.ReadWrite`, `MailboxSettings.ReadWrite`: MSAL **refuses** `offline_access`/`openid`/`profile` in
  the list and adds them itself. Cache: `<data>/outlook_token_cache.json`, 0600, written atomically,
  covered by `*token*.json` in `.gitignore`/`.dockerignore`. Client id: env `OUTLOOK_CLIENT_ID` (the
  owner's is in their `.env`, never in the repo).
- `graph.py`: `GraphClient(token_fn)` with `get`, `pages` (follows `@odata.nextLink`; delta links with
  `$skiptoken`/`$deltatoken` are allowed without `$select` because Graph keeps the select in the token),
  `batch` (GETs, ≤20, retries only throttled items). `check_request` is the single guard for the
  metadata-only rule. **No write methods yet**: M4 adds them (PATCH categories/isRead/importance, POST move
  to Archive) and must keep them that narrow. `GraphError(status, code, message)` → readable ToolError.
- `outlook_check.py`: the report for "Things to verify early". The no-ImmutableId comparison is the only
  place that calls Graph without the client (a GET, on purpose).
- Sign-in done on the PC (2026-12-02): all three scopes granted, refresh token saved, cache 0600.
  Microsoft does **not** list `offline_access` in the returned scopes; the CLI now checks for a saved
  refresh token instead (b350955). The Pi (deployed with M0+M1) has `OUTLOOK_CLIENT_ID` in `.env` and its
  own signed-in session (`auth outlook` run in the container, 2026-12-02); Gmail keeps working there.

#### `outlook-check` results (real account, 2026-12-02; counts only)

| # | Question | Answer | Consequence |
|---|---|---|---|
| 1 | ImmutableId with delta and `$batch` | **Yes.** List and delta ids have the same format (base64url, 68 chars); 5/5 ids differ without the header (so it is honored); `$batch` GETs by those ids returned the same ids 15/15. | Index and undo can key on immutable ids. Keep the per-request `Prefer` inside `$batch` (already done). |
| 2 | `internetMessageHeaders` in delta | **Yes**, in delta (10/10) and in plain lists (10/10). ~60 headers per message. A `$batch` of 20 single-message header reads took ~1–2 s. | M2 selects headers in the delta query itself; no separate header fetch. Use a moderate `odata.maxpagesize` (headers make pages heavy). |
| 3 | `outlookCategory.displayName` renamable | **Not tried** (it is a write). Graph docs: the name cannot be changed after creation (only the color). 6 master categories exist; 0 of 200 recent inbox messages have a category. | Rename for Outlook = new category + reassign messages; the old category stays (never deleted). |
| 4 | Folders | 68 folders. **Archive exists** (10 items). Inbox 48,527 (39,306 unread), Sent 672, Drafts 18, Junk 424, Deleted 1,666; Outbox, Conversation History, Clutter, Scheduled exist and are empty. **58 custom folders** (mostly depth 1, i.e. sub-folders; ~12,000 messages; the largest 2,670), none hidden. 63,637 messages in total. | The owner organizes Outlook with **folders**, not categories: folder pseudo-labels are essential, and how rule labels map (category vs folder) must be decided before M3/M4 (open question below). Full sync ≈ 64k messages. |
| 5 | `webLink` format | `https://outlook.live.com/owa/?ItemID=<base64, 68 chars>&exvsurl=1&viewmodel=ReadMessageItem`. The ItemID is **not** the immutable id. | Store `webLink` per message (additive column) and refresh it whenever delta reports the message (a move re-adds it in the new folder); do not build links from the immutable id. |
| 6 | Authentication-Results | Exactly **one** header per message (Microsoft's own; it does not start with a mechanism token). Mechanisms: `spf`, `dkim` (sometimes several), `dmarc`, `compauth`. Values seen: `pass`, `fail`, `bestguesspass`. Inbox 40/40 and Junk 20/20 have it; also `Received-SPF`, `X-MS-Exchange-Organization-SCL`, `X-MS-Exchange-Organization-AuthAs` on all; `List-Unsubscribe` 35/40 inbox, 18/20 junk; `List-Id` 2/40 inbox, 14/20 junk; `ARC-Authentication-Results` 2/20 junk. | Gmail's parser (first header, `findall` of `mech=result`) works unchanged; `dmarc=bestguesspass` is not a failure. Optional extras for M3: `compauth=fail` and SCL as spam signals. |

Other fields (200 inbox / 50 sent): `importance` always `normal`, flags all `notFlagged`, `inferenceClassification`
present (inbox: 191 other / 9 focused), `conversationId` present, `toRecipients` present on all sent mail.
The whole check made 30 Graph requests in ~22 s, with no throttling.

**Recommendation recorded for `IMPORTANT`**: map to `importance = high` (flags are the user's own
follow-ups; both are unused today). **Focused/Other** (`inferenceClassification`) is available and could
play the role of Gmail categories (e.g. a pseudo-label); decide in M2.

**Decided by the owner (after M1): Outlook labels are folders** (see "Outlook labels are folders" in
Decisions). Categories are not used for rules.

### M2 (2026-12-03) — Outlook sync, index_status, search

Working rule from now on (owner): **no commits at the end of a milestone**. Changes stay uncommitted for
the owner to review; commit only when asked (also in CLAUDE.md). Read "commit" in the prompts below that way.

What exists now:
- `outlook.py`: `sync(client, con, max_fetch, progress)` with file lock `outlook-sync.lock` (`SyncBusy`).
  Each run: well-known folder ids in one `$batch`, folder tree walk (`includeHiddenFolders=true`), labels
  table rebuilt, then one delta query per folder, then verification of removal candidates.
- Folder → labels: inbox `INBOX`, sentitems `SENT`, drafts `DRAFT`, junkemail `SPAM`, deleteditems `TRASH`,
  archive `ARCHIVE`, outbox/conversationhistory/scheduled/clutter → their upper-case name; custom folder
  `Folder:<folder id>` (labels table name = path `Parent/Child`, `/` in a name becomes `-`). Sub-folders of
  Junk / Deleted Items also carry `SPAM` / `TRASH`; when a folder moves under Deleted Items its rows are
  relabelled without refetching. Flags: `UNREAD`, `IMPORTANT` (importance high), `FOCUSED`
  (inferenceClassification focused; decided here: a plain label, not a Gmail-like category, so
  `Provider.categories` stays `{}` and the `category` filter remains Gmail-only), `Cat:<name>` (commas
  removed).
- Not synced: hidden folders, Search Folders, Recoverable Items (their ids are collected so a message found
  there counts as gone).
- New columns (additive migrations): `messages.folder_id`, `messages.web_link` (only kept if the host is
  outlook.live.com / outlook.office.com / outlook.office365.com). `size` is 0 for Outlook (Graph needs
  `$expand` of an extended property for it, which `check_request` refuses).
- State: `outlook.folders` (snapshot incl. folder labels), `outlook.delta` = `{folder: {"delta": link} |
  {"next": link}}` saved after every page (a first pass resumes from its nextLink), `outlook.full_done`
  (all folders have a deltaLink), `outlook.mailbox_total` (sum of totalItemCount), `outlook.last_sync`.
  `max_fetch` limits first passes only (stops at a page boundary); incremental passes always finish.
  410 / SyncStateNotFound → that folder is listed again, and rows of it not listed become candidates.
- **Removals**: `@removed` in folder F is a candidate only if the row is still filed in F (if the add in
  the new folder came first, nothing happens). Rows of vanished folders are candidates too. At the end,
  candidates go through `$batch` GET `me/messages/{id}` (same `$select`): 200 in a synced folder → stored
  again (`moved`); 404 or in a non-synced folder → deleted (`removed_from_index` = rows really deleted);
  anything else (unknown parentFolderId, error) → kept and counted as `unverified`. Raw counts in
  `delta_events.removed`. **Unverified on the real account**: that `parentFolderId` uses the same id
  format as the folder list (it is not covered by M1's check). If not, moved mail is still stored
  correctly (the synced folder is the fallback) but `unverified` grows instead of `moved`: look at it.
- Delta updates are merged into the stored row: a property missing from an update keeps its old value.
- `headers.py`: `signals(h)` shared by Gmail and Outlook (first Authentication-Results wins).
- `providers.OutlookProvider` is registered; `Account = Literal["gmail", "outlook"]`. `modify`,
  `create_label`, `rename_label`, `sync_labels` raise a readable ValueError until M4 (base `Provider` too,
  instead of NotImplementedError). Links: `linker()` functions take `(thread_id, labels, row=None)`;
  Outlook returns the row's `web_link`.
- The missing-labels warning of `save_rule`/`import_rules` skips accounts with no labels in the index
  (Outlook before its first sync).
- CLI: `sync outlook` (progress bar); `sync-loop` tags progress lines with `[account]` and syncs both.

For M3/M4:
- M4 undo of a move must use `messages.folder_id` (record it per message in `actions.changes` before
  moving). `allowed_system_labels` for Outlook is `INBOX`, `UNREAD`, `IMPORTANT`.
- `run_rules`/`sender_stats`/`digest` with `account="outlook"` were not reviewed (M3). `preview_action`
  works; `apply_action` refuses.
- Optional M3 signals: `compauth` and SCL headers are not stored yet.

### M3 (2026-12-03) — read side for Outlook

Prompt item 2 was already decided: **rules are shared** (M0, optional `accounts` scope) and **Outlook
labels are folders, not categories** (after M1). Rule label names resolve by name in each account's
`labels` table, so in Outlook they name folder paths (`Jobs/Recruiters` = sub-folder Recruiters of Jobs).

What exists now:
- `Provider.one_folder` (Outlook True), `Provider.folders_in(labels)` (Outlook: `INBOX`, `ARCHIVE`,
  `Folder:*`) and `Provider.settle(current, add, rem)`: turns label changes into the real change for
  one message. Gmail: unchanged. Outlook: adding a folder = add it + remove the current folder; removing
  `INBOX` (archive) = add `ARCHIVE`; removing the folder it is in = add `INBOX`; mail in Sent, Drafts,
  Junk, Deleted Items or other well-known folders is never moved (flags only).
  **Outlook plans therefore contain `ARCHIVE` and `Folder:*` adds/removes**: M4's `modify` must take a
  group `{add: [target], remove: [source]}` as a move (and `allowed_system_labels` / the preview check
  must accept `ARCHIVE` as a move target).
- `rules.run`: a rule adding >1 folder is skipped on Outlook with the reason (still valid on Gmail);
  the first rule (priority) that picks a folder decides it, later folder adds for that message are
  dropped; moving to a folder counts as archiving for the security guard **unless the folder is
  Security / Security/Codes**; changes go through `settle` before grouping. `describe` says "move it to
  folder …", "move it to Archive".
- `preview_action` on Outlook: refuses >1 folder; groups messages by their real move
  (`will_change`, `already_done_or_not_movable`, `changes`, `preview_only`). Gmail path untouched.
- `run_rules` on Outlook adds `preview_only`; `apply_action` still refuses in `modify` (nothing changes).
- `sender_stats`: Outlook gets `focused` (count of `FOCUSED`) instead of `gmail_category`;
  `user_wrote_to_them` = Sent Items To+Cc (Bcc is not stored).
- `digest(account="all")`: `{"accounts": {...}, "total_new", "not_synced"}`; each account keeps its own
  `digest.*` state and `digest_seen`; accounts with no messages in the index are left out. `sync=true`
  no longer fails the digest when a sync fails (AuthRequired, Graph/HTTP error): it reports `sync` and
  shows the index as it is (also for Gmail alone).

For M4:
- Shared-rule rename choice (both mailboxes / only this one, see Decisions) is **still not implemented**:
  `rename_label_refs` renames in every rule that runs on the account, shared ones included. Since Outlook
  is indexed now, renaming a Gmail label used by a shared rule makes that rule miss the Outlook folder
  (it shows "labels do not exist" on Outlook). Implement the choice with Outlook rename/merge in M4.
- Still not stored: `compauth` and SCL signals (optional; need a column + resync).
- Not checked on real data in M3: the PC index has no Outlook rows (the Pi holds them).

### M4 (2026-12-03) — write side for Outlook

The M4 prompt still says categories; the owner confirmed **folders** (decision after M1) at the start of
M4, and decided: **new top-level folders go inside the Inbox**; the **shared-rule rename choice is done
in M4**.

What exists now:
- `graph.check_write`: the closed list of writes — PATCH `me/messages/{id}` (`isRead`, `importance`
  normal/high only), POST `me/messages/{id}/move` (`destinationId`; never deleteditems, junkemail,
  recoverableitemsdeletions, sentitems, drafts, outbox, searchfolders), POST
  `me/mailFolders/{id}/childFolders` and PATCH `me/mailFolders/{id}` (`displayName` only). Anything else
  raises before a request is sent (a bad item stops the whole `write_batch`). Message writes get
  `?$select=id,parentFolderId` and `Prefer: return=minimal`; `write_batch` keeps only status and error
  text, never a response body. `write` (single) is used for folders only.
- `outlook.write_messages`: PATCH read/importance first, then move, `$batch` of 20, throttled items
  retried (shared `_run_batch`); a message whose PATCH fails is not moved. Returns `{id: reason}`.
- `OutlookProvider.modify` translates a settled group into those calls: the folder in `add` is the
  destination (`INBOX` → `inbox`, `ARCHIVE` → `archive`, `Folder:<id>` → id, refused unless it is a
  synced custom folder outside Junk/Deleted Items, checked against `outlook.folders`); `UNREAD`/`IMPORTANT`
  → isRead/importance. `after_change` writes `messages.folder_id`. The stored `web_link` changes after a
  move (its ItemID is not immutable) and is refreshed by the next delta sync.
- `_apply_label_groups` (shared): partial failures are reported (`failed`: count, reasons, ids) and kept
  out of `actions.changes`; for one-folder providers a move only goes ahead if the message is still in
  the folder the preview saw (apply syncs first). Undo for Outlook (`_undo_moves`) gives each message back
  what it lost in one change, only if it is still where the action left it (`left_as_they_are`
  otherwise). The labels in `actions.changes` already name the source folder (`INBOX`/`ARCHIVE`/
  `Folder:<id>`), so no separate folder record was needed.
- Folders: `create_labels` → `write_create_folder` (inside the Inbox, reusing existing parts);
  `rename_label` renames in place (only the last part of the path may change; moving folders refused);
  `merge_labels` moves every message from A to B, A stays. **Folder names in the index are now written
  from the Inbox down** (`Finance` for Inbox/Finance); a top-level folder with the same first name keeps
  the plain name and the Inbox one becomes `Inbox/<name>`. `sync_labels` = `outlook.refresh_labels`
  (rebuilds the labels table only; the folder snapshot of the delta sync is left alone).
- Shared rules (Decisions, "Shared rules and label renames"): `rules.rename_impact` splits affected rules
  into local and shared (shared = also runs on another account **that has labels in the index**, so an
  account never synced does not trigger the question). With shared ones and no `rules_scope`, rename/merge
  answer with a question and create no plan. `both`: rules renamed in place; the other mailbox's label with
  the same name is renamed (rename) or merged (merge, when it has both labels) in the same plan/action
  (`meta.other_renames` / `meta.other`, `changes.other`), undone together. `this`: the original keeps the
  old names and loses this account in `accounts`; a copy (`<rule> (<account>)`, or `rule_copy_names`) runs
  only here; undo deletes the copy and restores `accounts`.

To check on the real account (first one-message test):
- That the move answer is small (we never read it, but `return=minimal` and `$select` should make
  Graph send 204 or `id,parentFolderId`). Not verifiable from tests.
- That `destinationId: "inbox"` / `"archive"` (well-known names) are accepted by move.
- After a sync, `unverified` stays 0 for the moved message (the move arrives as rm + add in delta).

For M5: rules convert to `messageRules` with `moveToFolder` (folder ids from `Folder:<id>`), never
`delete`/`moveToFolder` Junk/Deleted Items; `graph.check_write` needs one more entry (POST/DELETE of a
rule this server created — DELETE only for undo of its own rule, as Gmail filters do).

### M5 (2026-12-03) — Outlook inbox rules

The M5 prompt still says `assignCategories`; with the folders decision the actions are `moveToFolder`
(the rule's one folder, or Archive when it archives), `markAsRead`, `markImportance` and
`stopProcessingRules`. Categories are never assigned.

What exists now:
- `outlook_rules.py`: `convert(con, rule)` → `Conversion(body, blockers, notes)`; `convert_all`,
  `report_item`, `describe`. Predicates used: `fromAddresses` (from_addr), `senderContains`
  (`@domain` and `.domain` for from_domain; Outlook also matches the sender's name, noted),
  `subjectContains` (subject_contains / subject_any / preset phrases), `headerContains`
  (`List-Unsubscribe` for has_list_unsubscribe). A list inside one predicate is OR and predicates are
  ANDed, so: one predicate of each kind (two subject conditions → blocker), `any_of` only when every
  branch is the same single predicate (lists merged), `exclude` only when it is one kind of predicate.
  Blockers: auth_fail, bulk, subject_regex, ids, unread, in_spam/in_trash, dates, labels, no_user_labels,
  category, gmail_query, in_inbox=false, Cleanup/Suspicious targets, >1 folder, Junk/Deleted sub-folder
  as target, disabled.
- `sequence` = the saved rule's priority (1..2,000,000); `stopProcessingRules` = stop_processing;
  `displayName` = `safe-mail-mcp: <rule>`.
- **Security guard**: a rule that takes mail out of the Inbox (archive, or a folder other than Security /
  Security/Codes) gets `exceptions.subjectContains` = the broad security/code words
  (`gmail_filters.GUARD`). **How Outlook combines several exception predicates is not verified**, so if
  such a rule has an exception of another kind (e.g. a sender) it does not convert; a subject exception is
  merged into the guard's list. If the owner confirms that exceptions are OR'ed, this can be relaxed.
- `graph.check_write`: POST `me/mailFolders/inbox/messageRules` (keys displayName, sequence, isEnabled,
  conditions, exceptions, actions; actions only move/markAsRead/markImportance/stopProcessingRules, no
  Deleted Items/Junk destination; predicates only the four above; conditions required) and DELETE
  `me/mailFolders/inbox/messageRules/{id}` (nothing else may be deleted). The server deletes only the id an
  action recorded.
- Tools: `outlook_rules_report()` (read-only) and `create_outlook_rule(rule_id)` (preview, plan kind
  `outlook_rule`, `meta.body`). apply refuses if an inbox rule with the same displayName or the same
  conditions/exceptions/actions exists; the preview warns if this server already created one for the
  rule. undo deletes that rule (404 = already gone, noted).
- **Fix to M4 found here**: `GraphClient.write` sent `Prefer: return=minimal` for every write, so creating
  a folder could have answered without its id. Now only message writes ask for it.

To check on the real account (one-rule test): that Graph accepts the rule as built (especially
`senderContains` with `@domain`, `moveToFolder` with the Archive folder's id, `sequence` values), and how
it shows in Outlook web (Settings → Mail → Rules).

### M6 (2026-12-03) — deployment and documentation

- Deployment follows the M0 decision: **one server for both accounts**. Nothing changes in Nginx Proxy
  Manager or Pocket ID; the only additions are `OUTLOOK_CLIENT_ID` in `.env` (already in
  `.env.example`), `data/outlook_token_cache.json` (created by `auth outlook` in the container), and
  `sync-loop` syncing both accounts (already so since M2). The Pi was already running with Outlook signed
  in; updating is `git pull` + `docker compose up -d --build`. Guide: `deploy/pi/GUIA-parte2.md` §11
  (Entra app, sign-in, first sync, checks, expired session), diagram and panic button updated.
- Privacy page: Microsoft listed field by field (message metadata through Graph with explicit `$select`,
  headers received but only auth results and list/bulk markers kept, folder and category names, inbox
  rules read to avoid duplicates and created from the owner's rules, profile permission only for
  sign-in), storage of Microsoft's sign-in cache on the Pi, metadata of each request goes to Claude for
  both accounts, revocation at account.live.com/consent/Manage. Home page mentions both mailboxes.
- README: intro, principles (Graph `$select`, closed write list, Microsoft permissions), how it works,
  Outlook setup. CLAUDE.md: privacy page must follow what the code selects/stores/writes, plan finished
  and its open items, Outlook commands and deployment facts.

### After M6 (2026-12-03) — fix: `$batch` ids that differ only in case

Bug seen by the owner: `merge_labels("Bancomer", "Bancos", account="outlook")` failed in `apply_action` with
"Request Id … has to be unique in a batch": 242 of 350 messages moved, no action recorded.

Cause (confirmed on the real index, read-only): the request id inside `$batch` was the message id, and
**Graph compares batch request ids without regard to case**, while Outlook immutable ids are case-sensitive.
Bancomer had 3 pairs of different messages whose ids differ only in case (e.g. `…jKswAA` / `…jKSwAA`).
Not a duplicate in the index (PK `(account, id)`) nor a JOIN (merge reads one table). The 400 refused the
whole batch, the exception aborted apply after earlier batches had moved, so nothing was recorded. The same
latent bug existed in the sync's removal verification (`batch` of GETs by message id).

Fix: `_run_batch` uses request ids "1".."20" mapped back to the caller's keys; `batch`/`write_batch` send a
repeated id once; `write_batch` turns a batch refused as a whole (or a network error) into per-item
failures. `_apply_label_groups` validates every group first (`Provider.check_change`), records what
changed even if a group fails (Outlook), and a plan with failures stays open so applying it again retries
only the rest (new action each time; merge rule renames only on the first run). `merge_labels` previews
list security notices/codes among the moved messages (`security_notices_included`) instead of holding them
back: a merge only moves mail that is already filed. The fake Graph now refuses case-insensitively repeated
batch ids, like Graph.

For the owner: the 242 already moved have no action (cannot be undone with `undo_action`); a new
`merge_labels("Bancomer", "Bancos", account="outlook")` moves only what is left.

---

## Decisions (agreed or recommended)

| Topic | Decision |
|---|---|
| Same repo | Yes. Outlook is a second provider of `safe-mail-mcp`, sharing index, plans, undo, rules, digest and the MCP tools. |
| One server for both accounts | **Recommended, confirm in M0.** One container, one `/mcp` endpoint, one Pocket ID client, one claude.ai connector; tools take `account="gmail" \| "outlook"` (default `"gmail"`, so nothing changes for existing use). A separate service at `/outlook/mcp` needs a second NPM route, OIDC client and connector for no real gain. |
| Gmail must not change | M0 refactors with zero behavior change: the existing tests pass untouched. |
| Auth | MSAL, public client, device code flow, authority `https://login.microsoftonline.com/consumers`, delegated scopes `offline_access User.Read Mail.ReadWrite MailboxSettings.ReadWrite`. `CLIENT_ID` is not a secret (env `OUTLOOK_CLIENT_ID`). Token cache in the data dir, `0600`, never in the repo. Login once: `docker compose exec email-mcp safe-mail-mcp auth outlook`. |
| Metadata only | Every Graph message request uses an explicit `$select`; never `body`, `bodyPreview`, `uniqueBody`, attachments. Graph returns `bodyPreview` by default without `$select`. |
| Stable IDs | Always send `Prefer: IdType="ImmutableId"`; index and undo rely on IDs surviving moves. |
| Still vetoed | No send, no delete, no move to Deleted Items/Junk, no category deletion, no unsubscribe. |
| Outlook labels are folders (owner, after M1; implement in M2–M5) | (M4: top-level folders created by this server go **inside the Inbox**.) In Outlook a "label" is a **folder**: custom folders are the user labels (index pseudo-labels `Folder:<id>`, `user_label_prefix = "Folder:"`, names in `labels` like Gmail's), well-known folders map to the system labels (Inbox → `INBOX`, Sent Items → `SENT`, Drafts → `DRAFT`, Junk → `SPAM`, Deleted Items → `TRASH`); Archive and any other folder mean "not in INBOX". A message is in exactly one folder, so: **adding a label = moving** to that folder (it also leaves the Inbox, so `archive` is implied); a rule may add **at most one** folder label in Outlook (more is a validation error for Outlook, or the rule is skipped there with the reason); with several matching rules the first one (priority) decides the folder; `remove_labels` of a folder = move back to the Inbox. `archive` alone = move to Archive. Undo moves each message back to the folder it was in (recorded per message). `create_labels` creates folders (`A/B` = sub-folder B of A; where top-level ones go is decided in M4); `rename_label` renames the folder (folders can be renamed, unlike categories); `merge_labels` moves every message from folder A to folder B and leaves A empty (never deleted). Read state and `mark_important` (`importance = high`) stay as message properties. Outlook inbox rules (M5) use `moveToFolder` instead of `assignCategories`. |
| Shared rules and label renames (agreed after M0, implement in M3/M4) | When `rename_label` or `merge_labels` touches a label used by a **shared** rule (no `accounts`, or both accounts), the preview asks: apply to both mailboxes or only this one? **Both**: the label is renamed in both mailboxes in one plan (if the other mailbox has a label/category with that name; if not, only the rule changes) and the rule stays shared with the new name. **Only this one**: the original rule keeps the old name and becomes `accounts=[<other account>]`; a copy with the new name is created with `accounts=[<this account>]`, named e.g. `<rule> (outlook)` (rule names are unique; the preview proposes the name and the user can change it). `undo_action` reverts everything together: deletes the copy, restores the original's scope, renames the label back. Rules already limited to one account: no question. |

## Gmail → Outlook mapping

| Concept | Gmail (today) | Outlook |
|---|---|---|
| Message location | Labels, many per message | Exactly one folder + any number of categories |
| `INBOX` | label | message is in the Inbox folder |
| Archive | remove `INBOX` | move to the Archive folder (undo = move back to the folder it came from) |
| `SENT` / `DRAFT` | labels | Sent Items / Drafts folders |
| `SPAM` / `TRASH` | labels, indexed, excluded by default | Junk Email / Deleted Items folders, same treatment |
| User labels | `Label_*` ids | **custom folders** (owner's decision after M1); index ids `Folder:<id>`; adding one = moving the message there. Categories are not used |
| `UNREAD` | label | `isRead = false` |
| `IMPORTANT` | label | `importance = high` (recommended in M1; flags left to the user) |
| Custom folders | n/a | pseudo-label per folder (e.g. `Folder:<id>`), so moves are visible. The owner has 58, used heavily (M1) |
| `auth_fail`, newsletter | headers | `internetMessageHeaders`, selected in the delta query itself: one Microsoft Authentication-Results (spf, dkim, dmarc, compauth), List-Unsubscribe, List-Id, Precedence; SCL header available |
| `user_wrote_to_them` | SENT recipients | Sent Items recipients |
| Thread | `threadId` | `conversationId` |
| Gmail categories | `CATEGORY_*` | none; `inferenceClassification` (focused/other) is the closest (decide in M2) |
| Web link | `mail.google.com/mail/u/<addr>/#all/<thread>` | Graph `webLink` (`outlook.live.com/owa/?ItemID=…`), stored per message; its ItemID is not the immutable id, so refresh it when the message moves |
| Filters | Gmail filters: no order, search syntax only | `messageRules`: ordered `sequence`, `stopProcessingRules`, `headerContains` (List-Unsubscribe rules may convert) |
| Rename label | `labels.patch` | category display name is read-only (Graph docs; not tried): rename = new category + reassign messages; old one stays |

## Things to verify early (M1)

1. `Prefer: IdType="ImmutableId"` works with delta queries and `$batch`.
2. Whether delta responses can include `internetMessageHeaders`; if not, fetch headers separately in
   batches of 20 and measure the cost.
3. Whether `outlookCategory.displayName` can be changed.
4. Folder list of the real account (custom folders? Archive exists?).
5. `webLink` format for personal accounts.
6. Authentication-Results present on outlook.com mail and its format (compauth, spf, dkim, dmarc).

## Risks

- **Moves look like deletions** in per-folder delta: a message archived shows as removed from Inbox
  and added to Archive. A row leaves the index only if it is gone from every tracked folder; count
  `removed_from_index` from rows actually deleted (the Gmail 3,925 bug must not come back).
- Refactor regressions in Gmail: mitigated by M0 rule "tests untouched and green".
- Graph throttling: 429/503 with `Retry-After`, exponential backoff, `$batch` of at most 20.
- Refresh token for personal accounts expires after long inactivity; the sync loop keeps it alive.

---

## M0 Provider layer

Goal: Gmail moves behind a provider interface and the shared parts become account-aware, with no
change in behavior. No Outlook code yet.

### Prompt

```
Read CLAUDE.md and docs/outlook-plan.md. We are doing milestone M0 (provider layer) of the Outlook
plan. No Outlook code in this milestone.

1. Explore the code (server.py, gmail.py, store.py, query.py, rules.py, digest.py, gmail_filters.py,
   cli.py, tests/). List every place that assumes Gmail: gmail.ACCOUNT uses, label id conventions
   (Label_, CATEGORY_*), state keys, plan kinds, filter conversion, links.
2. Propose the design, then STOP and wait for my OK:
   - a Provider interface (sync, fetch metadata, modify labels/folders, create label/category,
     rename, links, filters/rules export) and where it lives;
   - how tools get `account` (default "gmail"), and how account-unaware pieces become aware:
     the rules table (add account column? rules per account or shared?), state keys
     (rules.cursor, rules.auto_preview, digest.*), digest_seen;
   - one server for both accounts (recommended in the plan) vs a separate service; confirm with me;
   - what changes in the Gmail code and the risk.
3. After my OK: implement it with ZERO behavior change for Gmail. The existing tests must pass
   without editing them (adding new tests is fine). Migrations additive.
4. Run uv run pytest -q, commit, update the Status table and Handoff notes in docs/outlook-plan.md,
   add a short entry to a new session log docs/<date>-sesion-outlook.md (Spanish), and tell me
   what to check. Do not push.
```

Done when: Gmail tests pass untouched; tools accept `account`; design recorded in Handoff notes.

## M1 Outlook login + Graph check

Goal: `safe-mail-mcp auth outlook` works (device code), token cache persisted, and a read-only check
answers the "Things to verify early" list against the real account.

### Prompt

```
Read CLAUDE.md and docs/outlook-plan.md (Status, Handoff notes, Decisions, Things to verify early).
We are doing milestone M1. My Entra app CLIENT_ID is: <PASTE CLIENT_ID>.

1. Add msal as a dependency and an Outlook auth module: public client, authority
   https://login.microsoftonline.com/consumers, scopes offline_access User.Read Mail.ReadWrite
   MailboxSettings.ReadWrite, device code flow via `safe-mail-mcp auth outlook` (prints the code and
   URL; works inside `docker compose exec`). Persist the MSAL cache in the data dir with 0600, never in
   the repo; silent refresh afterwards; clear error telling me to run auth again if refresh fails.
   CLIENT_ID comes from env OUTLOOK_CLIENT_ID (add it to deploy/pi/email-mcp/.env.example).
2. A Graph client: always `Prefer: IdType="ImmutableId"`, explicit $select (never body/bodyPreview/
   uniqueBody/attachments), 429/503 handling with Retry-After + backoff, $batch helper (max 20).
3. A read-only check command (e.g. `safe-mail-mcp outlook-check`) that answers each item of
   "Things to verify early" WITHOUT printing subjects or senders (counts, field names, formats only).
   I will run it myself and paste you the output.
4. Tests with mocked HTTP for auth cache handling, the Graph client headers/$select and throttling.
5. Run tests, commit, update Status + Handoff notes (put the check results there once I paste them,
   and adjust the mapping table if something differs), session log entry. Do not push.
Never call write endpoints against my account.
```

Done when: auth works on the PC or Pi, check output recorded, mapping table confirmed or corrected.

## M2 Outlook sync, index_status, search

Goal: the Outlook mailbox is in the index (same tables, `account="outlook"`), kept fresh by delta.

### Prompt

```
Read CLAUDE.md and docs/outlook-plan.md (Status, Handoff notes, mapping table, Risks). We are doing M2.

1. Outlook provider sync: full sync of every mail folder (including custom folders, Junk Email and
   Deleted Items), then incremental with per-folder delta queries, storing each deltaLink.
   Map to the index as in the mapping table (folders as pseudo-labels, categories as Cat:<name>,
   isRead -> UNREAD, conversationId -> thread_id, headers -> list_unsubscribe, list_id, bulk,
   spf/dkim/dmarc). Use the Handoff notes for how headers are fetched.
2. Moves must not delete: a row leaves the index only when the message is gone from all folders.
   removed_from_index counts rows actually deleted; also report raw delta events.
3. sync-loop syncs both accounts; a failure in one must not stop the other.
4. index_status and search work with account="outlook" (by_folder breakdown, links from webLink).
5. Tests with mocked Graph responses: paging, deltaLink reuse, a move between folders, a real
   deletion, Junk/Deleted Items excluded from search by default, header parsing, removed count.
6. Run tests, commit, update Status + Handoff notes, session log. Tell me how to run the first full
   sync on the Pi and what to check with index_status. Do not push.
```

Done when: tests pass; owner ran a full sync and `index_status(account="outlook")` looks right.

## M3 sender_stats, rules preview, digest

Goal: all read-side tools work for Outlook.

### Prompt

```
Read CLAUDE.md and docs/outlook-plan.md. We are doing M3 (read side for Outlook).

1. sender_stats with account="outlook" (newsletter %, bulk %, auth_fail, user_wrote_to_them from
   Sent Items recipients, sample subjects).
2. run_rules / describe_rules for Outlook: decide (and record) whether saved rules are per account
   or shared, and how label names in rules map to categories. Preview only in this milestone.
3. digest for Outlook, and a combined digest over both accounts if the design allows it.
4. Tests with Outlook-shaped rows (generic data only). Run tests, commit, update Status + Handoff
   notes, session log. Tell me which read-only calls to try in a new claude.ai conversation.
   Do not push.
```

## M4 Changes: categories, archive, read; apply/undo

Goal: preview → apply → undo for Outlook.

### Prompt

```
Read CLAUDE.md and docs/outlook-plan.md. We are doing M4 (write side for Outlook).

1. create_labels for Outlook creates categories (masterCategories).
2. Plans for Outlook: add/remove categories, archive (move to Archive; undo moves back to the
   original folder recorded per message), mark read/unread, importance. Use $batch (max 20) with
   throttling handling; record only effective changes so undo is exact; partial failures reported.
3. run_rules plans and merge_labels work for Outlook; rename_label follows what M1 found about
   category renames (never delete the old category).
4. Guards and principles unchanged: nothing destructive, nothing sent.
5. Tests with mocked Graph ($batch responses, partial failure, undo of a move).
6. Run tests, commit, update Status + Handoff notes, session log. Tell me how to test with ONE
   message first. Do not run apply_action against my mailbox; I will do it myself.
```

## M5 Outlook inbox rules from saved rules

Goal: the equivalent of Gmail filters, using Outlook `messageRules`.

### Prompt

```
Read CLAUDE.md and docs/outlook-plan.md. We are doing M5 (Outlook inbox rules).

1. Convert saved rules to messageRules: conditions (senderContains, fromAddresses, subjectContains,
   headerContains, ...), actions limited to assignCategories, moveToFolder (Archive only),
   markAsRead, markImportance; use sequence and stopProcessingRules to keep priority (unlike Gmail).
   Report which rules cannot convert and why (auth_fail, Cleanup/Suspicious "wrote to them" guard,
   regex...). Archiving rules must never archive security/code subjects (exceptions).
2. create_outlook_rule(rule_id): preview with plan_id; apply_action creates it (never twice);
   undo_action removes only the rule it created.
3. Tests with mocked Graph. Run tests, commit, update Status + Handoff notes, session log.
   Do not create rules in my mailbox; I will.
```

## M6 Deploy + docs

### Prompt

```
Read CLAUDE.md and docs/outlook-plan.md. We are doing M6 (deployment and documentation).

1. Deployment on the Pi following the decision recorded in M0 (one server for both accounts unless
   we changed it): env vars, data files, sync-loop for both accounts, docker compose changes. Give me
   the exact commands, and the Nginx Proxy Manager / Pocket ID changes only if the design needs them.
2. Privacy page (src/safe_mail_mcp/site/privacy.html): add Microsoft accurately (what is read,
   where it is stored, that metadata of each request goes to Claude).
3. README: Outlook setup and per-account tools. CLAUDE.md: anything new a future session must know.
   Session log entry. Mark the plan done.
4. Run tests, commit. Do not push.
```
