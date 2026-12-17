# Local Slack MCP (v0.3.0)

A fast, zero-dependency, read-only Slack MCP using your existing macOS Slack desktop session. Originally derived from https://github.com/smartwatermelon/slack-mcp and heavily re-engineered for instant startup, < 200 KB disk footprint, minimal LLM token usage, multi-layer caching, concurrent reads, and high agent understandability.

Normal reads use persistent keep-alive HTTPS directly to `https://slack.com/api/`. They never open Slack, navigate its UI, move the mouse, use Chrome, or require Accessibility access. No registered tool can send messages, reply, react, upload, change read state, or issue arbitrary Slack requests.

## Read Tools (7 Zero-Overlap Tools)

- `slack_status`: list configured workspaces, default workspace ID, pause state, process-local identity verification, and cache stats (zero credentials accessed).
- `slack_channels`: list public/private channels, group DMs (`mpim`), or individual DMs (`im`) with inline partner names, optional `query` filter, and `sort="recent"` to rank DMs by latest message activity + unread counts.
- `slack_channel_info`: read exact metadata (topic, purpose, member count, privacy) for any channel or DM by ID (`C.../D.../G...`), `#channel-name`, or `@person`.
- `slack_people`: find or list people and their existing individual DM conversation IDs from the shared contact cache (`dm_only=true` by default; `dm_only=false` searches the full directory).
- `slack_read`: read channel or DM history by ID, `#channel-name`, or `@person`. Supports exclusive `oldest`/`latest` bounds as Slack `ts`, ISO-8601 dates (`2026-12-01`), or relative durations (`24h`, `7d`, `2w`), concurrent inline thread expansion (`include_threads=true`), and `format="compact"` (default, ~4–5× fewer tokens) or `"json"`.
- `slack_thread`: read a full thread (parent + replies) with continuation, inline author names, resolved `@mentions`, and UTC ISO-8601 timestamps.
- `slack_search`: search Slack words/phrases with `in:`, `from:`, `after:` filters, resolving `#channel` names, authors, `@mentions`, ISO timestamps, and optional inline thread expansion (`include_threads=true`).

## Key Architecture & Performance Highlights

- **Zero runtime dependencies (`< 200 KB` installed runtime, Python 3.11+)**:
  - Pure-stdlib MCP stdio JSON-RPC 2.0 server (`mcp_stdio.py`) with strict JSON Schema validation (`additionalProperties: false`), concurrent tool execution, and `notifications/cancelled` propagation.
  - Stdlib persistent keep-alive HTTPS pool (`client.py`) locked to `slack.com:443`, verified TLS, no redirects, no proxy env inheritance.
  - Native macOS `Security.framework` Keychain (`credential_store.py`) and pure-Python read-only LevelDB + macOS `CommonCrypto` cookie extraction (`desktop_session.py`).
- **Multi-layer caching (zero secrets, zero message bodies on disk)**:
  - Owner-private WAL-mode SQLite cache (`~/.config/slack-mcp/metadata.sqlite3`, mode `0600`) with L1 in-memory mirror and batched `get_many`/`put_many` for user profiles (24h TTL), channels/DMs (10m TTL), and DM activity (60s TTL).
  - Process-local L1 `auth.test` identity cache (300s TTL, invalidated immediately on config change, pause, or auth error) and short-TTL (30s) RAM-only message read cache.
- **Token-efficient, self-contained output**:
  - Redundant Slack Block Kit `blocks` JSON is stripped by default (with automatic plain-text fallback for block-only alert cards, or opt-in `include_blocks=true`).
  - Authors, `<@U...>` mentions, `#channel` names, and UTC ISO-8601 timestamps are resolved inline, eliminating follow-up lookup turns.
  - Linear $O(N)$ `emit_page()` wire-size enforcement within the 200 KiB MCP budget and actionable `ReaderError` payloads (`error`, `field`, `detail`, `hint`, `retry_after`).

## Safety Boundary

`policy.py` allows only 8 read-only Slack API methods: `auth.test`, `users.info`, `users.list`, `conversations.list`, `conversations.info`, `conversations.history`, `conversations.replies`, and `search.messages`. Everything else is rejected before HTTP dispatch. Credentials are stored exclusively in macOS Keychain (`service="local-slack-mcp"`), and any credential substrings are redacted before caching or output.

## Installation & Setup

```sh
scripts/install.sh
```

Installs the `< 200 KB` zero-dependency runtime under `~/Library/Application Support/Local Slack MCP/runtime` and launcher at `~/.local/bin/local-slack-mcp`.

One-time explicit setup / refresh:

```sh
~/.local/bin/local-slack-mcp setup --quit-slack --reopen
~/.local/bin/local-slack-mcp refresh --quit-slack --reopen
```

Register with an MCP host:

```sh
~/.local/bin/local-slack-mcp register --config /absolute/path/to/host-settings.json --format json
~/.local/bin/local-slack-mcp register --config /absolute/path/to/host-settings.toml --format toml
```

Local controls:

```sh
~/.local/bin/local-slack-mcp status
~/.local/bin/local-slack-mcp pause
~/.local/bin/local-slack-mcp resume
~/.local/bin/local-slack-mcp clear-cache
~/.local/bin/local-slack-mcp uninstall
```

## Offline Verification & Benchmarks

```sh
uv sync --extra dev
.venv/bin/pytest -q
.venv/bin/python -m black --check src tests benchmarks
.venv/bin/python -m benchmarks.run_all --name final --compare benchmarks/results/baseline.json
```

See [benchmarks/results/final_report.md](benchmarks/results/final_report.md) and [benchmarks/results/baseline_report.md](benchmarks/results/baseline_report.md) for full telemetry.

The project retains the MIT license in [LICENSE.md](LICENSE.md).
