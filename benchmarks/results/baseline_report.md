# Local Slack MCP — Comprehensive Baseline Benchmark Report

- **Timestamp (UTC)**: `2026-12-17T14:26:33.803362+00:00`
- **Python**: `3.11.16` on `Darwin 27.0.0 (arm64)`
- **Git SHA**: `748b384`

---

## 1. Spin-Up & Lifecycle Latency

| Stage | p50 (ms) | Mean (ms) | p95 (ms) |
|---|---:|---:|---:|
| Cold Python `import sys` | 20.351 | 21.249 | 24.867 |
| Cold `import slack_mcp.policy` | 33.559 | 32.415 | 34.63 |
| Cold `import slack_mcp.reader` | 60.639 | 60.274 | 63.946 |
| Cold `import mcp.server.fastmcp` | 197.197 | 196.348 | 205.456 |
| Cold `import slack_mcp.server` | 217.282 | 219.158 | 234.113 |
| In-process `create_server()` (13 tools + rebuild) | 7.446 | 7.98 | 9.4 |
| Dev stdio: spawn -> `initialize` | 192.184 | 192.895 | 201.191 |
| Dev stdio: `list_tools()` | 1.192 | 1.234 | 1.604 |
| Dev stdio: first call (`reader_status`) | 1.061 | 1.157 | 1.506 |
| Dev stdio: **Total Time-to-First-Tool-Result** | **195.207** | **195.286** | **203.229** |
| Installed runtime (`~/.local/bin`): **Total TTFR** | **200.959** | **207.58** | **236.455** |

- **Peak Server Memory (RSS)**: `55.42 MB`

---

## 2. Token Usage, Schema Overhead & Message Anatomy

### 2a. Upfront MCP Context Tax (Every Agent Conversation)
- **Server `instructions`**: `826` bytes / **~150 tokens**
- **`tools/list` (13 tools)**: `9,203` bytes / **~3,391 tokens**
- **Total Upfront Context Cost**: `10,029` bytes / **~3,541 tokens**

| Tool | Params | Desc Tokens | Schema Tokens | Total Est. Tokens |
|---|---:|---:|---:|---:|
| `search_messages` | 6 | 41 | 279 | 376 |
| `get_channel_history` | 6 | 26 | 277 | 361 |
| `get_thread` | 5 | 26 | 273 | 355 |
| `find_conversation` | 4 | 55 | 193 | 304 |
| `resolve_existing_conversations` | 4 | 30 | 207 | 296 |
| `list_recent_conversations` | 3 | 78 | 145 | 282 |
| `find_users` | 4 | 29 | 188 | 273 |
| `list_channels` | 4 | 28 | 185 | 269 |
| `list_users` | 3 | 20 | 143 | 219 |
| `get_user_info` | 2 | 16 | 132 | 206 |
| `get_channel_info` | 2 | 13 | 132 | 203 |
| `list_workspaces` | 0 | 24 | 34 | 114 |
| `reader_status` | 0 | 23 | 34 | 113 |

### 2b. Message Payload Anatomy (50 Messages: With vs Without Slack `blocks`)
- **Block Kit Token Multiplier**: **1.96x** (`15,977` vs `8,151` est. tokens for 50 messages)
- **Signal (`text`) Share (rich w/ blocks)**: **12.69%** vs **`blocks` share: 47.74%**
- **Signal (`text`) Share (plain w/o blocks)**: **24.87%**
- **200 KiB Wire Cap Check (100 rich msgs)**: returned `100/100` items, `wire_size=88,716` bytes (double-escape wire overhead: `+9.28%`), `complete=True`

| Tool / Call | Items | Raw Bytes | Wire Bytes | Est. Tokens | Tokens/Item |
|---|---:|---:|---:|---:|---:|
| `list_workspaces` | 1 | 150 | 351 | 65 | 65.0 |
| `reader_status` | 1 | 279 | 496 | 115 | 115.0 |
| `get_user_info` | 1 | 238 | 459 | 111 | 111.0 |
| `list_users(50)` | 50 | 10,859 | 12,670 | 4,908 | 98.2 |
| `find_users('Alex')` | 7 | 1,678 | 2,115 | 756 | 108.0 |
| `list_channels(40)` | 40 | 11,353 | 12,766 | 4,614 | 115.3 |
| `get_channel_info` | 1 | 314 | 533 | 122 | 122.0 |
| `resolve_existing_conversations` | 1 | 426 | 679 | 204 | 204.0 |
| `get_channel_history(10, rich)` | 10 | 8,523 | 9,488 | 3,365 | 336.5 |
| `get_channel_history(50, rich)` | 50 | 40,825 | 44,708 | 15,977 | 319.5 |
| `get_channel_history(100, rich)` | 100 | 81,185 | 88,716 | 31,731 | 317.3 |
| `get_thread(7 msgs, rich)` | 7 | 4,847 | 5,580 | 2,180 | 311.4 |
| `search_messages(25, rich)` | 25 | 20,629 | 22,696 | 8,089 | 323.6 |
| `find_conversation('Alex', 3 matches)` | 3 | 1,196 | 1,541 | 512 | 170.7 |
| `list_recent_conversations(20)` | 20 | 7,433 | 8,664 | 3,441 | 172.1 |

---

## 3. HTTP Requests, Budget Pressure & End-to-End Agent Workflows

### 3a. ContactScan Scaling (10-Request Budget = 9 Useful Requests / Turn)

| Scenario | DMs | MCP Turns | Total HTTP | `auth.test` % | Total Tokens | Proj. Net (200ms RTT) | Proj. E2E (+1.5s/turn) |
|---|---:|---:|---:|---:|---:|---:|---:|
| find_conversation (cold) | 10 | 2 | 13 | 15.4% | 487 | 2.62s | 5.62s |
| find_conversation (warm) | 10 | 1 | 1 | 100.0% | 288 | 0.21s | 1.71s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 10 | 3 | 23 | 13.0% | 1,977 | 4.63s | 9.13s |
| list_recent_conversations (cold, Slack provides latest) | 10 | 2 | 13 | 15.4% | 2,013 | 2.63s | 5.63s |
| find_conversation (cold) | 25 | 3 | 29 | 10.3% | 685 | 5.85s | 10.35s |
| find_conversation (warm) | 25 | 1 | 1 | 100.0% | 288 | 0.22s | 1.72s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 25 | 7 | 57 | 12.3% | 4,883 | 11.47s | 21.97s |
| list_recent_conversations (cold, Slack provides latest) | 25 | 4 | 30 | 13.3% | 4,869 | 6.08s | 12.08s |
| find_conversation (cold) | 50 | 6 | 57 | 10.5% | 1,298 | 11.49s | 20.49s |
| find_conversation (warm) | 50 | 1 | 1 | 100.0% | 288 | 0.23s | 1.73s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 50 | 14 | 114 | 12.3% | 9,780 | 22.95s | 43.95s |
| list_recent_conversations (cold, Slack provides latest) | 50 | 8 | 59 | 13.6% | 9,753 | 11.96s | 23.96s |
| find_conversation (cold) | 100 | 12 | 113 | 10.6% | 2,488 | 22.79s | 40.79s |
| find_conversation (warm) | 100 | 1 | 1 | 100.0% | 288 | 0.25s | 1.75s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 100 | 27 | 227 | 11.9% | 19,431 | 45.75s | 86.25s |
| list_recent_conversations (cold, Slack provides latest) | 100 | 16 | 117 | 13.7% | 19,550 | 23.75s | 47.75s |

### 3b. Realistic End-to-End Agent Workflows

| Workflow | Tool Calls | HTTP Reqs | `auth.test` % | Context Tokens | Proj. E2E (200ms RTT + 1.5s/turn) | Notes |
|---|---:|---:|---:|---:|---:|---|
| `WF1_dm_lookup_cold` | 8 | 61 | 13.1% | 6,953 | 24.33s | 50 DMs cold cache -> find_conversation + history + 1 thread |
| `WF1_dm_lookup_warm` | 3 | 5 | 60.0% | 5,960 | 5.53s | Warm SQLite contact cache -> find_conversation + history + 1 thread |
| `WF2_channel_summary_with_authors` | 25 | 50 | 50.0% | 32,950 | 47.58s | 1 list_channels + 1 history(50) + 5 threads + 18 get_user_info lookups to resolve author IDs |
| `WF3_search_and_context` | 9 | 18 | 50.0% | 8,899 | 17.13s | search(12) + 2 threads + 1 channel_info + 5 user_info |
| `WF4_recent_dms_realistic` | 16 | 137 | 11.7% | 10,575 | 51.61s | 50 DMs, cold cache, 30% latest metadata present / 70% info+history fallback |
| `WF5_find_users_then_resolve_dm` | 12 | 27 | 44.4% | 2,848 | 23.43s | find_users('Alex') over 200 users -> 11 resolve_existing_conversations |

---

## 4. Internal CPU, Pagination, SQLite Cache & Lock Contention

### 4a. `emit_page()` Scaling ($O(N^2)$ `wire_size` Re-serialization)

| Payload Type | Req Items | Returned | `wire_size()` Calls | p50 (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `plain_messages` | 10 | 10 | 11 | 0.206 | 0.208 |
| `plain_messages` | 25 | 25 | 26 | 0.934 | 0.936 |
| `plain_messages` | 50 | 50 | 51 | 3.297 | 3.299 |
| `plain_messages` | 100 | 100 | 101 | 12.322 | 12.324 |
| `rich_messages_with_blocks` | 10 | 10 | 11 | 0.373 | 0.374 |
| `rich_messages_with_blocks` | 25 | 25 | 26 | 1.854 | 1.854 |
| `rich_messages_with_blocks` | 50 | 50 | 51 | 6.76 | 6.759 |
| `rich_messages_with_blocks` | 100 | 100 | 101 | 25.464 | 25.397 |
| `oversized_500KiB_binary_search_excerpt` | 1 | 1 | -1 | 17.227 | 17.23 |

### 4b. SQLite MetadataCache, Redaction, Policy Validation & Lock Contention
- **MetadataCache**: 100 sequential `get()` calls = **48.88 ms** (`0.489 ms/get`) vs single batched SQLite read = **0.181 ms** (**270.1x** faster).
- **`_redact()` latency**: 50 KiB = `0.085 ms`, 200 KiB = `0.342 ms`, 1 MiB = `1.764 ms`.
- **`policy.validate()`**: `1.11 µs/call` (`900,603 ops/sec`).
- **Global `_READ_LOCK` contention (4 concurrent 50ms calls)**: Ideal parallel = `50.0 ms`, Actual = **208.93 ms** (**4.18x** serialized).

---

## 5. Agent Understandability & Message Clarity Scorecard

### Overall Understandability Score: **50.4 / 100**

| Dimension | Score / 100 | Key Finding |
|---|---:|---|
| Schema & Parameter Clarity | 36.9 | `0/43` (0.0%) params have descriptions; `26` unconstrained string params |
| Message Self-Containment | 30.0 | Raw `U...` author IDs & `<@U...>` mentions (`16` extra lookups per 50 msgs); raw epoch `ts` (`1765900000.000000`) with no ISO-8601 |
| Signal-to-Noise Efficiency | 43.3 | Redundant `blocks` consume `49.3%` of message tokens (`7,826` tokens in 50 msgs) |
| Completeness Transparency | 92.0 | Explicit `complete`, `truncated`, `next_cursor`, `warning`, `resolution`, `coverage`, `order` |
| Error Actionability | 50.0 | `70` enum codes; returns only `error` (+ `retry_after`) with zero field name or remediation hint |

