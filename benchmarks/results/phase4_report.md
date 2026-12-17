# Local Slack MCP — Comprehensive Baseline Benchmark Report

- **Timestamp (UTC)**: `2026-12-17T14:48:24.316334+00:00`
- **Python**: `3.11.16` on `Darwin 27.0.0 (arm64)`
- **Git SHA**: `0e004f2`

---

## 1. Spin-Up & Lifecycle Latency

| Stage | p50 (ms) | Mean (ms) | p95 (ms) |
|---|---:|---:|---:|
| Cold Python `import sys` | 29.628 | 30.68 | 36.739 |
| Cold `import slack_mcp.policy` | 66.788 | 68.079 | 84.124 |
| Cold `import slack_mcp.reader` | 106.327 | 99.708 | 113.59 |
| Cold `import slack_mcp.mcp_stdio` | 63.024 | 64.905 | 74.723 |
| Cold `import slack_mcp.server` | 92.754 | 96.731 | 114.248 |
| In-process `create_server()` (13 tools + rebuild) | 0.029 | 0.033 | 0.062 |
| Dev stdio: spawn -> `initialize` | 106.94 | 93.78 | 113.233 |
| Dev stdio: `list_tools()` | 1.296 | 1.376 | 1.882 |
| Dev stdio: first call (`reader_status`) | 1.882 | 1.981 | 2.586 |
| Dev stdio: **Total Time-to-First-Tool-Result** | **110.164** | **97.137** | **116.403** |
| Installed runtime (`~/.local/bin`): **Total TTFR** | **470.405** | **486.28** | **656.1** |

- **Peak Server Memory (RSS)**: `26.23 MB`
- **Installed Runtime Disk Size**: `201.3 KB` (baseline was `45,056 KB` / `44 MB`)

---

## 2. Token Usage, Schema Overhead & Message Anatomy

### 2a. Upfront MCP Context Tax (Every Agent Conversation)
- **Server `instructions`**: `346` bytes / **~72 tokens**
- **`tools/list` (13 tools)**: `8,321` bytes / **~3,359 tokens**
- **Total Upfront Context Cost**: `8,667` bytes / **~3,431 tokens**

| Tool | Params | Desc Tokens | Schema Tokens | Total Est. Tokens |
|---|---:|---:|---:|---:|
| `slack_read` | 9 | 33 | 705 | 794 |
| `slack_search` | 9 | 36 | 528 | 620 |
| `slack_channels` | 7 | 34 | 466 | 556 |
| `slack_thread` | 7 | 24 | 470 | 550 |
| `slack_people` | 6 | 22 | 374 | 452 |
| `slack_channel_info` | 2 | 33 | 176 | 267 |
| `slack_status` | 0 | 27 | 23 | 106 |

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
| `slack_search(25, compact)` | 25 | 6,927 | 6,927 | 2,099 | 209.9 |
| `find_conversation('Alex', 3 matches)` | 3 | 920 | 1,237 | 401 | 133.7 |
| `list_recent_conversations(20)` | 20 | 7,351 | 8,566 | 3,532 | 176.6 |

---

## 3. HTTP Requests, Budget Pressure & End-to-End Agent Workflows

### 3a. ContactScan Scaling (10-Request Budget = 9 Useful Requests / Turn)

| Scenario | DMs | MCP Turns | Total HTTP | `auth.test` % | Total Tokens | Proj. Net (200ms RTT) | Proj. E2E (+1.5s/turn) |
|---|---:|---:|---:|---:|---:|---:|---:|
| find_conversation (cold) | 10 | 1 | 3 | 33.3% | 205 | 0.61s | 2.11s |
| find_conversation (warm) | 10 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 10 | 1 | 10 | 0.0% | 1,497 | 2.0s | 3.5s |
| list_recent_conversations (cold, Slack provides latest) | 10 | 1 | 3 | 33.3% | 1,817 | 0.61s | 2.11s |
| find_conversation (cold) | 25 | 1 | 3 | 33.3% | 205 | 0.61s | 2.11s |
| find_conversation (warm) | 25 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 25 | 2 | 25 | 0.0% | 3,726 | 5.01s | 8.01s |
| list_recent_conversations (cold, Slack provides latest) | 25 | 2 | 3 | 33.3% | 4,519 | 0.61s | 3.61s |
| find_conversation (cold) | 50 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 50 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 50 | 3 | 50 | 0.0% | 7,345 | 10.01s | 14.51s |
| list_recent_conversations (cold, Slack provides latest) | 50 | 3 | 3 | 33.3% | 8,953 | 0.61s | 5.11s |
| find_conversation (cold) | 100 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 100 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 100 | 6 | 100 | 0.0% | 14,742 | 20.02s | 29.02s |
| list_recent_conversations (cold, Slack provides latest) | 100 | 5 | 3 | 33.3% | 17,797 | 0.63s | 8.13s |

### 3b. Realistic End-to-End Agent Workflows

| Workflow | Tool Calls | HTTP Reqs | `auth.test` % | Context Tokens | Proj. E2E (200ms RTT + 1.5s/turn) | Notes |
|---|---:|---:|---:|---:|---:|---|
| `WF1_dm_lookup_cold` | 1 | 5 | 20.0% | 1,248 | 2.51s | 1-shot slack_read('@Alex Chen', include_threads=True, format='compact') on cold 50-DM workspace |
| `WF1_dm_lookup_warm` | 1 | 2 | 0.0% | 1,248 | 1.9s | 1-shot warm slack_read('@Alex Chen', include_threads=True, format='compact') |
| `WF2_channel_summary_with_authors` | 1 | 9 | 11.1% | 5,388 | 3.31s | 1-shot slack_read('#engineering', limit=50, include_threads=True, format='compact') |
| `WF3_search_and_context` | 1 | 6 | 16.7% | 1,632 | 2.71s | 1-shot slack_search('deployment outage', include_threads=True, format='compact') |
| `WF4_recent_dms_realistic` | 1 | 38 | 2.6% | 2,025 | 9.11s | 1-shot slack_channels(sort='recent', limit=50, format='compact') across 50 DMs |
| `WF5_find_users_then_resolve_dm` | 1 | 3 | 33.3% | 224 | 2.1s | 1-shot slack_people('Alex', dm_only=True, format='compact') |

---

## 4. Internal CPU, Pagination, SQLite Cache & Lock Contention

### 4a. `emit_page()` Scaling ($O(N^2)$ `wire_size` Re-serialization)

| Payload Type | Req Items | Returned | `wire_size()` Calls | p50 (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `plain_messages` | 10 | 10 | 2 | 0.11 | 0.164 |
| `plain_messages` | 25 | 25 | 2 | 0.181 | 0.191 |
| `plain_messages` | 50 | 50 | 2 | 0.412 | 0.433 |
| `plain_messages` | 100 | 100 | 2 | 0.722 | 0.743 |
| `rich_messages_with_blocks` | 10 | 10 | 2 | 0.079 | 0.092 |
| `rich_messages_with_blocks` | 25 | 25 | 2 | 0.273 | 0.28 |
| `rich_messages_with_blocks` | 50 | 50 | 2 | 0.382 | 0.492 |
| `rich_messages_with_blocks` | 100 | 100 | 2 | 0.774 | 0.911 |
| `oversized_500KiB_binary_search_excerpt` | 1 | 1 | -1 | 29.183 | 26.849 |

### 4b. SQLite MetadataCache, Redaction, Policy Validation & Lock Contention
- **MetadataCache**: 100 sequential `get()` calls = **0.26 ms** (`0.002 ms/get`) vs single batched SQLite read = **0.041 ms** (**6.2x** faster).
- **`_redact()` latency**: 50 KiB = `0.113 ms`, 200 KiB = `0.509 ms`, 1 MiB = `2.224 ms`.
- **`policy.validate()`**: `1.44 µs/call` (`695,923 ops/sec`).
- **Global `_READ_LOCK` contention (4 concurrent 50ms calls)**: Ideal parallel = `50.0 ms`, Actual = **55.45 ms** (**1.11x** serialized).

---

## 5. Agent Understandability & Message Clarity Scorecard

### Overall Understandability Score: **97.6 / 100**

| Dimension | Score / 100 | Key Finding |
|---|---:|---|
| Schema & Parameter Clarity | 100.0 | `40/40` (100.0%) params have descriptions; `0` unconstrained string params |
| Message Self-Containment | 100.0 | Raw `U...` author IDs & `<@U...>` mentions (`0` extra lookups per 50 msgs); raw epoch `ts` (`1765900000.000000`) with no ISO-8601 |
| Signal-to-Noise Efficiency | 100.0 | Redundant `blocks` consume `0.0%` of message tokens (`0` tokens in 50 msgs) |
| Completeness Transparency | 96.0 | Explicit `complete`, `truncated`, `next_cursor`, `warning`, `resolution`, `coverage`, `order` |
| Error Actionability | 92.0 | `70` enum codes; returns only `error` (+ `retry_after`) with zero field name or remediation hint |

