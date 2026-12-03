# safe-mail-mcp

Metadata-only MCP server for organizing Gmail and Outlook.com with Claude: rules, labels or folders,
Gmail filters, Outlook inbox rules and cleanup. Every change is previewed, confirmed and undoable. It
never reads message bodies and never sends mail.

It is a personal tool: one person runs it against their own mailboxes, either locally (stdio) or on a
small home server (Raspberry Pi) reachable from claude.ai over HTTPS with OAuth.

## Principles

| Principle | How it is enforced |
|---|---|
| **Metadata only** | Gmail is queried with `format=metadata`, a fixed header list and a `fields` mask without `snippet`. Microsoft Graph requests always carry an explicit `$select` without body, bodyPreview, uniqueBody or attachments (refused in `graph.check_request`). Bodies, snippets and attachments never reach the process. |
| **Third-party text is data** | Sender names, subjects, list IDs and label names are cleaned of control/invisible characters, truncated, and every tool result that contains them carries a note that they are data, not instructions. |
| **Preview → apply → undo** | Tools that change the mailbox only create a *plan* (`plan_id`). Only `apply_action` executes a plan, and it is meant to be called after the user confirms. `undo_action` reverts exactly what was changed. |
| **Nothing destructive** | No tool sends, replies, forwards, deletes or moves mail to Trash/Deleted Items or Spam/Junk. Labels and folders are never deleted. Gmail filters and Outlook rules can only label or move to a folder, archive, mark read or mark important. Graph writes are a closed list (`graph.check_write`). |
| **Minimal permissions** | Google: `gmail.modify` (read metadata, label, archive) and `gmail.settings.basic` (create filters); never `https://mail.google.com/`. Microsoft: `User.Read`, `Mail.ReadWrite`, `MailboxSettings.ReadWrite` (inbox rules). |

Only **three tools can change a mailbox**: `create_labels`, `apply_action` and `undo_action`. All others
read the local index or create previews.

## How it works

```
Gmail API / Microsoft Graph ──(metadata only)──▶ local SQLite index ◀── MCP tools (search, stats, rules, plans)
                                     │
                       plans ──▶ apply_action (after confirmation) ──▶ Gmail / Outlook
                                     └──▶ actions log ──▶ undo_action
```

- **Local index** (`index.sqlite3`): one row per message with sender, recipients, subject, date,
  labels, size, List-Unsubscribe/List-Id presence, bulk markers and SPF/DKIM/DMARC results.
  Spam and Trash are indexed and marked, but left out of searches, stats, rules and plans unless a
  filter asks for them (`in_spam`, `in_trash`).
- **Sync**: a first full download (hours, because of Gmail quotas; run from a terminal), then fast
  incremental syncs from Gmail's history. Outlook syncs folder by folder with Graph delta queries
  (resumable; a move never deletes a row). On the server a loop syncs both accounts every 15 minutes.
- **Plans and actions**: a plan stores, per group of messages, the labels to add and remove. Applying
  it records only the changes that really happened, so undo is exact.

## Tools

**Accounts.** The tools that work on one mailbox take `account`: `"gmail"` (the default, so calls
without it behave as always) or `"outlook"`. `index_status()` without `account` covers every account;
`list_actions(account)` can filter by account. `apply_action` and `undo_action` take the account from
the plan or action. Each provider (`providers.py`) writes the same system label ids (`INBOX`, `UNREAD`,
`SENT`, `DRAFT`, `SPAM`, `TRASH`, `IMPORTANT`) into the index, so filters, rules and the digest are shared.
Outlook is the second provider (plan: [`docs/outlook-plan.md`](docs/outlook-plan.md)). Every tool
except the Gmail-only ones (`gmail_sync`, `export_filters_xml`, `create_gmail_filter`) and the
Outlook-only ones (`outlook_rules_report`, `create_outlook_rule`) takes
`account="outlook"`. Changes go through Microsoft Graph in `$batch` requests of at most 20; a message
that fails is reported (`failed`) and left out of the action, so undo never touches it; applying the
same plan again retries only the failed ones (what already moved counts as `already_in_target_state`).
`merge_labels` points out security notices and login codes among the messages it moves
(`security_notices_included`): they are already filed, so nothing leaves the inbox. In Outlook a label is a **folder**: custom folders are the user
labels (ids `Folder:<id>`, names are the folder path like `Parent/Child`), Inbox/Sent Items/Drafts/Junk
Email/Deleted Items map to `INBOX`/`SENT`/`DRAFT`/`SPAM`/`TRASH` (sub-folders of Junk and Deleted Items
carry `SPAM`/`TRASH` too), Archive is `ARCHIVE`; unread is `UNREAD`, high importance `IMPORTANT`,
categories `Cat:<name>`, Focused Inbox `FOCUSED`. Search links are each message's Outlook web link.
Because a message is in exactly one folder, adding a label in Outlook **moves** the message (out of the
Inbox, or out of the folder it was in), `archive` moves it to Archive and removing the folder it is in
moves it back to the Inbox; a plan or rule may add at most one folder. `create_labels` creates folders
**inside the Inbox** (`A/B` = folder B inside A), so folder names are written from the Inbox down
(`Finance`, not `Inbox/Finance`; if a top-level folder has the same first name, the Inbox one keeps the
`Inbox/` prefix). `rename_label` renames the folder in place (only the last part of the path);
`merge_labels` moves every message from one folder to the other. Undo moves each message back to the
folder it came from (if it is still where the action left it) and restores read state and importance.
Outlook never moves mail to Deleted Items or Junk Email and never deletes a folder. Saved rules are shared by both
accounts (a rule's `accounts` limits it); label names are looked up per account, so in Outlook they
name folders.

### Reading

| Tool | What it does |
|---|---|
| `index_status()` | Totals by folder (Gmail: inbox, archived, sent, drafts, trash, spam; Outlook: inbox, archive, custom_folders, sent, drafts, trash, spam, other, plus `mailbox_total` to compare), unread, last sync. |
| `list_labels()` | Labels with message, unread and in-inbox counts. |
| `search(filters, include_sent, limit, offset)` | Messages matching filters (metadata only), each with its `thread_id` and a `url` that opens the conversation in Gmail web (Outlook: the message's web link). |
| `sender_stats(group_by, filters, …)` | Groups by sender or domain with signals: newsletter %, bulk %, auth failures, Gmail category (Outlook: `focused`, how many landed in the Focused inbox), how often you wrote to them (Sent / Sent Items recipients), sample subjects. |
| `list_actions(limit)` | Applied actions, to review or undo. |
| `gmail_sync()` | Pulls recent changes from Gmail into the index (does not change Gmail). |

### Digest

| Tool | What it does |
|---|---|
| `digest(since, labels, per_label, advance, sync, account)` | Compact list of new mail in the labels that matter (default Jobs/Recruiters, Security, Finance, Review; folders in Outlook), one line per message with a Gmail or Outlook link. `account="all"` gives one section per account, each with its own last check (accounts never synced are left out). Made for a scheduled task. `since="last_check"` shows each message once, even if its label arrived late; `"24h"`, `"7d"` or a date give a fixed window; `advance=false` peeks without marking as seen. Never changes the mailbox. |

### Changing labels on messages

| Tool | What it does |
|---|---|
| `preview_action(filters, add_labels, remove_labels, archive, mark_read)` | Creates a plan and shows count, top domains and samples. Changes nothing. |
| `apply_action(plan_id)` | Executes any plan (labels, rules run, Gmail filter, label rename). Plans expire after 24 h. |
| `undo_action(action_id)` | Reverts an applied action exactly. |
| `create_labels(names)` | Creates labels (`/` nests them). |

### Saved rules

Rules live in the index database and are created and edited from the chat; none are hard-coded.

| Tool | What it does |
|---|---|
| `save_rule(rule)` | Creates or replaces a rule (same name or id replaces it). |
| `list_rules()` / `describe_rules(with_counts)` | The rules as data, or in plain language with their guards and, optionally, how many messages each matches now. |
| `delete_rule(rule_id)` | Removes a rule definition (never mail); returns it so it can be restored. |
| `run_rules(since, rule_ids)` | **Always a dry run**: what each rule would change, with samples, and a `plan_id` for `apply_action`. `since`: `last_sync` (messages indexed after the last applied run), `all`, or a date. In Outlook a rule that adds a folder moves the message there (at most one folder per rule; the first rule that picks a folder wins), and moving out of the Inbox follows the archive guard (except into Security). |
| `set_rules_auto_preview(enabled)` | Makes `gmail_sync` also return a rules preview (never applied). |
| `export_rules()` / `import_rules(rules_json, replace_existing)` | Back up or copy rules as JSON. Import validates all rules before saving any. |

A rule has `name`, `priority` (lower runs first), `enabled`, `filters`, and actions `add_labels`,
`remove_labels`, `archive`, `mark_read`, `mark_important`, plus `stop_processing` (default true: later
rules skip messages this rule took, so one message never gets conflicting labels), and optional
`accounts` (e.g. `["gmail"]`; omitted = every account). Rules are shared by all accounts: label names
are looked up in each account, a rule with a Gmail-only condition (`category`, `gmail_query`) is skipped
elsewhere with the reason, and each account keeps its own `last_sync` cursor and auto-preview setting.

Guards that always apply, however a rule is written:

1. A rule that adds **Cleanup** or **Suspicious** never touches mail from addresses you have written to.
2. A rule that **archives** never archives mail whose subject looks like a security notice or a login
   code, nor mail already labelled Security or Security/Codes.

### Gmail filters

| Tool | What it does |
|---|---|
| `export_filters_xml()` | The rules in Gmail's filter import format (Settings → Filters and Blocked Addresses → Import filters), plus which rules cannot become filters and why. |
| `create_gmail_filter(rule_id)` | Preview of one filter with a `plan_id`; `apply_action` creates it (never twice), `undo_action` removes it. |

Gmail filters only see mail when it arrives, only understand Gmail search, and have no order. So:
rules that depend on authentication results, List-Unsubscribe, regular expressions, dates, or the
"wrote to them" guard cannot become filters; each filter leaves out what earlier overlapping rules
take first; archiving filters never archive security/code subjects. `run_rules` covers the rest.

### Outlook inbox rules

| Tool | What it does |
|---|---|
| `outlook_rules_report()` | Which saved rules can become Outlook inbox rules, what each would do (order, conditions, exceptions, actions), and why the others cannot. |
| `create_outlook_rule(rule_id)` | Preview of one Outlook inbox rule with a `plan_id`; `apply_action` creates it (never twice), `undo_action` removes that rule (and only that one). |

Outlook rules run in order (`sequence` = the saved rule's priority) and can stop the ones after them,
so priority carries over. They see mail when it arrives in the Inbox and only match substrings of the
sender, subject and headers; inside one condition a list means "any of", and different conditions must
all hold. So rules with authentication results, bulk, regular expressions, dates, labels, Gmail
categories, `any_of` across different kinds of conditions, or the "wrote to them" guard cannot convert.
Actions are only: move to the rule's folder (or Archive when it archives), mark read, mark important.
A rule that takes mail out of the Inbox gets the security/code subject words as an exception; if it has
another kind of exception too, it does not convert (the guard must stand on its own).

### Label management

| Tool | What it does |
|---|---|
| `rename_label(label, new_name, include_sublabels, rules_scope, rule_copy_names)` | Preview of a rename (sub-labels too, like Gmail's UI); undo renames back. If a saved rule using the label also runs on the other account, the first answer is a question: call again with `rules_scope="both"` (the rule stays shared with the new name, and the other mailbox's label with the same name is renamed too) or `"this"` (the rule keeps the old name for the other account; a copy with the new name, `<rule> (<account>)` unless `rule_copy_names` says otherwise, runs only here). Undo reverts all of it. |
| `merge_labels(source, target, rules_scope, rule_copy_names)` | Preview of moving every message from one label to another; the source stays, empty. Same `rules_scope` question; with `"both"` the other mailbox is merged too when it has both labels. |

Both update saved rules that use the old name, and undo reverts those edits too.

### Filters (shared by search, stats, previews and rules)

`from_domain` (subdomains included), `from_addr`, `subject_contains`, `subject_any`, `subject_regex`,
`subject_preset` (`codes` | `security`), `has_label`, `not_label`, `category` (primary, social,
promotions, updates, forums), `no_user_labels`, `in_inbox`, `unread`, `in_spam`, `in_trash`, `after`,
`before`, `has_list_unsubscribe`, `bulk`, `auth_fail` (DMARC fail, or SPF fail without valid DKIM),
`gmail_query` (Gmail's own search, returns IDs only), `ids`, `any_of` (OR of nested filters),
`exclude` (nested filter to leave out). Fields are combined with AND.

## Setup

Requirements: Python 3.11+, [uv](https://docs.astral.sh/uv/), a Google Cloud project with the Gmail
API enabled and an OAuth client of type *Desktop app*.

```bash
mkdir -p ~/.config/email-mcp && cp client_secret.json ~/.config/email-mcp/google_credentials.json
uv sync
uv run safe-mail-mcp auth gmail     # opens Google's consent page; grant both permissions
uv run safe-mail-mcp sync gmail     # first full download (resumable with Ctrl+C)
uv run safe-mail-mcp status
```

Data lives in `~/.config/email-mcp` (or `$EMAIL_MCP_HOME`), with `0700`/`0600` permissions:
`google_credentials.json`, `google_token.json`, `outlook_token_cache.json`, `index.sqlite3`.

### Outlook (personal Microsoft account)

1. In [Microsoft Entra](https://entra.microsoft.com), register an app: *Personal Microsoft accounts
   only*, no redirect URI, **Allow public client flows: Yes** (sign-in uses a device code), delegated
   Microsoft Graph permissions `User.Read`, `Mail.ReadWrite`, `MailboxSettings.ReadWrite` (the last one
   for inbox rules). Its *Application (client) ID* is not a secret.
2. Sign in and sync:

```bash
export OUTLOOK_CLIENT_ID=<application client id>
uv run safe-mail-mcp auth outlook   # prints a URL and a code to enter on any device
uv run safe-mail-mcp sync outlook   # first full download, folder by folder (resumable)
```

The same server serves both accounts: tools take `account="gmail"` (default) or `"outlook"`, and
`sync-loop` keeps both fresh. Revoke access at
[account.live.com/consent/Manage](https://account.live.com/consent/Manage).

### Local use (Claude Desktop, stdio)

```json
{ "mcpServers": { "email": { "command": "uv", "args": ["--directory", "/path/to/safe-mail-mcp", "run", "safe-mail-mcp", "serve"] } } }
```

### Remote use (claude.ai, HTTPS + OAuth)

`safe-mail-mcp serve --http` runs the MCP over streamable HTTP at `/mcp`. Every request needs a JWT
from your OIDC provider; signature, issuer, audience, expiry and an allow-list of subjects are
checked. `/` and `/privacy` are public static pages for Google's OAuth consent screen. A
step-by-step guide for a Raspberry Pi with Docker, Nginx Proxy Manager and Pocket ID is in
[`deploy/pi/`](deploy/pi/) (in Spanish).

Environment: `EMAIL_MCP_PUBLIC_URL`, `OIDC_ISSUER`, `OIDC_CLIENT_ID`, `ALLOWED_SUBJECTS`,
`EMAIL_MCP_REMOTE_WRITE` (false hides `create_labels`, `apply_action`, `undo_action`), `PORT`,
`OUTLOOK_CLIENT_ID` (Outlook; nothing else changes for the remote setup).
Optional `EMAIL_MCP_GMAIL_ACCOUNT` sets which signed-in account Gmail links open (an address or an
index such as `1`); by default links use the mailbox address learnt at sync time.

### Command line

| Command | What it does |
|---|---|
| `safe-mail-mcp auth gmail` | Always opens Google's consent page and saves a new token; prints the granted permissions. |
| `safe-mail-mcp auth outlook` | Outlook sign-in with a device code: prints a URL and a code to enter on any device (works inside `docker compose exec`). Needs `OUTLOOK_CLIENT_ID`. |
| `safe-mail-mcp outlook-check` | Read-only checks of the Outlook account for the Outlook plan; prints counts, field names and formats only (no subjects, senders or folder names). |
| `safe-mail-mcp sync gmail\|outlook` | Full or incremental sync with a progress bar (Ctrl+C is safe; it resumes). |
| `safe-mail-mcp sync-loop --interval 900` | Periodic sync of every account (for the server); one failing account does not stop the others. |
| `safe-mail-mcp status` | `index_status` as JSON. |
| `safe-mail-mcp rules list\|export\|import FILE` | Saved rules (never touches a mailbox). |
| `safe-mail-mcp serve [--http]` | Run the MCP server. |

`email-mcp` is kept as an alias of `safe-mail-mcp`.

## Development

```bash
uv run pytest
```

Tests use an in-memory fake Gmail, an in-memory fake Graph mailbox (`tests/fake_graph.py`) and a
temporary data directory; they never reach Google, Microsoft or your real index.

| Module | Role |
|---|---|
| `server.py` | MCP tools, plans, apply/undo |
| `providers.py` | Provider interface and registry (`account` → provider); Gmail and Outlook providers, links, `index_status` blocks |
| `gmail.py` | Gmail API: auth, metadata fetch, sync, label and filter calls |
| `errors.py` | Errors shared by providers (`AuthRequired`, `SyncBusy`) |
| `outlook_auth.py` | Outlook sign-in: MSAL public client, device code, token cache (0600) in the data dir |
| `graph.py` | Microsoft Graph client: forced `$select` without content fields, immutable ids, throttling, `$batch` |
| `outlook_check.py` | Read-only checks behind `outlook-check` |
| `outlook.py` | Outlook sync: folder tree, per-folder delta queries, mapping to the index, removals verified with Graph |
| `headers.py` | Header signals shared by providers (List-Unsubscribe, List-Id, bulk, SPF/DKIM/DMARC) |
| `digest.py` | Digest of new mail in key labels |
| `store.py` | SQLite schema, migrations, helpers |
| `query.py` | Filters → SQL, subject presets |
| `rules.py` | Saved rules: storage, evaluation, guards, descriptions |
| `gmail_filters.py` | Rules → Gmail search / filter XML |
| `outlook_rules.py` | Rules → Outlook inbox rules (`messageRule`) |
| `sanitize.py` | Cleaning third-party text |
| `remote.py` | HTTP transport, JWT verification, public pages |
| `cli.py` | Command line |

Changes made in each working session are recorded in [`docs/`](docs/).
