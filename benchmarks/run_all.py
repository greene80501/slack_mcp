"""Master runner for the local-slack-mcp benchmark suite.

Usage:
    .venv/bin/python -m benchmarks.run_all
    .venv/bin/python -m benchmarks.run_all --name after_blocks_fix --compare benchmarks/results/baseline.json
"""

from __future__ import annotations

import argparse
import json
import platform
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from benchmarks.bench_internals import run_internal_benchmarks
from benchmarks.bench_requests_and_workflows import run_request_and_workflow_benchmarks
from benchmarks.bench_startup import run_startup_benchmarks
from benchmarks.bench_tokens_and_messages import run_token_and_message_benchmarks
from benchmarks.bench_understandability import run_understandability_benchmarks


def _render_markdown(data: dict[str, Any]) -> str:
    st = data["startup"]
    tk = data["tokens_and_messages"]
    rq = data["requests_and_workflows"]
    it = data["internals"]
    ud = data["understandability"]

    upfront = tk["upfront_mcp_overhead"]
    rich50 = tk["message_anatomy_50_rich_with_blocks"]
    plain50 = tk["message_anatomy_50_plain_without_blocks"]
    rich100 = tk["message_anatomy_100_rich_budget_test"]
    dev_stdio = st["dev_venv_stdio"]["metrics_ms"]

    lines: list[str] = [
        "# Local Slack MCP — Comprehensive Baseline Benchmark Report",
        "",
        f"- **Timestamp (UTC)**: `{data['meta']['timestamp_utc']}`",
        f"- **Python**: `{data['meta']['python']}` on `{data['meta']['platform']}`",
        f"- **Git SHA**: `{data['meta']['git_sha']}`",
        "",
        "---",
        "",
        "## 1. Spin-Up & Lifecycle Latency",
        "",
        "| Stage | p50 (ms) | Mean (ms) | p95 (ms) |",
        "|---|---:|---:|---:|",
        f"| Cold Python `import sys` | {st['cold_imports_ms']['python_noop']['p50']} | {st['cold_imports_ms']['python_noop']['mean']} | {st['cold_imports_ms']['python_noop']['p95']} |",
        f"| Cold `import slack_mcp.policy` | {st['cold_imports_ms']['slack_mcp.policy']['p50']} | {st['cold_imports_ms']['slack_mcp.policy']['mean']} | {st['cold_imports_ms']['slack_mcp.policy']['p95']} |",
        f"| Cold `import slack_mcp.reader` | {st['cold_imports_ms']['slack_mcp.reader']['p50']} | {st['cold_imports_ms']['slack_mcp.reader']['mean']} | {st['cold_imports_ms']['slack_mcp.reader']['p95']} |",
        f"| Cold `import slack_mcp.mcp_stdio` | {st['cold_imports_ms'].get('slack_mcp.mcp_stdio', {'p50': 0, 'mean': 0, 'p95': 0})['p50']} | {st['cold_imports_ms'].get('slack_mcp.mcp_stdio', {'p50': 0, 'mean': 0, 'p95': 0})['mean']} | {st['cold_imports_ms'].get('slack_mcp.mcp_stdio', {'p50': 0, 'mean': 0, 'p95': 0})['p95']} |",
        f"| Cold `import slack_mcp.server` | {st['cold_imports_ms']['slack_mcp.server']['p50']} | {st['cold_imports_ms']['slack_mcp.server']['mean']} | {st['cold_imports_ms']['slack_mcp.server']['p95']} |",
        f"| In-process `create_server()` (13 tools + rebuild) | {st['create_server_in_process_ms']['p50']} | {st['create_server_in_process_ms']['mean']} | {st['create_server_in_process_ms']['p95']} |",
        f"| Dev stdio: spawn -> `initialize` | {dev_stdio['spawn_to_initialized_ms']['p50']} | {dev_stdio['spawn_to_initialized_ms']['mean']} | {dev_stdio['spawn_to_initialized_ms']['p95']} |",
        f"| Dev stdio: `list_tools()` | {dev_stdio['list_tools_ms']['p50']} | {dev_stdio['list_tools_ms']['mean']} | {dev_stdio['list_tools_ms']['p95']} |",
        f"| Dev stdio: first call (`reader_status`) | {dev_stdio['first_call_reader_status_ms']['p50']} | {dev_stdio['first_call_reader_status_ms']['mean']} | {dev_stdio['first_call_reader_status_ms']['p95']} |",
        f"| Dev stdio: **Total Time-to-First-Tool-Result** | **{dev_stdio['time_to_first_tool_result_ms']['p50']}** | **{dev_stdio['time_to_first_tool_result_ms']['mean']}** | **{dev_stdio['time_to_first_tool_result_ms']['p95']}** |",
    ]
    if "installed_runtime_stdio" in st:
        inst = st["installed_runtime_stdio"]["metrics_ms"]
        lines.append(
            f"| Installed runtime (`~/.local/bin`): **Total TTFR** | **{inst['time_to_first_tool_result_ms']['p50']}** | **{inst['time_to_first_tool_result_ms']['mean']}** | **{inst['time_to_first_tool_result_ms']['p95']}** |"
        )
    lines.extend(
        [
            "",
            f"- **Peak Server Memory (RSS)**: `{st['server_peak_rss_mb']} MB`",
            f"- **Installed Runtime Disk Size**: `{st.get('installed_runtime_kb', 'N/A')} KB` (baseline was `45,056 KB` / `44 MB`)",
            "",
            "---",
            "",
            "## 2. Token Usage, Schema Overhead & Message Anatomy",
            "",
            "### 2a. Upfront MCP Context Tax (Every Agent Conversation)",
            f"- **Server `instructions`**: `{upfront['server_instructions']['bytes']:,}` bytes / **~{upfront['server_instructions']['est_tokens']:,} tokens**",
            f"- **`tools/list` (13 tools)**: `{upfront['tools_list_wire']['bytes']:,}` bytes / **~{upfront['tools_list_wire']['est_tokens']:,} tokens**",
            f"- **Total Upfront Context Cost**: `{upfront['total_upfront_context_bytes']:,}` bytes / **~{upfront['total_upfront_context_est_tokens']:,} tokens**",
            "",
            "| Tool | Params | Desc Tokens | Schema Tokens | Total Est. Tokens |",
            "|---|---:|---:|---:|---:|",
        ]
    )
    for t in upfront["per_tool_schema"]:
        lines.append(
            f"| `{t['name']}` | {t['param_count']} | {t['description_est_tokens']} | {t['schema_est_tokens']} | {t['total_est_tokens']} |"
        )

    lines.extend(
        [
            "",
            "### 2b. Message Payload Anatomy (50 Messages: With vs Without Slack `blocks`)",
            f"- **Block Kit Token Multiplier**: **{tk['blocks_token_multiplier']}x** (`{rich50['total_est_tokens']:,}` vs `{plain50['total_est_tokens']:,}` est. tokens for 50 messages)",
            f"- **Signal (`text`) Share (rich w/ blocks)**: **{rich50['signal_text_pct']}%** vs **`blocks` share: {rich50['blocks_pct']}%**",
            f"- **Signal (`text`) Share (plain w/o blocks)**: **{plain50['signal_text_pct']}%**",
            f"- **200 KiB Wire Cap Check (100 rich msgs)**: returned `{rich100['item_count']}/100` items, `wire_size={rich100['wire_size_bytes']:,}` bytes (double-escape wire overhead: `+{rich100['wire_overhead_pct']}%`), `complete={rich100['complete']}`",
            "",
            "| Tool / Call | Items | Raw Bytes | Wire Bytes | Est. Tokens | Tokens/Item |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for label, p in tk["per_tool_payloads"].items():
        lines.append(
            f"| `{label}` | {p['item_count']} | {p['bytes']:,} | {p['wire_size_bytes']:,} | {p['est_tokens']:,} | {p['tokens_per_item']} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 3. HTTP Requests, Budget Pressure & End-to-End Agent Workflows",
            "",
            "### 3a. ContactScan Scaling (10-Request Budget = 9 Useful Requests / Turn)",
            "",
            "| Scenario | DMs | MCP Turns | Total HTTP | `auth.test` % | Total Tokens | Proj. Net (200ms RTT) | Proj. E2E (+1.5s/turn) |",
            "|---|---:|---:|---:|---:|---:|---:|---:|",
        ]
    )
    for r in rq["contact_scan_scaling"]:
        lines.append(
            f"| {r['scenario']} | {r['n_dms']} | {r['mcp_turns']} | {r['http_total']} | {r['auth_test_pct']}% | {r['total_response_est_tokens']:,} | {r['projected_network_only_200ms_rtt_s']}s | {r['projected_e2e_with_agent_turns_s']}s |"
        )

    lines.extend(
        [
            "",
            "### 3b. Realistic End-to-End Agent Workflows",
            "",
            "| Workflow | Tool Calls | HTTP Reqs | `auth.test` % | Context Tokens | Proj. E2E (200ms RTT + 1.5s/turn) | Notes |",
            "|---|---:|---:|---:|---:|---:|---|",
        ]
    )
    for w in rq["end_to_end_workflows"]:
        lines.append(
            f"| `{w['workflow']}` | {w['mcp_tool_calls']} | {w['http_total']} | {w['auth_test_pct']}% | {w['total_response_est_tokens']:,} | {w['projected_e2e_with_agent_turns_s']}s | {w['notes']} |"
        )

    lines.extend(
        [
            "",
            "---",
            "",
            "## 4. Internal CPU, Pagination, SQLite Cache & Lock Contention",
            "",
            "### 4a. `emit_page()` Scaling ($O(N^2)$ `wire_size` Re-serialization)",
            "",
            "| Payload Type | Req Items | Returned | `wire_size()` Calls | p50 (ms) | Mean (ms) |",
            "|---|---:|---:|---:|---:|---:|",
        ]
    )
    for e in it["emit_page_scaling"]:
        lines.append(
            f"| `{e['payload_type']}` | {e['requested_items']} | {e['returned_items']} | {e['wire_size_calls_per_emit']} | {e['latency_ms']['p50']} | {e['latency_ms']['mean']} |"
        )

    mc = it["metadata_cache_sqlite"]
    lk = it["read_lock_contention"]
    rv = it["redact_and_validate"]
    lines.extend(
        [
            "",
            "### 4b. SQLite MetadataCache, Redaction, Policy Validation & Lock Contention",
            f"- **MetadataCache**: 100 sequential `get()` calls = **{mc['total_100_sequential_gets_ms']} ms** (`{mc['single_get_ms']['mean']} ms/get`) vs single batched SQLite read = **{mc['single_batched_sqlite_read_100_rows_ms']['mean']} ms** (**{mc['batch_speedup_factor']}x** faster).",
            f"- **`_redact()` latency**: 50 KiB = `{rv['redact_ms']['50KiB']['mean']} ms`, 200 KiB = `{rv['redact_ms']['200KiB']['mean']} ms`, 1 MiB = `{rv['redact_ms']['1000KiB']['mean']} ms`.",
            f"- **`policy.validate()`**: `{rv['policy_validate']['us_per_call']} µs/call` (`{rv['policy_validate']['ops_per_sec']:,} ops/sec`).",
            f"- **Global `_READ_LOCK` contention (4 concurrent 50ms calls)**: Ideal parallel = `{lk['ideal_parallel_ms']} ms`, Actual = **{lk['actual_wall_ms']} ms** (**{lk['serialization_factor']}x** serialized).",
            "",
            "---",
            "",
            "## 5. Agent Understandability & Message Clarity Scorecard",
            "",
            f"### Overall Understandability Score: **{ud['scorecard']['overall_score_out_of_100']} / 100**",
            "",
            "| Dimension | Score / 100 | Key Finding |",
            "|---|---:|---|",
            f"| Schema & Parameter Clarity | {ud['scorecard']['dimensions']['schema_and_param_clarity']} | `{ud['schema_audit']['params_with_description']}/{ud['schema_audit']['total_parameters']}` ({ud['schema_audit']['param_description_coverage_pct']}%) params have descriptions; `{len(ud['schema_audit']['opaque_unconstrained_string_params'])}` unconstrained string params |",
            f"| Message Self-Containment | {ud['scorecard']['dimensions']['message_self_containment']} | Inline author names={ud['message_understandability']['author_name_inline']}, ISO-8601={ud['message_understandability']['iso8601_timestamp_inline']}, unresolved mentions={ud['message_understandability']['inline_user_mentions_unresolved']}, extra lookups/50 msgs={ud['message_understandability']['extra_tool_calls_to_resolve_names']} |",
            f"| Signal-to-Noise Efficiency | {ud['scorecard']['dimensions']['signal_to_noise_efficiency']} | Redundant `blocks` consume `{ud['message_understandability']['redundant_block_pct_of_messages']}%` of message tokens (`{ud['message_understandability']['redundant_block_est_tokens_in_50_msgs']:,}` tokens in 50 msgs) |",
            f"| Completeness Transparency | {ud['scorecard']['dimensions']['completeness_transparency']} | Explicit `complete`, `truncated`, `next_cursor`, `warning`, `resolution`, `coverage`, `order` |",
            f"| Error Actionability | {ud['scorecard']['dimensions']['error_actionability']} | `{ud['error_actionability']['distinct_error_codes_in_src']}` enum codes; fields={ud['error_actionability']['mcp_error_payload_fields']} |",
            "",
        ]
    )
    return "\n".join(lines)


def _git_sha(repo_root: Path) -> str:
    import subprocess

    try:
        return (
            subprocess.check_output(
                ["git", "rev-parse", "--short", "HEAD"], cwd=repo_root
            )
            .decode()
            .strip()
        )
    except Exception:
        return "unknown"


def _print_comparison(current: dict[str, Any], baseline: dict[str, Any]) -> None:
    def _delta(
        label: str, cur: float, base: float, lower_is_better: bool = True
    ) -> None:
        diff = cur - base
        pct = (diff / base * 100.0) if base else 0.0
        good = (diff < 0) if lower_is_better else (diff > 0)
        tag = (
            "IMPROVED"
            if (good and abs(diff) > 1e-6)
            else ("UNCHANGED" if abs(diff) <= 1e-6 else "REGRESSED")
        )
        print(f"  {label:42s} {base:10.2f} -> {cur:10.2f} ({pct:+6.1f}%) [{tag}]")

    print("\n=== COMPARISON VS BASELINE ===")
    _delta(
        "Dev stdio TTFR p50 (ms)",
        current["startup"]["dev_venv_stdio"]["metrics_ms"][
            "time_to_first_tool_result_ms"
        ]["p50"],
        baseline["startup"]["dev_venv_stdio"]["metrics_ms"][
            "time_to_first_tool_result_ms"
        ]["p50"],
    )
    _delta(
        "Server Peak RSS (MB)",
        current["startup"]["server_peak_rss_mb"],
        baseline["startup"]["server_peak_rss_mb"],
    )
    if "installed_runtime_kb" in current["startup"]:
        _delta(
            "Installed Runtime Size (KB)",
            current["startup"]["installed_runtime_kb"],
            45056.0,
        )
    _delta(
        "Concurrency 4x50ms wall (ms)",
        current["internals"]["read_lock_contention"]["actual_wall_ms"],
        baseline["internals"]["read_lock_contention"]["actual_wall_ms"],
    )
    _delta(
        "Upfront MCP context tokens",
        current["tokens_and_messages"]["upfront_mcp_overhead"][
            "total_upfront_context_est_tokens"
        ],
        baseline["tokens_and_messages"]["upfront_mcp_overhead"][
            "total_upfront_context_est_tokens"
        ],
    )
    _delta(
        "50 rich msgs tokens",
        current["tokens_and_messages"]["message_anatomy_50_rich_with_blocks"][
            "total_est_tokens"
        ],
        baseline["tokens_and_messages"]["message_anatomy_50_rich_with_blocks"][
            "total_est_tokens"
        ],
    )
    _delta(
        "MetadataCache 100 gets (ms)",
        current["internals"]["metadata_cache_sqlite"]["total_100_sequential_gets_ms"],
        baseline["internals"]["metadata_cache_sqlite"]["total_100_sequential_gets_ms"],
    )
    _delta(
        "Understandability score (/100)",
        current["understandability"]["scorecard"]["overall_score_out_of_100"],
        baseline["understandability"]["scorecard"]["overall_score_out_of_100"],
        lower_is_better=False,
    )


def main() -> int:
    parser = argparse.ArgumentParser(
        description="Run full local-slack-mcp benchmark suite."
    )
    parser.add_argument(
        "--name",
        default="baseline",
        help="Output filename prefix under benchmarks/results/",
    )
    parser.add_argument(
        "--compare",
        type=Path,
        default=None,
        help="Optional baseline JSON to diff against",
    )
    args = parser.parse_args()

    repo_root = Path(__file__).resolve().parents[1]
    results_dir = repo_root / "benchmarks" / "results"
    results_dir.mkdir(parents=True, exist_ok=True)

    with tempfile.TemporaryDirectory(prefix="slack-mcp-bench-") as td:
        tmp_dir = Path(td)
        print("[1/5] Running startup & lifecycle benchmarks...", flush=True)
        startup = run_startup_benchmarks()
        print("[2/5] Running token, schema & message anatomy benchmarks...", flush=True)
        tokens_and_messages = run_token_and_message_benchmarks(tmp_dir / "tokens")
        print(
            "[3/5] Running HTTP request & E2E agent workflow benchmarks...", flush=True
        )
        requests_and_workflows = run_request_and_workflow_benchmarks(
            tmp_dir / "requests"
        )
        print(
            "[4/5] Running internal CPU, SQLite & lock contention benchmarks...",
            flush=True,
        )
        internals = run_internal_benchmarks(tmp_dir / "internals")
        print("[5/5] Running agent understandability & ergonomics audit...", flush=True)
        understandability = run_understandability_benchmarks(repo_root)

    payload: dict[str, Any] = {
        "meta": {
            "timestamp_utc": datetime.now(timezone.utc).isoformat(),
            "python": sys.version.split()[0],
            "platform": f"{platform.system()} {platform.release()} ({platform.machine()})",
            "git_sha": _git_sha(repo_root),
        },
        "startup": startup,
        "tokens_and_messages": tokens_and_messages,
        "requests_and_workflows": requests_and_workflows,
        "internals": internals,
        "understandability": understandability,
    }

    json_path = results_dir / f"{args.name}.json"
    md_path = results_dir / f"{args.name}_report.md"
    json_path.write_text(json.dumps(payload, indent=2) + "\n")
    md_path.write_text(_render_markdown(payload) + "\n")
    print(f"\nSaved JSON telemetry: {json_path}")
    print(f"Saved Markdown report: {md_path}")

    if args.compare and args.compare.is_file():
        _print_comparison(payload, json.loads(args.compare.read_text()))

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
