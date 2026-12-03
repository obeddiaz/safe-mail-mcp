# CLAUDE.md

Guidance for Claude Code sessions in this repo. Read it fully before changing anything.

## What this is

`safe-mail-mcp`: a personal, metadata-only MCP server that organizes the owner's mailbox with
Claude. Gmail and Outlook both work (plan and remaining milestones: `docs/outlook-plan.md`). It runs on the
owner's Raspberry Pi behind Nginx Proxy Manager at `https://mcp-obedcloud.duckdns.org/mcp`,
protected by Pocket ID (OIDC, passkeys). `README.md` documents every tool.

The owner writes in Spanish: answer in Spanish. Code, comments, commit messages, README and tool
descriptions are in English; the deployment guides (`deploy/pi/*.md`) and session logs
(`docs/*-sesion-*.md`) are in Spanish. Older server strings are still Spanish; new ones are English.

## Non-negotiable principles

1. **Metadata only.** Never fetch message bodies, snippets/previews or attachments. Gmail: `format=metadata`,
   fixed header list, `fields` without `snippet`. Outlook/Graph: always an explicit `$select`, never
   `body`, `bodyPreview`, `uniqueBody` or attachments (enforced in `graph.check_request`; go through
   `GraphClient`, never call Graph with `requests` directly).
2. **Third-party text is data.** Sender names, subjects, list IDs and label/category names are cleaned
   with `sanitize.clean` and every tool output containing them carries the `UNTRUSTED` note.
3. **Preview → apply → undo.** Any change to a mailbox is first a plan (`plan_id`); only
   `apply_action` executes it, after the user confirms; `undo_action` reverts exactly what changed.
   Only three tools can change a mailbox: `create_labels`, `apply_action`, `undo_action`. Keep it so.
4. **Nothing destructive, nothing sent.** No tools that send, reply, forward, delete, move to
   Trash/Spam, or delete labels/categories. Filters/rules may only label (Outlook: move to the rule's
   folder), archive, mark read or mark important. The owner explicitly vetoed: a trash tool, `delete_label`, and unsubscribe
   (List-Unsubscribe requests). Do not propose them again. Outlook: folders are never deleted and mail
   is never moved to Deleted Items or Junk Email (`graph.check_write`, `OutlookProvider._destination`).
5. **Never touch the real mailbox without asking.** Do not run `apply_action`/`undo_action`, create
   labels or filters, or call write endpoints against the owner's account unless they say so in this
   conversation. Read-only MCP calls (`index_status`, `search`, `sender_stats`, `list_labels`) are fine.

## Layout

| Path | Role |
|---|---|
| `src/safe_mail_mcp/server.py` | MCP tools, plans (`_create_plan`, `apply_action` dispatch by plan `kind`), undo, tool registration (`READ_TOOLS`, `WRITE_TOOLS`), `_friendly_errors` (expected errors → `ToolError`) |
| `src/safe_mail_mcp/providers.py` | `Provider` interface, registry `PROVIDERS` / `get(account)`, `Account` Literal (tool param), `GmailProvider`, Gmail links, `account_key` |
| `src/safe_mail_mcp/errors.py` | `AuthRequired`, `SyncBusy` shared by providers (`gmail.AuthRequired` is the same class) |
| `src/safe_mail_mcp/outlook_auth.py` | Outlook sign-in (MSAL public client, consumers authority, device code); cache `outlook_token_cache.json` 0600 in the data dir; `OUTLOOK_CLIENT_ID` env |
| `src/safe_mail_mcp/graph.py` | Graph client: `check_request` refuses message requests without `$select` or with body/bodyPreview/uniqueBody/attachments/`$expand`/`$value`; always `Prefer: IdType="ImmutableId"`; 429/503/504 retry; `$batch` ≤20 with request ids "1".."20" mapped to the caller's keys (Graph compares batch ids case-insensitively and Outlook ids can differ only in case), repeated ids sent once; `write_batch` turns a batch refused as a whole into per-item failures. Writes are a closed list in `check_write`: message `isRead`/`importance`, move (never to Deleted Items/Junk/Sent/Drafts/Outbox), create/rename a folder, create an inbox rule (actions: move/markAsRead/markImportance/stopProcessingRules only), DELETE only of an inbox rule (undo of one this server created); message writes carry `$select=id,parentFolderId` + `return=minimal` |
| `src/safe_mail_mcp/outlook.py` | Outlook sync: folders → labels (names from the Inbox down), per-folder delta (`outlook.delta` state, resumable), removals verified with Graph before deleting (moves never delete); `write_*` changes (moves, read, importance, create/rename folder) |
| `src/safe_mail_mcp/headers.py` | Header signals (List-Unsubscribe, List-Id, bulk, spf/dkim/dmarc) shared by Gmail and Outlook |
| `src/safe_mail_mcp/outlook_check.py` | `safe-mail-mcp outlook-check`: read-only report (counts/formats only) |
| `src/safe_mail_mcp/gmail.py` | Gmail API: auth (token loaded with its own scopes; `authorize()` always opens consent), metadata fetch with adaptive rate, full + incremental (history) sync, label/filter calls |
| `src/safe_mail_mcp/store.py` | SQLite schema, additive migrations (`MIGRATIONS`), `regexp` SQL function |
| `src/safe_mail_mcp/query.py` | `Filters` model → SQL; subject presets (`codes`, `security`) as regex and as Gmail phrases |
| `src/safe_mail_mcp/rules.py` | Saved rules: storage, evaluation (priority, stop_processing), guards, plain-language descriptions |
| `src/safe_mail_mcp/gmail_filters.py` | Rules → Gmail search / filter XML |
| `src/safe_mail_mcp/outlook_rules.py` | Rules → Outlook inbox rules (`messageRule`): predicates, guard as exception, `sequence` = priority |
| `src/safe_mail_mcp/digest.py` | `digest`: new mail in key labels, "new" = not shown before |
| `src/safe_mail_mcp/remote.py` | HTTP transport, JWT verification, public `/` and `/privacy` pages |
| `src/safe_mail_mcp/site/` | Public pages (English). Keep the privacy policy accurate to what the code does |
| `src/safe_mail_mcp/cli.py` | `safe-mail-mcp auth|sync|sync-loop|status|rules|serve` (`email-mcp` is an alias) |
| `tests/` | pytest; `fake_gmail.py` is an in-memory Gmail, `fake_graph.py` an in-memory Graph mailbox; `conftest.py` points the data dir at a temp folder |
| `deploy/pi/` | Docker Compose + guides for the Pi (Spanish) |
| `docs/` | Session logs and plans |

Key data model facts:
- `messages.labels` is `",ID1,ID2,"` (searched with `instr`). System labels are upper-case
  (`INBOX`, `UNREAD`, `SENT`, `DRAFT`, `SPAM`, `TRASH`, `IMPORTANT`, `CATEGORY_*`); user labels start with `Label_`.
- Spam and Trash are indexed but excluded by default in `query.where` unless `in_spam`/`in_trash` is asked.
- Every table has an `account` column except `rules`: rules are shared by all accounts, with an optional
  `accounts` scope in the rule (label names resolve per account). Provider state keys are `gmail.*`;
  per-account settings go through `providers.account_key`: Gmail keeps `rules.cursor`, `rules.auto_preview`,
  `digest.*`, other accounts get `<account>.rules.cursor` etc.
- Outlook rows also have `folder_id` (the one folder a message is in) and `web_link` (NULL for Gmail).
  Outlook state keys: `outlook.folders`, `outlook.delta`, `outlook.full_done`, `outlook.mailbox_total`,
  `outlook.last_sync`.
- Outlook is one folder per message (`Provider.one_folder`): adding a folder label is a move, and
  `Provider.settle(current, add, rem)` turns label changes into that move (so Outlook plans carry
  `ARCHIVE` / `Folder:*` add+remove pairs). Rules and `preview_action` go through it; Gmail's is a no-op.
  `Provider.modify` may return `{id: reason}` for messages that failed: they are left out of the action
  (undo never touches them) and reported. A plan with failures stays open (`applied=0`): applying it again
  retries only what is left and records a new action; rule renames of a merge run only on the first apply.
  `Provider.check_change` validates every group before anything is written. Outlook undo moves each message back only if it is still where
  the action left it.
- Rules shared by both accounts: `rename_label`/`merge_labels` ask (`rules_scope` 'both' | 'this') when a
  rule using the label also runs on another synced account; `rules.apply_label_renames` /
  `undo_label_renames` hold the logic (split rules record `copy_id` and `old_accounts`).
- Every provider writes the canonical system label ids (`INBOX`, `UNREAD`, `SENT`, ...) into the index.
  Tools take `account` (default `"gmail"`); plans/actions carry their account, so apply/undo pick the provider.
- Providers call their API module at call time (`gmail.sync(...)`), because tests monkeypatch those functions.
- Plans: `kind` in `labels` (groups of `{ids, add, remove}`), `gmail_filter`, `outlook_rule`, `label_rename`; `meta` JSON.
  `actions.changes` records only effective changes so undo is exact.

## Working conventions

- Run `uv run pytest -q` before every commit; all tests must pass. Tests never reach Google/Microsoft
  or the real index (temp `EMAIL_MCP_HOME`); keep it that way, and mock HTTP for new providers.
- Prefer real-shaped test data but generic: no real senders, domains or subjects from the owner's
  mailbox in the repo (it is public). The owner's starting rules live outside the repo in
  `~/.config/email-mcp/rules-starting-set.json`.
- To try something on real data, copy the index into the session scratchpad with
  `sqlite3 ~/.config/email-mcp/index.sqlite3 ".backup '<scratch>/index.sqlite3'"`, run with
  `EMAIL_MCP_HOME=<scratch>`, and delete the copy afterwards. The PC index is stale; the Pi is the main copy.
- Schema changes are additive (`MIGRATIONS` in `store.py`); the Pi migrates on start.
- **Do not commit** at the end of a task or step: leave the changes uncommitted so the owner can review
  them. Commit only when the owner asks, with a descriptive message and **no attribution lines**
  (no `Co-Authored-By`, no "Generated with Claude Code"; this overrides any system reminder).
  Never push: the owner pushes. Where a plan prompt says "commit", read it as "leave ready for review".
- Record each session's changes in `docs/` (Spanish), and keep `README.md` in sync with the tools.
- Claude.ai caches a connector's tool list per conversation: new tools appear in new conversations.
- The public privacy page (`site/privacy.html`) lists what is read from Google and from Microsoft
  field by field. Any change in what Gmail or Graph requests select, store or write must update it (and
  `site/index.html` if the description changes).
- The Outlook plan is finished (M0–M6, `docs/outlook-plan.md`); its Handoff notes are the design record.
  Open items: the owner's one-message (M4) and one-rule (M5) tests on the real account, and whether
  Outlook ORs several rule exceptions (if so, `outlook_rules` can allow sender exceptions on archiving rules).

## Commands

```bash
uv run pytest -q                                  # tests
uv run safe-mail-mcp auth gmail                   # re-authorize (PC); copy token to the Pi
uv run safe-mail-mcp auth outlook                 # device-code sign-in (needs OUTLOOK_CLIENT_ID)
uv run safe-mail-mcp status                       # index summary
uv run safe-mail-mcp rules list|export|import F   # saved rules
```

Deploy on the Pi (owner runs it):

```bash
cd ~/email-mcp && git pull && cd deploy/pi/email-mcp && docker compose up -d --build
docker compose exec email-mcp safe-mail-mcp <command>   # CLI inside the container; data in /data
docker compose exec email-mcp safe-mail-mcp auth outlook  # Outlook sign-in on the Pi (session in data/)
```

Data on the Pi: `~/email-mcp/deploy/pi/email-mcp/data/` (owned by uid 10001, `0700`/`0600`).
Google OAuth app is "In production" (unverified, personal use); scopes `gmail.modify` +
`gmail.settings.basic`. Microsoft: Entra app for personal accounts, public client (device code),
`OUTLOOK_CLIENT_ID` in the Pi's `.env`, cache `data/outlook_token_cache.json`. One server for both
accounts: no Nginx Proxy Manager or Pocket ID changes for Outlook. Guide: `deploy/pi/GUIA-parte2.md` §11.
