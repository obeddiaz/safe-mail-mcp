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

| Milestone | State | Commit | Notes |
|---|---|---|---|
| M0 Provider layer | done | da83a50 | Gmail unchanged (tests untouched, real-index outputs identical) |
| M1 Outlook login + Graph check | in progress | 4b06e33 | Code done; waiting for the owner's `auth outlook` + `outlook-check` output |
| M2 Outlook sync, index_status, search | todo | | |
| M3 sender_stats, rules preview, digest | todo | | |
| M4 Changes: categories, archive, read; apply/undo | todo | | |
| M5 Outlook inbox rules from saved rules | todo | | |
| M6 Deploy + docs | todo | | |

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
- Still to do in M1: the owner runs `safe-mail-mcp auth outlook` and `safe-mail-mcp outlook-check`
  (PC: `OUTLOOK_CLIENT_ID=... uv run ...`; Pi: `docker compose exec email-mcp ...`) and pastes the output;
  then record the answers here and correct the mapping table.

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
| Shared rules and label renames (agreed after M0, implement in M3/M4) | When `rename_label` or `merge_labels` touches a label used by a **shared** rule (no `accounts`, or both accounts), the preview asks: apply to both mailboxes or only this one? **Both**: the label is renamed in both mailboxes in one plan (if the other mailbox has a label/category with that name; if not, only the rule changes) and the rule stays shared with the new name. **Only this one**: the original rule keeps the old name and becomes `accounts=[<other account>]`; a copy with the new name is created with `accounts=[<this account>]`, named e.g. `<rule> (outlook)` (rule names are unique; the preview proposes the name and the user can change it). `undo_action` reverts everything together: deletes the copy, restores the original's scope, renames the label back. Rules already limited to one account: no question. |

## Gmail → Outlook mapping

| Concept | Gmail (today) | Outlook |
|---|---|---|
| Message location | Labels, many per message | Exactly one folder + any number of categories |
| `INBOX` | label | message is in the Inbox folder |
| Archive | remove `INBOX` | move to the Archive folder (undo = move back to the folder it came from) |
| `SENT` / `DRAFT` | labels | Sent Items / Drafts folders |
| `SPAM` / `TRASH` | labels, indexed, excluded by default | Junk Email / Deleted Items folders, same treatment |
| User labels | `Label_*` ids | categories (by display name); index ids like `Cat:<name>` |
| `UNREAD` | label | `isRead = false` |
| `IMPORTANT` | label | `importance = high` (and/or flag; decide in M1) |
| Custom folders | n/a | pseudo-label per folder (e.g. `Folder:<id>`), so moves are visible |
| `auth_fail`, newsletter | headers | `internetMessageHeaders`: Authentication-Results, List-Unsubscribe, List-Id, Precedence |
| `user_wrote_to_them` | SENT recipients | Sent Items recipients |
| Thread | `threadId` | `conversationId` |
| Web link | `mail.google.com/mail/u/<addr>/#all/<thread>` | Graph `webLink` property (metadata) |
| Filters | Gmail filters: no order, search syntax only | `messageRules`: ordered `sequence`, `stopProcessingRules`, `headerContains` (List-Unsubscribe rules may convert) |
| Rename label | `labels.patch` | category display name is probably read-only: rename = new category + move messages; old one stays (verify in M1) |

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
