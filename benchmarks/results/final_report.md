# Local Slack MCP — Comprehensive Baseline Benchmark Report

- **Timestamp (UTC)**: `2026-12-17T15:30:32.160396+00:00`
- **Python**: `3.11.16` on `Darwin 27.0.0 (arm64)`
- **Git SHA**: `e983cfc`

---

## 1. Spin-Up & Lifecycle Latency

| Stage | p50 (ms) | Mean (ms) | p95 (ms) |
|---|---:|---:|---:|
| Cold Python `import sys` | 21.392 | 21.671 | 22.792 |
| Cold `import slack_mcp.policy` | 30.775 | 31.302 | 32.662 |
| Cold `import slack_mcp.reader` | 44.479 | 44.863 | 49.977 |
| Cold `import slack_mcp.mcp_stdio` | 36.228 | 36.436 | 37.642 |
| Cold `import slack_mcp.server` | 37.438 | 37.091 | 38.873 |
| In-process `create_server()` (13 tools + rebuild) | 0.007 | 0.055 | 0.013 |
| Dev stdio: spawn -> `initialize` | 34.409 | 32.998 | 35.684 |
| Dev stdio: `list_tools()` | 0.444 | 0.55 | 0.886 |
| Dev stdio: first call (`reader_status`) | 8.551 | 8.806 | 9.642 |
| Dev stdio: **Total Time-to-First-Tool-Result** | **43.404** | **42.355** | **45.775** |
| Installed runtime (`~/.local/bin`): **Total TTFR** | **84.508** | **91.973** | **130.597** |

- **Peak Server Memory (RSS)**: `21.28 MB`
- **Installed Runtime Disk Size**: `199.7 KB` (baseline was `45,056 KB` / `44 MB`)

---

## 2. Token Usage, Schema Overhead & Message Anatomy

### 2a. Upfront MCP Context Tax (Every Agent Conversation)
- **Server `instructions`**: `239` bytes / **~54 tokens**
- **`tools/list` (13 tools)**: `5,971` bytes / **~2,320 tokens**
- **Total Upfront Context Cost**: `6,210` bytes / **~2,374 tokens**

| Tool | Params | Desc Tokens | Schema Tokens | Total Est. Tokens |
|---|---:|---:|---:|---:|
| `slack_search` | 9 | 25 | 376 | 457 |
| `slack_read` | 9 | 17 | 381 | 454 |
| `slack_thread` | 7 | 17 | 329 | 402 |
| `slack_channels` | 7 | 23 | 301 | 380 |
| `slack_people` | 6 | 15 | 252 | 323 |
| `slack_channel_info` | 2 | 19 | 117 | 194 |
| `slack_status` | 0 | 17 | 23 | 96 |

### 2b. Message Payload Anatomy (50 Messages: With vs Without Slack `blocks`)
- **Block Kit Token Multiplier**: **1.0x** (`3,972` vs `3,972` est. tokens for 50 messages)
- **Signal (`text`) Share (rich w/ blocks)**: **70.0%** vs **`blocks` share: 0.0%**
- **Signal (`text`) Share (plain w/o blocks)**: **70.0%**
- **200 KiB Wire Cap Check (100 rich msgs)**: returned `100/100` items, `wire_size=25,790` bytes (double-escape wire overhead: `+0.0%`), `complete=True`

| Tool / Call | Items | Raw Bytes | Wire Bytes | Est. Tokens | Tokens/Item |
|---|---:|---:|---:|---:|---:|
| `slack_status` | 1 | 324 | 549 | 142 | 142.0 |
| `slack_channel_info` | 1 | 231 | 440 | 83 | 83.0 |
| `slack_people('Alex', compact)` | 7 | 373 | 373 | 142 | 14.2 |
| `slack_channels(40, compact)` | 7 | 4,046 | 4,046 | 1,466 | 146.6 |
| `slack_channels(recent 20, compact)` | 7 | 1,877 | 1,877 | 870 | 87.0 |
| `slack_read(10, compact)` | 10 | 2,769 | 2,769 | 867 | 86.7 |
| `slack_read(50, compact)` | 50 | 12,986 | 12,986 | 3,972 | 79.4 |
| `slack_read(100, compact)` | 10 | 25,790 | 25,790 | 7,863 | 786.3 |
| `slack_read(50, json)` | 50 | 23,957 | 26,140 | 9,501 | 190.0 |
| `slack_thread(7 msgs, compact)` | 7 | 1,281 | 1,281 | 467 | 46.7 |
| `slack_search(25, compact)` | 25 | 7,177 | 7,177 | 2,224 | 222.4 |
| `find_conversation('Alex', 3 matches)` | 3 | 920 | 1,237 | 401 | 133.7 |
| `list_recent_conversations(20)` | 20 | 7,351 | 8,566 | 3,532 | 176.6 |

---

## 3. HTTP Requests, Budget Pressure & End-to-End Agent Workflows

### 3a. ContactScan Scaling (10-Request Budget = 9 Useful Requests / Turn)

| Scenario | DMs | MCP Turns | Total HTTP | `auth.test` % | Total Tokens | Proj. Net (200ms RTT) | Proj. E2E (+1.5s/turn) |
|---|---:|---:|---:|---:|---:|---:|---:|
| find_conversation (cold) | 10 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 10 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 10 | 1 | 10 | 0.0% | 1,497 | 2.0s | 3.5s |
| list_recent_conversations (cold, Slack provides latest) | 10 | 1 | 3 | 33.3% | 1,817 | 0.6s | 2.1s |
| find_conversation (cold) | 25 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 25 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 25 | 2 | 25 | 0.0% | 3,731 | 5.0s | 8.0s |
| list_recent_conversations (cold, Slack provides latest) | 25 | 2 | 3 | 33.3% | 4,525 | 0.6s | 3.6s |
| find_conversation (cold) | 50 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 50 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 50 | 3 | 50 | 0.0% | 7,347 | 10.0s | 14.5s |
| list_recent_conversations (cold, Slack provides latest) | 50 | 3 | 3 | 33.3% | 8,950 | 0.61s | 5.11s |
| find_conversation (cold) | 100 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 100 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 100 | 5 | 100 | 0.0% | 14,591 | 20.01s | 27.51s |
| list_recent_conversations (cold, Slack provides latest) | 100 | 5 | 3 | 33.3% | 17,795 | 0.61s | 8.11s |

### 3b. Realistic End-to-End Agent Workflows

| Workflow | Tool Calls | HTTP Reqs | `auth.test` % | Context Tokens | Proj. E2E (200ms RTT + 1.5s/turn) | Notes |
|---|---:|---:|---:|---:|---:|---|
| `WF1_dm_lookup_cold` | 1 | 6 | 16.7% | 1,204 | 2.7s | 1-shot slack_read('@Alex Chen', include_threads=True, format='compact') on cold 50-DM workspace |
| `WF1_dm_lookup_warm` | 1 | 3 | 0.0% | 1,204 | 2.1s | 1-shot warm slack_read('@Alex Chen', include_threads=True, format='compact') |
| `WF2_channel_summary_with_authors` | 1 | 9 | 11.1% | 5,388 | 3.31s | 1-shot slack_read('#engineering', limit=50, include_threads=True, format='compact') |
| `WF3_search_and_context` | 1 | 6 | 16.7% | 1,692 | 2.7s | 1-shot slack_search('deployment outage', include_threads=True, format='compact') |
| `WF4_recent_dms_realistic` | 1 | 38 | 2.6% | 2,025 | 9.11s | 1-shot slack_channels(sort='recent', limit=50, format='compact') across 50 DMs |
| `WF5_find_users_then_resolve_dm` | 1 | 3 | 33.3% | 224 | 2.1s | 1-shot slack_people('Alex', dm_only=True, format='compact') |

---

## 4. Internal CPU, Pagination, SQLite Cache & Lock Contention

### 4a. `emit_page()` Scaling ($O(N^2)$ `wire_size` Re-serialization)

| Payload Type | Req Items | Returned | `wire_size()` Calls | p50 (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `plain_messages` | 10 | 10 | 2 | 0.071 | 0.071 |
| `plain_messages` | 25 | 25 | 2 | 0.158 | 0.157 |
| `plain_messages` | 50 | 50 | 2 | 0.307 | 0.308 |
| `plain_messages` | 100 | 100 | 2 | 0.611 | 0.624 |
| `rich_messages_with_blocks` | 10 | 10 | 2 | 0.079 | 0.076 |
| `rich_messages_with_blocks` | 25 | 25 | 2 | 0.149 | 0.149 |
| `rich_messages_with_blocks` | 50 | 50 | 2 | 0.298 | 0.299 |
| `rich_messages_with_blocks` | 100 | 100 | 2 | 0.6 | 0.6 |
| `oversized_500KiB_binary_search_excerpt` | 1 | 1 | -1 | 17.055 | 16.924 |

### 4b. SQLite MetadataCache, Redaction, Policy Validation & Lock Contention
- **MetadataCache**: 100 sequential `get()` calls = **0.21 ms** (`0.002 ms/get`) vs single batched SQLite read = **0.029 ms** (**7.1x** faster).
- **`_redact()` latency**: 50 KiB = `0.082 ms`, 200 KiB = `0.399 ms`, 1 MiB = `1.715 ms`.
- **`policy.validate()`**: `1.14 µs/call` (`876,687 ops/sec`).
- **Global `_READ_LOCK` contention (4 concurrent 50ms calls)**: Ideal parallel = `50.0 ms`, Actual = **55.31 ms** (**1.11x** serialized).

---

## 5. Agent Understandability & Message Clarity Scorecard

### Overall Understandability Score: **97.6 / 100**

| Dimension | Score / 100 | Key Finding |
|---|---:|---|
| Schema & Parameter Clarity | 100.0 | `40/40` (100.0%) params have descriptions; `0` unconstrained string params |
| Message Self-Containment | 100.0 | Inline author names=True, ISO-8601=True, unresolved mentions=0, extra lookups/50 msgs=0 |
| Signal-to-Noise Efficiency | 100.0 | Redundant `blocks` consume `0.0%` of message tokens (`0` tokens in 50 msgs) |
| Completeness Transparency | 96.0 | Explicit `complete`, `truncated`, `next_cursor`, `warning`, `resolution`, `coverage`, `order` |
| Error Actionability | 92.0 | `70` enum codes; fields=['error', 'field', 'detail', 'hint', 'retry_after'] |

