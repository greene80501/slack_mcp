# Local Slack MCP — Comprehensive Baseline Benchmark Report

- **Timestamp (UTC)**: `2026-12-17T14:39:58.641838+00:00`
- **Python**: `3.11.16` on `Darwin 27.0.0 (arm64)`
- **Git SHA**: `40784b6`

---

## 1. Spin-Up & Lifecycle Latency

| Stage | p50 (ms) | Mean (ms) | p95 (ms) |
|---|---:|---:|---:|
| Cold Python `import sys` | 21.154 | 20.108 | 25.149 |
| Cold `import slack_mcp.policy` | 28.954 | 29.093 | 30.673 |
| Cold `import slack_mcp.reader` | 45.565 | 45.99 | 49.746 |
| Cold `import slack_mcp.mcp_stdio` | 39.367 | 38.686 | 39.53 |
| Cold `import slack_mcp.server` | 49.028 | 46.543 | 50.091 |
| In-process `create_server()` (13 tools + rebuild) | 0.011 | 0.012 | 0.018 |
| Dev stdio: spawn -> `initialize` | 43.834 | 43.351 | 45.399 |
| Dev stdio: `list_tools()` | 0.545 | 0.541 | 0.643 |
| Dev stdio: first call (`reader_status`) | 0.634 | 0.754 | 1.23 |
| Dev stdio: **Total Time-to-First-Tool-Result** | **45.087** | **44.646** | **46.966** |
| Installed runtime (`~/.local/bin`): **Total TTFR** | **188.37** | **196.269** | **225.219** |

- **Peak Server Memory (RSS)**: `25.75 MB`
- **Installed Runtime Disk Size**: `144.0 KB` (baseline was `45,056 KB` / `44 MB`)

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
- **Block Kit Token Multiplier**: **1.96x** (`15,976` vs `8,151` est. tokens for 50 messages)
- **Signal (`text`) Share (rich w/ blocks)**: **12.69%** vs **`blocks` share: 47.73%**
- **Signal (`text`) Share (plain w/o blocks)**: **24.87%**
- **200 KiB Wire Cap Check (100 rich msgs)**: returned `100/100` items, `wire_size=88,708` bytes (double-escape wire overhead: `+9.28%`), `complete=True`

| Tool / Call | Items | Raw Bytes | Wire Bytes | Est. Tokens | Tokens/Item |
|---|---:|---:|---:|---:|---:|
| `list_workspaces` | 1 | 150 | 351 | 65 | 65.0 |
| `reader_status` | 1 | 279 | 496 | 115 | 115.0 |
| `get_user_info` | 1 | 238 | 459 | 111 | 111.0 |
| `list_users(50)` | 50 | 10,859 | 12,670 | 4,906 | 98.1 |
| `find_users('Alex')` | 7 | 1,678 | 2,115 | 756 | 108.0 |
| `list_channels(40)` | 40 | 11,353 | 12,766 | 4,614 | 115.3 |
| `get_channel_info` | 1 | 314 | 533 | 122 | 122.0 |
| `resolve_existing_conversations` | 1 | 426 | 679 | 204 | 204.0 |
| `get_channel_history(10, rich)` | 10 | 8,523 | 9,488 | 3,365 | 336.5 |
| `get_channel_history(50, rich)` | 50 | 40,821 | 44,704 | 15,976 | 319.5 |
| `get_channel_history(100, rich)` | 100 | 81,177 | 88,708 | 31,729 | 317.3 |
| `get_thread(7 msgs, rich)` | 7 | 4,847 | 5,580 | 2,180 | 311.4 |
| `search_messages(25, rich)` | 25 | 20,626 | 22,693 | 8,088 | 323.5 |
| `find_conversation('Alex', 3 matches)` | 3 | 1,196 | 1,541 | 512 | 170.7 |
| `list_recent_conversations(20)` | 20 | 7,433 | 8,664 | 3,441 | 172.1 |

---

## 3. HTTP Requests, Budget Pressure & End-to-End Agent Workflows

### 3a. ContactScan Scaling (10-Request Budget = 9 Useful Requests / Turn)

| Scenario | DMs | MCP Turns | Total HTTP | `auth.test` % | Total Tokens | Proj. Net (200ms RTT) | Proj. E2E (+1.5s/turn) |
|---|---:|---:|---:|---:|---:|---:|---:|
| find_conversation (cold) | 10 | 2 | 13 | 15.4% | 495 | 2.62s | 5.62s |
| find_conversation (warm) | 10 | 1 | 1 | 100.0% | 288 | 0.2s | 1.7s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 10 | 3 | 23 | 13.0% | 1,981 | 4.62s | 9.12s |
| list_recent_conversations (cold, Slack provides latest) | 10 | 2 | 13 | 15.4% | 2,012 | 2.63s | 5.63s |
| find_conversation (cold) | 25 | 3 | 29 | 10.3% | 693 | 5.83s | 10.33s |
| find_conversation (warm) | 25 | 1 | 1 | 100.0% | 288 | 0.21s | 1.71s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 25 | 7 | 57 | 12.3% | 4,873 | 11.45s | 21.95s |
| list_recent_conversations (cold, Slack provides latest) | 25 | 4 | 30 | 13.3% | 4,859 | 6.08s | 12.08s |
| find_conversation (cold) | 50 | 6 | 57 | 10.5% | 1,289 | 11.47s | 20.47s |
| find_conversation (warm) | 50 | 1 | 1 | 100.0% | 288 | 0.22s | 1.72s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 50 | 14 | 114 | 12.3% | 9,776 | 22.9s | 43.9s |
| list_recent_conversations (cold, Slack provides latest) | 50 | 8 | 59 | 13.6% | 9,752 | 11.94s | 23.94s |
| find_conversation (cold) | 100 | 12 | 113 | 10.6% | 2,501 | 22.75s | 40.75s |
| find_conversation (warm) | 100 | 1 | 1 | 100.0% | 288 | 0.25s | 1.75s |
| list_recent_conversations (warm profiles, no latest -> info+history fallback) | 100 | 27 | 227 | 11.9% | 19,413 | 45.63s | 86.13s |
| list_recent_conversations (cold, Slack provides latest) | 100 | 16 | 117 | 13.7% | 19,559 | 23.68s | 47.68s |

### 3b. Realistic End-to-End Agent Workflows

| Workflow | Tool Calls | HTTP Reqs | `auth.test` % | Context Tokens | Proj. E2E (200ms RTT + 1.5s/turn) | Notes |
|---|---:|---:|---:|---:|---:|---|
| `WF1_dm_lookup_cold` | 8 | 61 | 13.1% | 6,956 | 24.28s | 50 DMs cold cache -> find_conversation + history + 1 thread |
| `WF1_dm_lookup_warm` | 3 | 5 | 60.0% | 5,960 | 5.53s | Warm SQLite contact cache -> find_conversation + history + 1 thread |
| `WF2_channel_summary_with_authors` | 25 | 50 | 50.0% | 32,947 | 47.51s | 1 list_channels + 1 history(50) + 5 threads + 18 get_user_info lookups |
| `WF3_search_and_context` | 9 | 18 | 50.0% | 8,900 | 17.1s | search(12) + 2 threads + 1 channel_info + 5 user_info |
| `WF4_recent_dms_realistic` | 16 | 137 | 11.7% | 10,530 | 51.55s | 50 DMs, cold cache, 30% latest metadata present / 70% fallback |
| `WF5_find_users_then_resolve_dm` | 12 | 27 | 44.4% | 2,848 | 23.4s | find_users('Alex') over 200 users -> 11 resolve_existing_conversations |

---

## 4. Internal CPU, Pagination, SQLite Cache & Lock Contention

### 4a. `emit_page()` Scaling ($O(N^2)$ `wire_size` Re-serialization)

| Payload Type | Req Items | Returned | `wire_size()` Calls | p50 (ms) | Mean (ms) |
|---|---:|---:|---:|---:|---:|
| `plain_messages` | 10 | 10 | 11 | 0.201 | 0.202 |
| `plain_messages` | 25 | 25 | 26 | 0.913 | 0.911 |
| `plain_messages` | 50 | 50 | 51 | 3.218 | 3.219 |
| `plain_messages` | 100 | 100 | 101 | 11.952 | 11.913 |
| `rich_messages_with_blocks` | 10 | 10 | 11 | 0.368 | 0.371 |
| `rich_messages_with_blocks` | 25 | 25 | 26 | 1.82 | 1.823 |
| `rich_messages_with_blocks` | 50 | 50 | 51 | 6.632 | 6.628 |
| `rich_messages_with_blocks` | 100 | 100 | 101 | 25.027 | 25.013 |
| `oversized_500KiB_binary_search_excerpt` | 1 | 1 | -1 | 16.82 | 16.85 |

### 4b. SQLite MetadataCache, Redaction, Policy Validation & Lock Contention
- **MetadataCache**: 100 sequential `get()` calls = **45.4 ms** (`0.454 ms/get`) vs single batched SQLite read = **0.169 ms** (**268.6x** faster).
- **`_redact()` latency**: 50 KiB = `0.083 ms`, 200 KiB = `0.334 ms`, 1 MiB = `2.303 ms`.
- **`policy.validate()`**: `1.08 µs/call` (`927,938 ops/sec`).
- **Global `_READ_LOCK` contention (4 concurrent 50ms calls)**: Ideal parallel = `50.0 ms`, Actual = **55.34 ms** (**1.11x** serialized).

---

## 5. Agent Understandability & Message Clarity Scorecard

### Overall Understandability Score: **50.4 / 100**

| Dimension | Score / 100 | Key Finding |
|---|---:|---|
| Schema & Parameter Clarity | 36.9 | `0/43` (0.0%) params have descriptions; `26` unconstrained string params |
| Message Self-Containment | 30.0 | Raw `U...` author IDs & `<@U...>` mentions (`16` extra lookups per 50 msgs); raw epoch `ts` (`1765900000.000000`) with no ISO-8601 |
| Signal-to-Noise Efficiency | 43.3 | Redundant `blocks` consume `49.3%` of message tokens (`7,825` tokens in 50 msgs) |
| Completeness Transparency | 92.0 | Explicit `complete`, `truncated`, `next_cursor`, `warning`, `resolution`, `coverage`, `order` |
| Error Actionability | 50.0 | `69` enum codes; returns only `error` (+ `retry_after`) with zero field name or remediation hint |

