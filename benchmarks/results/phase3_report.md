# Local Slack MCP — Comprehensive Baseline Benchmark Report

- **Timestamp (UTC)**: `2026-12-17T14:45:24.584351+00:00`
- **Python**: `3.11.16` on `Darwin 27.0.0 (arm64)`
- **Git SHA**: `bc08f5d`

---

## 1. Spin-Up & Lifecycle Latency

| Stage | p50 (ms) | Mean (ms) | p95 (ms) |
|---|---:|---:|---:|
| Cold Python `import sys` | 22.459 | 22.108 | 24.678 |
| Cold `import slack_mcp.policy` | 31.595 | 31.042 | 32.133 |
| Cold `import slack_mcp.reader` | 48.726 | 49.522 | 52.926 |
| Cold `import slack_mcp.mcp_stdio` | 37.039 | 36.694 | 40.102 |
| Cold `import slack_mcp.server` | 49.902 | 50.136 | 52.294 |
| In-process `create_server()` (13 tools + rebuild) | 0.012 | 0.013 | 0.021 |
| Dev stdio: spawn -> `initialize` | 48.608 | 47.576 | 50.397 |
| Dev stdio: `list_tools()` | 0.592 | 0.571 | 0.634 |
| Dev stdio: first call (`reader_status`) | 0.637 | 0.636 | 0.695 |
| Dev stdio: **Total Time-to-First-Tool-Result** | **49.808** | **48.783** | **51.577** |
| Installed runtime (`~/.local/bin`): **Total TTFR** | **206.806** | **217.482** | **256.384** |

- **Peak Server Memory (RSS)**: `26.09 MB`
- **Installed Runtime Disk Size**: `198.1 KB` (baseline was `45,056 KB` / `44 MB`)

---

## 2. Token Usage, Schema Overhead & Message Anatomy

### 2a. Upfront MCP Context Tax (Every Agent Conversation)
- **Server `instructions`**: `826` bytes / **~150 tokens**
- **`tools/list` (13 tools)**: `7,956` bytes / **~2,886 tokens**
- **Total Upfront Context Cost**: `8,782` bytes / **~3,036 tokens**

| Tool | Params | Desc Tokens | Schema Tokens | Total Est. Tokens |
|---|---:|---:|---:|---:|
| `search_messages` | 6 | 41 | 219 | 316 |
| `get_thread` | 5 | 26 | 220 | 302 |
| `get_channel_history` | 6 | 26 | 215 | 299 |
| `find_conversation` | 4 | 55 | 149 | 260 |
| `resolve_existing_conversations` | 4 | 30 | 161 | 250 |
| `list_recent_conversations` | 3 | 78 | 108 | 245 |
| `find_users` | 4 | 29 | 145 | 230 |
| `list_channels` | 4 | 28 | 142 | 226 |
| `list_users` | 3 | 20 | 108 | 184 |
| `get_user_info` | 2 | 16 | 102 | 176 |
| `get_channel_info` | 2 | 13 | 102 | 173 |
| `list_workspaces` | 0 | 24 | 23 | 103 |
| `reader_status` | 0 | 23 | 23 | 102 |

### 2b. Message Payload Anatomy (50 Messages: With vs Without Slack `blocks`)
- **Block Kit Token Multiplier**: **1.0x** (`9,501` vs `9,501` est. tokens for 50 messages)
- **Signal (`text`) Share (rich w/ blocks)**: **20.28%** vs **`blocks` share: 0.02%**
- **Signal (`text`) Share (plain w/o blocks)**: **20.28%**
- **200 KiB Wire Cap Check (100 rich msgs)**: returned `100/100` items, `wire_size=51,605` bytes (double-escape wire overhead: `+8.7%`), `complete=True`

| Tool / Call | Items | Raw Bytes | Wire Bytes | Est. Tokens | Tokens/Item |
|---|---:|---:|---:|---:|---:|
| `list_workspaces` | 1 | 150 | 351 | 65 | 65.0 |
| `reader_status` | 1 | 324 | 549 | 142 | 142.0 |
| `get_user_info` | 1 | 207 | 424 | 97 | 97.0 |
| `list_users(50)` | 50 | 9,355 | 10,972 | 4,231 | 84.6 |
| `find_users('Alex')` | 7 | 1,461 | 1,870 | 658 | 94.0 |
| `list_channels(40)` | 40 | 7,463 | 8,416 | 2,814 | 70.3 |
| `get_channel_info` | 1 | 231 | 440 | 83 | 83.0 |
| `resolve_existing_conversations` | 1 | 332 | 567 | 156 | 156.0 |
| `get_channel_history(10, rich)` | 10 | 5,126 | 5,751 | 2,054 | 205.4 |
| `get_channel_history(50, rich)` | 50 | 23,957 | 26,140 | 9,501 | 190.0 |
| `get_channel_history(100, rich)` | 100 | 47,474 | 51,605 | 18,802 | 188.0 |
| `get_thread(7 msgs, rich)` | 7 | 3,044 | 3,539 | 1,350 | 192.9 |
| `search_messages(25, rich)` | 25 | 12,913 | 14,230 | 5,100 | 204.0 |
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
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 25 | 2 | 25 | 0.0% | 3,723 | 5.0s | 8.0s |
| list_recent_conversations (cold, Slack provides latest) | 25 | 2 | 3 | 33.3% | 4,523 | 0.6s | 3.6s |
| find_conversation (cold) | 50 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 50 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 50 | 3 | 50 | 0.0% | 7,351 | 10.0s | 14.5s |
| list_recent_conversations (cold, Slack provides latest) | 50 | 3 | 3 | 33.3% | 8,949 | 0.61s | 5.11s |
| find_conversation (cold) | 100 | 1 | 3 | 33.3% | 205 | 0.6s | 2.1s |
| find_conversation (warm) | 100 | 1 | 0 | 0.0% | 205 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 100 | 6 | 100 | 0.0% | 14,731 | 20.01s | 29.01s |
| list_recent_conversations (cold, Slack provides latest) | 100 | 5 | 3 | 33.3% | 17,795 | 0.61s | 8.11s |

### 3b. Realistic End-to-End Agent Workflows

| Workflow | Tool Calls | HTTP Reqs | `auth.test` % | Context Tokens | Proj. E2E (200ms RTT + 1.5s/turn) | Notes |
|---|---:|---:|---:|---:|---:|---|
| `WF1_dm_lookup_cold` | 3 | 5 | 20.0% | 3,291 | 5.5s | 50 DMs cold cache -> find_conversation + history + 1 thread |
| `WF1_dm_lookup_warm` | 3 | 2 | 0.0% | 3,291 | 4.9s | Warm SQLite contact cache -> find_conversation + history + 1 thread |
| `WF2_channel_summary_with_authors` | 7 | 9 | 11.1% | 18,525 | 12.31s | 1 list_channels + 1 history(50) + 5 threads + 0 get_user_info lookups |
| `WF3_search_and_context` | 3 | 6 | 16.7% | 5,120 | 5.7s | search(12) + 2 threads + 0 channel_info + 0 user_info |
| `WF4_recent_dms_realistic` | 3 | 38 | 2.6% | 7,828 | 12.11s | 50 DMs, cold cache, 30% latest metadata present / 70% fallback |
| `WF5_find_users_then_resolve_dm` | 12 | 13 | 7.7% | 2,460 | 20.6s | find_users('Alex') over 200 users -> 11 resolve_existing_conversations |

---

## 4. Internal CPU, Pagination, SQLite Cache & Lock Contention

### 4a. `emit_page()` Scaling ($O(N^2)$ `wire_size` Re-serialization)

| Payload Type | Req Items | Returned | `wire_size()` Calls | p50 (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `plain_messages` | 10 | 10 | 2 | 0.067 | 0.069 |
| `plain_messages` | 25 | 25 | 2 | 0.162 | 0.162 |
| `plain_messages` | 50 | 50 | 2 | 0.314 | 0.314 |
| `plain_messages` | 100 | 100 | 2 | 0.609 | 0.61 |
| `rich_messages_with_blocks` | 10 | 10 | 2 | 0.071 | 0.071 |
| `rich_messages_with_blocks` | 25 | 25 | 2 | 0.161 | 0.163 |
| `rich_messages_with_blocks` | 50 | 50 | 2 | 0.31 | 0.31 |
| `rich_messages_with_blocks` | 100 | 100 | 2 | 0.996 | 0.953 |
| `oversized_500KiB_binary_search_excerpt` | 1 | 1 | -1 | 23.323 | 21.804 |

### 4b. SQLite MetadataCache, Redaction, Policy Validation & Lock Contention
- **MetadataCache**: 100 sequential `get()` calls = **0.22 ms** (`0.002 ms/get`) vs single batched SQLite read = **0.03 ms** (**7.2x** faster).
- **`_redact()` latency**: 50 KiB = `0.083 ms`, 200 KiB = `0.461 ms`, 1 MiB = `1.742 ms`.
- **`policy.validate()`**: `1.12 µs/call` (`894,341 ops/sec`).
- **Global `_READ_LOCK` contention (4 concurrent 50ms calls)**: Ideal parallel = `50.0 ms`, Actual = **55.5 ms** (**1.11x** serialized).

---

## 5. Agent Understandability & Message Clarity Scorecard

### Overall Understandability Score: **61.8 / 100**

| Dimension | Score / 100 | Key Finding |
|---|---:|---|
| Schema & Parameter Clarity | 36.9 | `0/43` (0.0%) params have descriptions; `26` unconstrained string params |
| Message Self-Containment | 30.0 | Raw `U...` author IDs & `<@U...>` mentions (`16` extra lookups per 50 msgs); raw epoch `ts` (`1765900000.000000`) with no ISO-8601 |
| Signal-to-Noise Efficiency | 100.0 | Redundant `blocks` consume `0.0%` of message tokens (`0` tokens in 50 msgs) |
| Completeness Transparency | 92.0 | Explicit `complete`, `truncated`, `next_cursor`, `warning`, `resolution`, `coverage`, `order` |
| Error Actionability | 50.0 | `70` enum codes; returns only `error` (+ `retry_after`) with zero field name or remediation hint |

