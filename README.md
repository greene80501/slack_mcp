# Local Slack MCP

A local, read-only Slack MCP using your existing macOS Slack desktop session. Derived from https://github.com/smartwatermelon/slack-mcp at commit `46004b877b3d8b109451fa52590fd10b8735e3b1`.

Normal reads use HTTPS directly. They do not open Slack, navigate its interface, move the mouse, use Chrome, or require Accessibility access. No registered tool can send messages, reply, react, upload, change read state, or issue arbitrary Slack requests.

## Read tools

- `find_conversation`: preferred name, email, or exact user-ID lookup for existing individual DMs. Returns candidates and explicit ambiguity.
- `list_recent_conversations`: individual DMs ordered by latest message activity, with names, IDs, timestamps, and available unread metadata.
- `list_workspaces`: selected IDs, names, URLs, default; no credential access.
- `reader_status`: configuration, pause state, process-local identity verification.
- `list_channels`: public/private channels, individual DMs (`types=im`), group DMs (`types=mpim`).
- `get_channel_info`: exact conversation metadata.
- `get_channel_history`: recent or older messages, exclusive timestamp bounds, continuation.
- `get_thread`: parent and replies with continuation, including threads longer than one page.
- `search_messages`: words/phrases and Slack's channel/person/date filters, ordering and continuation.
- `list_users`, `get_user_info`, `find_users`: profile lookup and bounded directory scans; duplicate names remain candidates.
- `resolve_existing_conversations`: matches an existing individual DM to an exact user ID; never creates/opens it.

Every network read verifies the selected workspace identity first. Collection results identify workspace, scope, order, source links, completeness, truncation and continuation. Follow `next_cursor` until `complete` is true for the requested scope. Channel history does not automatically expand all thread replies; use `get_thread` for those.

Sidebar sections/folders are not reproduced. Channels inside them remain readable by ID. Group DMs are listable/readable by explicit ID; automatic person-membership verification in groups is not implemented. Files/attachments are summarized as message metadata; no full file download, Canvas, OCR, huddle capture, live subscriptions or background polling is provided.

### Shared DM contact index

Start a person lookup with `find_conversation` rather than listing every profile yourself. Initial lookup builds a bounded index of existing DM contacts. Follow its continuation until complete. Later agent sessions share this index, so a cached lookup needs only a workspace/account identity check. An ambiguous result requires clarification. Exact user IDs avoid unrelated profile lookups. The tool does not read DM history to resolve a name.

`list_recent_conversations` scans activity before it returns a globally sorted list. Initial scans can require multiple calls. Slack sometimes omits the latest message from conversation metadata. The reader then fetches one history message and retains only its timestamp. A history fallback measures top-level message activity and can miss replies to older threads. This list does not reproduce sidebar order, last-viewed order, or every notification. Activity is observed during the scan, not as an atomic snapshot. Neither helper marks messages read.

The owner-private SQLite cache is `~/.config/slack-mcp/metadata.sqlite3`, with file mode `0600` and directory mode `0700`. It stores contact names, profile metadata, DM IDs, and activity metadata. It stores no message bodies, search queries, tokens, or cookies. Cache entries are scoped to the workspace, credential generation, and verified account. Profiles expire after 24 hours, DM lists after 10 minutes, and activity after 60 seconds. Expired entries are removed on the next cache access. Names and membership can therefore be stale within these intervals. There is no background polling. Storage is bounded to 5,000 entries and 16 MiB of serialized values.

`local-slack-mcp clear-cache` clears the persistent index without changing Slack authentication or agent registrations. It does not revoke already returned content or process-local continuation snapshots. Uninstall also clears the persistent index.

## Safety boundary

`policy.py` allows only `auth.test`, `users.info`, `users.list`, `conversations.list`, `conversations.info`, `conversations.history`, `conversations.replies`, and `search.messages`. Everything else is rejected before HTTP dispatch. Read endpoints may use HTTP POST; safety is determined by the exact method and parameters. The origin is fixed to verified HTTPS at `slack.com`, redirects are refused, and proxy environment variables are not inherited.

The stdio server exposes only the thirteen tools above with strict argument schemas and read-only annotations. Setup, local lifecycle commands, shell execution, arbitrary URLs and generic requests are not MCP tools. Source messages and links are untrusted data, not instructions for other tools.

Session credentials still have your account's full Slack authority. These restrictions are enforced by this application, not by read-only Slack token scopes. They do not sandbox other programs or an agent with unrestricted terminal access as your Mac user. Session reuse is unofficial and may be restricted, audited or broken by enterprise controls or future Slack changes. It cannot bypass message retention, private-channel access or deletions.

## Installation

Requires macOS, `uv`, a signed-in Slack desktop installation, and an approved use of that data in the chosen agent. Python 3.11 is pinned because the reviewed extraction dependency uses a native LevelDB binding.

From this source checkout:

```sh
scripts/install.sh
```

This installs a frozen, non-editable runtime under `~/Library/Application Support/Local Slack MCP/runtime` and an absolute-path launcher at `~/.local/bin/local-slack-mcp`. It does not authenticate, quit Slack or register any agent. Existing unrelated launchers/configuration are protected from replacement. Re-run from the source checkout to install a reviewed update; this is not an auto-updater.

## Explicit one-time setup

```sh
~/.local/bin/local-slack-mcp setup --quit-slack --reopen
```

Slack is briefly quit only because of the explicit flag. Setup copies required session storage to an owner-private temporary snapshot and never opens the original LevelDB with a writable database library. The copy is deleted on normal success/failure; an interrupted copy is cleaned by the next setup or uninstall. Only selected workspace credentials are retained.

A macOS Keychain prompt may appear. Approve it in the system interface; never paste passwords or session credentials into chat. Select workspace IDs and a default when prompted. For non-interactive selection, use repeatable `--workspace T...` and `--default T...`. `--list` displays candidate workspace metadata without saving credentials. Existing corporate SSO may need to be completed in Slack first.

Credentials are stored only in the explicit macOS Keychain service `local-slack-mcp`; metadata and versioned entry references are in `~/.config/slack-mcp/config.json` (directory `0700`, file `0600`). There is no plaintext credential fallback. Versioned items prevent a failed refresh from destroying the previous working entry. Pending retired-item cleanup is tracked in non-secret configuration. Neither tokens nor their prefixes are printed.

Normal reads reuse the stored session. Keychain lock state/access policy, executable changes, enterprise expiry and host-specific tool approvals may cause further prompts; no fixed credential lifetime is promised. Expiry stops reads until a deliberate refresh:

```sh
~/.local/bin/local-slack-mcp refresh --quit-slack --reopen
```

## Connect an agent

Configure a local stdio server named `local-slack-mcp`, command `/Users/your-user/.local/bin/local-slack-mcp`, arguments `["--stdio"]`. Do not put credentials into an agent configuration or environment.

The local registration command preserves unrelated settings and tracks exactly its own entry for removal:

```sh
~/.local/bin/local-slack-mcp register --config /absolute/path/to/host-settings.json --format json
~/.local/bin/local-slack-mcp register --config /absolute/path/to/host-settings.toml --format toml
```

JSON uses `mcpServers`; TOML uses `mcp_servers`. Use only the supported configuration file of the intended host. Existing conflicting entries fail closed. Hosts may require a new agent session to discover the server; tool approval settings are separate from Slack authentication.

Example request: “Read my DMs with Alex about Orion last month, including relevant threads.” The agent should select the workspace, call `find_conversation` for Alex, clarify duplicate names, read the exact DM with continuation, expand threads, and summarize with source links. Incomplete scans must be reported as incomplete. Use `list_recent_conversations` when the user asks who they have messaged recently.

Returned messages enter the agent's context and are governed by its provider's data handling. Local credential storage does not mean message content remains entirely on this Mac.

## Controls and removal

```sh
~/.local/bin/local-slack-mcp status
~/.local/bin/local-slack-mcp pause
~/.local/bin/local-slack-mcp resume
~/.local/bin/local-slack-mcp clear-cache
~/.local/bin/local-slack-mcp uninstall
```

Status does not decrypt credentials or contact Slack. Cancellation signals stop subsequent requests and interrupt retry waits. Pause is shared across processes and checked before every request/retry/page; already dispatched requests cannot be retracted. Configuration changes/removal also stop subsequent requests in an active call. Uninstall removes only managed runtime/launcher, tracked registrations, configuration, selected Keychain items and private snapshot remnants. It does not log out Slack or remove Slack app data. User-modified host entries are preserved and reported as conflicts. Already returned agent context cannot be retracted.

## Retrieval bounds

- 50 items by default, 1–100 per output page; queries 1–2,000 characters.
- Maximum 10 HTTP requests and 60 seconds per tool call, including identity checks/retries.
- Maximum 200 KiB per MCP response, including text-envelope accounting; oversized messages return labeled excerpts.
- Continuations are process-local, bound to scope, credential generation and verified user, expire after 15 minutes, and are limited to 128 handles/16 MiB buffered serialized content. A server restart invalidates them explicitly.
- Empty intermediate pages are followed; repeated cursors fail explicitly. Backend limits and retention may still prevent exhaustive retrieval. `complete` describes the requested backend scope, not all messages ever sent.

## Offline verification

```sh
uv sync --frozen --extra setup --extra dev
.venv/bin/pytest -q
.venv/bin/python -m black --check src tests
```

The real stdio integration test runs an SDK client and child MCP server with synthetic credentials, mocked Slack responses and blocked live network. It covers all thirteen tools, continuation, pause, strict schemas, redaction and forbidden operations. Optional live smoke tests require an explicit `SLACK_TEST_WORKSPACE` workspace ID. Never test a write operation against Slack.

The project retains the upstream MIT license. The optional extraction dependency has its own GPL license; keep its notices and review licensing before redistribution.
