# Local Slack MCP — Comprehensive Baseline Benchmark Report

- **Timestamp (UTC)**: `2026-12-17T14:42:51.968021+00:00`
- **Python**: `3.11.16` on `Darwin 27.0.0 (arm64)`
- **Git SHA**: `778f0ee`

---

## 1. Spin-Up & Lifecycle Latency

| Stage | p50 (ms) | Mean (ms) | p95 (ms) |
|---|---:|---:|---:|
| Cold Python `import sys` | 22.252 | 22.141 | 25.335 |
| Cold `import slack_mcp.policy` | 31.849 | 34.469 | 39.369 |
| Cold `import slack_mcp.reader` | 48.338 | 51.839 | 60.091 |
| Cold `import slack_mcp.mcp_stdio` | 38.832 | 37.991 | 41.029 |
| Cold `import slack_mcp.server` | 49.384 | 48.796 | 52.195 |
| In-process `create_server()` (13 tools + rebuild) | 0.011 | 0.012 | 0.017 |
| Dev stdio: spawn -> `initialize` | 43.323 | 44.654 | 47.569 |
| Dev stdio: `list_tools()` | 0.499 | 0.533 | 0.615 |
| Dev stdio: first call (`reader_status`) | 0.61 | 0.626 | 0.697 |
| Dev stdio: **Total Time-to-First-Tool-Result** | **44.419** | **45.812** | **48.833** |
| Installed runtime (`~/.local/bin`): **Total TTFR** | **203.014** | **210.928** | **241.117** |

- **Peak Server Memory (RSS)**: `26.05 MB`
- **Installed Runtime Disk Size**: `169.4 KB` (baseline was `45,056 KB` / `44 MB`)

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
- **Block Kit Token Multiplier**: **1.96x** (`15,977` vs `8,151` est. tokens for 50 messages)
- **Signal (`text`) Share (rich w/ blocks)**: **12.69%** vs **`blocks` share: 47.74%**
- **Signal (`text`) Share (plain w/o blocks)**: **24.87%**
- **200 KiB Wire Cap Check (100 rich msgs)**: returned `100/100` items, `wire_size=88,714` bytes (double-escape wire overhead: `+9.28%`), `complete=True`

| Tool / Call | Items | Raw Bytes | Wire Bytes | Est. Tokens | Tokens/Item |
|---|---:|---:|---:|---:|---:|
| `list_workspaces` | 1 | 150 | 351 | 65 | 65.0 |
| `reader_status` | 1 | 324 | 549 | 142 | 142.0 |
| `get_user_info` | 1 | 238 | 459 | 111 | 111.0 |
| `list_users(50)` | 50 | 10,859 | 12,670 | 4,912 | 98.2 |
| `find_users('Alex')` | 7 | 1,678 | 2,115 | 756 | 108.0 |
| `list_channels(40)` | 40 | 11,353 | 12,766 | 4,614 | 115.3 |
| `get_channel_info` | 1 | 314 | 533 | 122 | 122.0 |
| `resolve_existing_conversations` | 1 | 426 | 679 | 204 | 204.0 |
| `get_channel_history(10, rich)` | 10 | 8,523 | 9,488 | 3,365 | 336.5 |
| `get_channel_history(50, rich)` | 50 | 40,823 | 44,706 | 15,977 | 319.5 |
| `get_channel_history(100, rich)` | 100 | 81,183 | 88,714 | 31,731 | 317.3 |
| `get_thread(7 msgs, rich)` | 7 | 4,848 | 5,581 | 2,180 | 311.4 |
| `search_messages(25, rich)` | 25 | 20,629 | 22,696 | 8,089 | 323.6 |
| `find_conversation('Alex', 3 matches)` | 3 | 1,013 | 1,342 | 443 | 147.7 |
| `list_recent_conversations(20)` | 20 | 7,251 | 8,466 | 3,372 | 168.6 |

---

## 3. HTTP Requests, Budget Pressure & End-to-End Agent Workflows

### 3a. ContactScan Scaling (10-Request Budget = 9 Useful Requests / Turn)

| Scenario | DMs | MCP Turns | Total HTTP | `auth.test` % | Total Tokens | Proj. Net (200ms RTT) | Proj. E2E (+1.5s/turn) |
|---|---:|---:|---:|---:|---:|---:|---:|
| find_conversation (cold) | 10 | 1 | 3 | 33.3% | 219 | 0.6s | 2.1s |
| find_conversation (warm) | 10 | 1 | 0 | 0.0% | 219 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 10 | 1 | 10 | 0.0% | 1,417 | 2.0s | 3.5s |
| list_recent_conversations (cold, Slack provides latest) | 10 | 1 | 3 | 33.3% | 1,737 | 0.6s | 2.1s |
| find_conversation (cold) | 25 | 1 | 3 | 33.3% | 219 | 0.6s | 2.1s |
| find_conversation (warm) | 25 | 1 | 0 | 0.0% | 219 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 25 | 2 | 25 | 0.0% | 3,514 | 5.0s | 8.0s |
| list_recent_conversations (cold, Slack provides latest) | 25 | 2 | 3 | 33.3% | 4,318 | 0.6s | 3.6s |
| find_conversation (cold) | 50 | 1 | 3 | 33.3% | 219 | 0.6s | 2.1s |
| find_conversation (warm) | 50 | 1 | 0 | 0.0% | 219 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 50 | 3 | 50 | 0.0% | 6,928 | 10.0s | 14.5s |
| list_recent_conversations (cold, Slack provides latest) | 50 | 3 | 3 | 33.3% | 8,527 | 0.6s | 5.1s |
| find_conversation (cold) | 100 | 1 | 3 | 33.3% | 219 | 0.6s | 2.1s |
| find_conversation (warm) | 100 | 1 | 0 | 0.0% | 219 | 0.0s | 1.5s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 100 | 6 | 100 | 0.0% | 13,889 | 20.01s | 29.01s |
| list_recent_conversations (cold, Slack provides latest) | 100 | 5 | 3 | 33.3% | 16,958 | 0.61s | 8.11s |

### 3b. Realistic End-to-End Agent Workflows

| Workflow | Tool Calls | HTTP Reqs | `auth.test` % | Context Tokens | Proj. E2E (200ms RTT + 1.5s/turn) | Notes |
|---|---:|---:|---:|---:|---:|---|
| `WF1_dm_lookup_cold` | 3 | 5 | 20.0% | 5,891 | 5.5s | 50 DMs cold cache -> find_conversation + history + 1 thread |
| `WF1_dm_lookup_warm` | 3 | 2 | 0.0% | 5,891 | 4.9s | Warm SQLite contact cache -> find_conversation + history + 1 thread |
| `WF2_channel_summary_with_authors` | 25 | 26 | 3.8% | 32,950 | 42.71s | 1 list_channels + 1 history(50) + 5 threads + 18 get_user_info lookups |
| `WF3_search_and_context` | 9 | 10 | 10.0% | 8,900 | 15.5s | search(12) + 2 threads + 1 channel_info + 5 user_info |
| `WF4_recent_dms_realistic` | 3 | 38 | 2.6% | 7,404 | 12.11s | 50 DMs, cold cache, 30% latest metadata present / 70% fallback |
| `WF5_find_users_then_resolve_dm` | 12 | 13 | 7.7% | 2,848 | 20.61s | find_users('Alex') over 200 users -> 11 resolve_existing_conversations |

---

## 4. Internal CPU, Pagination, SQLite Cache & Lock Contention

### 4a. `emit_page()` Scaling ($O(N^2)$ `wire_size` Re-serialization)

| Payload Type | Req Items | Returned | `wire_size()` Calls | p50 (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `plain_messages` | 10 | 10 | 2 | 0.068 | 0.071 |
| `plain_messages` | 25 | 25 | 2 | 0.192 | 0.245 |
| `plain_messages` | 50 | 50 | 2 | 0.298 | 0.295 |
| `plain_messages` | 100 | 100 | 2 | 0.572 | 0.572 |
| `rich_messages_with_blocks` | 10 | 10 | 2 | 0.125 | 0.125 |
| `rich_messages_with_blocks` | 25 | 25 | 2 | 0.284 | 0.288 |
| `rich_messages_with_blocks` | 50 | 50 | 2 | 0.577 | 0.586 |
| `rich_messages_with_blocks` | 100 | 100 | 2 | 1.11 | 1.113 |
| `oversized_500KiB_binary_search_excerpt` | 1 | 1 | -1 | 16.699 | 16.714 |

### 4b. SQLite MetadataCache, Redaction, Policy Validation & Lock Contention
- **MetadataCache**: 100 sequential `get()` calls = **0.21 ms** (`0.002 ms/get`) vs single batched SQLite read = **0.03 ms** (**6.9x** faster).
- **`_redact()` latency**: 50 KiB = `0.083 ms`, 200 KiB = `0.415 ms`, 1 MiB = `1.668 ms`.
- **`policy.validate()`**: `1.11 µs/call` (`901,571 ops/sec`).
- **Global `_READ_LOCK` contention (4 concurrent 50ms calls)**: Ideal parallel = `50.0 ms`, Actual = **55.3 ms** (**1.11x** serialized).

---

## 5. Agent Understandability & Message Clarity Scorecard

### Overall Understandability Score: **50.4 / 100**

| Dimension | Score / 100 | Key Finding |
|---|---:|---|
| Schema & Parameter Clarity | 36.9 | `0/43` (0.0%) params have descriptions; `26` unconstrained string params |
| Message Self-Containment | 30.0 | Raw `U...` author IDs & `<@U...>` mentions (`16` extra lookups per 50 msgs); raw epoch `ts` (`1765900000.000000`) with no ISO-8601 |
| Signal-to-Noise Efficiency | 43.3 | Redundant `blocks` consume `49.3%` of message tokens (`7,826` tokens in 50 msgs) |
| Completeness Transparency | 92.0 | Explicit `complete`, `truncated`, `next_cursor`, `warning`, `resolution`, `coverage`, `order` |
| Error Actionability | 50.0 | `68` enum codes; returns only `error` (+ `retry_after`) with zero field name or remediation hint |

