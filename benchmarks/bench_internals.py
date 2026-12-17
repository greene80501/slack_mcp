"""Benchmark 4: Internal CPU, pagination O(N^2), SQLite cache, redaction, validation, and concurrency."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import sqlite3
import time
from pathlib import Path
from typing import Any

from benchmarks.metrics import SyntheticWorkspace, summarize_samples
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.mcp_stdio import StdioMCPServer
from slack_mcp.metadata import MetadataCache
import slack_mcp.pages as pages_mod
from slack_mcp.pages import ContinuationStore, PageState, emit_page
from slack_mcp.policy import validate
from slack_mcp.reader import MAX_RESPONSE, _message, _redact


def _bench_emit_page_scaling() -> list[dict[str, Any]]:
    ws = SyntheticWorkspace.generate(
        n_users=30, n_channels=2, n_dms=5, messages_per_channel=120, include_blocks=True
    )
    cred = WorkspaceCredential(
        ws.workspace_name, ws.workspace_url, "xoxc-t", "xoxd-c", ws.workspace_id
    )
    normalized_rich = [
        _message(m, cred, "C00000001")
        for m in ws.messages_by_channel["C00000001"][:100]
    ]
    normalized_plain = [
        {k: v for k, v in m.items() if k != "blocks"} for m in normalized_rich
    ]

    results: list[dict[str, Any]] = []
    orig_wire_size = pages_mod.wire_size

    for label, source in (
        ("plain_messages", normalized_plain),
        ("rich_messages_with_blocks", normalized_rich),
    ):
        for n in (10, 25, 50, 100):
            wire_calls = [0]

            def counted_wire_size(val: Any) -> int:
                wire_calls[0] += 1
                return orig_wire_size(val)

            pages_mod.wire_size = counted_wire_size
            try:
                samples: list[float] = []
                last_page = None
                for _ in range(10):
                    wire_calls[0] = 0
                    store = ContinuationStore()
                    state = PageState(
                        scope="bench", pending=list(source[:n]), done=True
                    )
                    t0 = time.perf_counter()
                    last_page = emit_page(
                        store,
                        state,
                        limit=n,
                        byte_limit=MAX_RESPONSE,
                        metadata={"workspace_id": ws.workspace_id},
                    )
                    samples.append((time.perf_counter() - t0) * 1000.0)
            finally:
                pages_mod.wire_size = orig_wire_size

            results.append(
                {
                    "payload_type": label,
                    "requested_items": n,
                    "returned_items": len(last_page["items"]) if last_page else 0,
                    "wire_size_calls_per_emit": wire_calls[0],
                    "latency_ms": summarize_samples(samples),
                }
            )

    huge_item = {
        "ts": "1765900000.000100",
        "user": "U00000001",
        "channel_id": "C00000001",
        "permalink": "https://acme-enterprise.slack.com/archives/C00000001/p1765900000000100",
        "text": 'Deployment log line with "quotes" and \\backslashes\\ ' * 10000,
    }
    oversized_samples: list[float] = []
    for _ in range(5):
        store = ContinuationStore()
        state = PageState(scope="huge", pending=[huge_item], done=True)
        t0 = time.perf_counter()
        emit_page(
            store,
            state,
            limit=1,
            byte_limit=MAX_RESPONSE,
            metadata={"workspace_id": "T1"},
        )
        oversized_samples.append((time.perf_counter() - t0) * 1000.0)
    results.append(
        {
            "payload_type": "oversized_500KiB_binary_search_excerpt",
            "requested_items": 1,
            "returned_items": 1,
            "wire_size_calls_per_emit": -1,
            "latency_ms": summarize_samples(oversized_samples),
        }
    )
    return results


def _bench_metadata_cache(tmp_dir: Path) -> dict[str, Any]:
    db_path = tmp_dir / "bench_metadata.sqlite3"
    cache = MetadataCache(path=db_path)

    put_samples: list[float] = []
    for i in range(100):
        profile = {
            "id": f"U{i:08d}",
            "name": f"user{i}",
            "real_name": f"User Name {i}",
            "display_name": f"User {i}",
            "email": f"user{i}@acme.com",
            "title": "Engineer",
            "is_bot": False,
            "deleted": False,
            "tz": "America/Denver",
        }
        t0 = time.perf_counter()
        cache.put("scope_bench", "profile", f"U{i:08d}", profile)
        put_samples.append((time.perf_counter() - t0) * 1000.0)

    get_samples: list[float] = []
    t_all = time.perf_counter()
    for i in range(100):
        t0 = time.perf_counter()
        val = cache.get("scope_bench", "profile", f"U{i:08d}")
        assert val is not None
        get_samples.append((time.perf_counter() - t0) * 1000.0)
    total_100_gets_ms = (time.perf_counter() - t_all) * 1000.0

    batch_samples: list[float] = []
    for _ in range(20):
        t0 = time.perf_counter()
        if hasattr(cache, "get_many"):
            parsed = cache.get_many(
                "scope_bench", "profile", [f"U{i:08d}" for i in range(100)]
            )
            assert len(parsed) == 100
        else:
            with sqlite3.connect(db_path) as conn:
                rows = conn.execute(
                    "SELECT key, value FROM metadata WHERE scope=? AND kind='profile'",
                    ("scope_bench",),
                ).fetchall()
                parsed = {k: json.loads(v) for k, v in rows}
                assert len(parsed) == 100
        batch_samples.append((time.perf_counter() - t0) * 1000.0)

    batch_mean = summarize_samples(batch_samples)["mean"]
    return {
        "single_put_ms": summarize_samples(put_samples),
        "single_get_ms": summarize_samples(get_samples),
        "total_100_sequential_gets_ms": round(total_100_gets_ms, 2),
        "single_batched_sqlite_read_100_rows_ms": summarize_samples(batch_samples),
        "batch_speedup_factor": round(total_100_gets_ms / max(0.001, batch_mean), 1),
    }


def _bench_redact_and_validate() -> dict[str, Any]:
    secrets = ("xoxc-1234567890-abcdef", "xoxd-0987654321-fedcba")
    redact_results: dict[str, Any] = {}
    for target_kb in (50, 200, 1000):
        n_items = max(1, (target_kb * 1024) // 400)
        payload = [
            {
                "ts": f"1765900{i:03d}.000100",
                "user": f"U{i:08d}",
                "text": "Normal Slack engineering message discussing deployment latency and service metrics. "
                * 4,
                "permalink": f"https://acme.slack.com/archives/C001/p1765900{i:03d}000100",
            }
            for i in range(n_items)
        ]
        samples: list[float] = []
        for _ in range(10):
            t0 = time.perf_counter()
            _redact(payload, secrets)
            samples.append((time.perf_counter() - t0) * 1000.0)
        redact_results[f"{target_kb}KiB"] = summarize_samples(samples)

    n_calls = 5000
    t0 = time.perf_counter()
    for _ in range(n_calls):
        validate(
            "conversations.history",
            {
                "channel": "C00000001",
                "limit": 50,
                "oldest": "1765900000.000100",
                "inclusive": False,
            },
        )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    return {
        "redact_ms": redact_results,
        "policy_validate": {
            "iterations": n_calls,
            "total_ms": round(elapsed_ms, 2),
            "us_per_call": round((elapsed_ms * 1000.0) / n_calls, 2),
            "ops_per_sec": round(n_calls / (elapsed_ms / 1000.0)),
        },
    }


def _bench_read_lock_contention() -> dict[str, Any]:
    """Measure 4 concurrent 50ms tool calls on StdioMCPServer."""
    srv = StdioMCPServer("lock-bench")
    simulated_io_s = 0.05

    def slow_read(idx: int) -> dict:
        time.sleep(simulated_io_s)
        return {"idx": idx}

    srv.register_tool(
        "slow_read",
        "Simulated I/O tool",
        {
            "type": "object",
            "properties": {"idx": {"type": "integer"}},
            "required": ["idx"],
        },
        slow_read,
    )

    t0 = time.perf_counter()
    with ThreadPoolExecutor(max_workers=4) as pool:
        futs = [
            pool.submit(srv.call_tool_sync, "slow_read", {"idx": i}) for i in range(4)
        ]
        for f in futs:
            assert f.result()["isError"] is False
    wall_ms = (time.perf_counter() - t0) * 1000.0
    return {
        "concurrent_calls": 4,
        "simulated_io_per_call_ms": simulated_io_s * 1000.0,
        "ideal_parallel_ms": simulated_io_s * 1000.0,
        "actual_wall_ms": round(wall_ms, 2),
        "serialization_factor": round(wall_ms / (simulated_io_s * 1000.0), 2),
    }


def run_internal_benchmarks(tmp_dir: Path) -> dict[str, Any]:
    return {
        "emit_page_scaling": _bench_emit_page_scaling(),
        "metadata_cache_sqlite": _bench_metadata_cache(tmp_dir),
        "redact_and_validate": _bench_redact_and_validate(),
        "read_lock_contention": _bench_read_lock_contention(),
    }
