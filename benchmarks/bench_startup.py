"""Benchmark 1: Spin-up, import, server creation, disk footprint, and end-to-end stdio lifecycle latency."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
import time
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from benchmarks.metrics import summarize_samples
from slack_mcp.installation import install
from slack_mcp.server import create_server


def _bench_cold_import(module: str, runs: int = 5) -> dict[str, float]:
    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        subprocess.run(
            [sys.executable, "-c", f"import {module}"],
            capture_output=True,
            check=True,
        )
        samples.append((time.perf_counter() - t0) * 1000.0)
    return summarize_samples(samples)


def _bench_create_server(runs: int = 20) -> dict[str, float]:
    create_server()
    samples: list[float] = []
    for _ in range(runs):
        t0 = time.perf_counter()
        create_server()
        samples.append((time.perf_counter() - t0) * 1000.0)
    return summarize_samples(samples)


def _measure_child_rss_mb(command: list[str]) -> float | None:
    try:
        proc = subprocess.run(
            ["/usr/bin/time", "-l", *command],
            capture_output=True,
            text=True,
            timeout=20,
        )
        for line in proc.stderr.splitlines():
            if "maximum resident set size" in line:
                rss_bytes = int(line.strip().split()[0])
                return round(rss_bytes / (1024 * 1024), 2)
    except Exception:
        return None
    return None


def _measure_installed_runtime_kb() -> float:
    with tempfile.TemporaryDirectory(prefix="slack-mcp-size-") as td:
        support = Path(td) / "support"
        launcher = Path(td) / "bin" / "local-slack-mcp"
        install(support=support, launcher=launcher)
        total = sum(
            p.stat().st_size for p in (support / "runtime").rglob("*") if p.is_file()
        )
        return round(total / 1024.0, 1)


async def _stdio_roundtrip_once(command: str, args: list[str]) -> dict[str, float]:
    params = StdioServerParameters(command=command, args=args)
    t_start = time.perf_counter()
    async with stdio_client(params) as (read, write):
        t_spawned = time.perf_counter()
        async with ClientSession(read, write) as session:
            await session.initialize()
            t_init = time.perf_counter()

            tools = await session.list_tools()
            t_list = time.perf_counter()

            status_tool = (
                "slack_status"
                if any(t.name == "slack_status" for t in tools.tools)
                else "reader_status"
            )
            res1 = await session.call_tool(status_tool, {})
            assert res1.isError is False
            t_status = time.perf_counter()

            ws_tool = (
                "slack_status"
                if any(t.name == "slack_status" for t in tools.tools)
                else "list_workspaces"
            )
            res2 = await session.call_tool(ws_tool, {})
            assert res2.isError is False
            t_ws = time.perf_counter()

    t_closed = time.perf_counter()
    return {
        "spawn_ms": (t_spawned - t_start) * 1000.0,
        "initialize_ms": (t_init - t_spawned) * 1000.0,
        "spawn_to_initialized_ms": (t_init - t_start) * 1000.0,
        "list_tools_ms": (t_list - t_init) * 1000.0,
        "first_call_reader_status_ms": (t_status - t_list) * 1000.0,
        "second_call_list_workspaces_ms": (t_ws - t_status) * 1000.0,
        "time_to_first_tool_result_ms": (t_status - t_start) * 1000.0,
        "teardown_ms": (t_closed - t_ws) * 1000.0,
    }


def _bench_stdio_target(command: str, args: list[str], runs: int = 5) -> dict[str, Any]:
    raw_runs: list[dict[str, float]] = []
    for _ in range(runs):
        raw_runs.append(anyio.run(_stdio_roundtrip_once, command, args))
    keys = list(raw_runs[0].keys())
    return {
        "runs": runs,
        "metrics_ms": {k: summarize_samples([r[k] for r in raw_runs]) for k in keys},
    }


def run_startup_benchmarks() -> dict[str, Any]:
    venv_cli = str(Path(sys.executable).parent / "local-slack-mcp")
    installed_cli = Path.home() / ".local/bin/local-slack-mcp"

    imports = {
        "python_noop": _bench_cold_import("sys", runs=5),
        "slack_mcp.policy": _bench_cold_import("slack_mcp.policy", runs=5),
        "slack_mcp.reader": _bench_cold_import("slack_mcp.reader", runs=5),
        "slack_mcp.mcp_stdio": _bench_cold_import("slack_mcp.mcp_stdio", runs=5),
        "slack_mcp.server": _bench_cold_import("slack_mcp.server", runs=5),
        "slack_mcp.cli": _bench_cold_import("slack_mcp.cli", runs=5),
    }
    create_srv = _bench_create_server(runs=20)
    dev_stdio = _bench_stdio_target(venv_cli, ["--stdio"], runs=5)
    dev_rss_mb = _measure_child_rss_mb(
        [
            sys.executable,
            "-c",
            "from slack_mcp.server import create_server; create_server()",
        ]
    )
    runtime_kb = _measure_installed_runtime_kb()

    cli_status_samples: list[float] = []
    for _ in range(5):
        t0 = time.perf_counter()
        proc = subprocess.run([venv_cli, "status"], capture_output=True, check=True)
        json.loads(proc.stdout)
        cli_status_samples.append((time.perf_counter() - t0) * 1000.0)

    result: dict[str, Any] = {
        "cold_imports_ms": imports,
        "create_server_in_process_ms": create_srv,
        "cli_status_subprocess_ms": summarize_samples(cli_status_samples),
        "dev_venv_stdio": dev_stdio,
        "server_peak_rss_mb": dev_rss_mb,
        "installed_runtime_kb": runtime_kb,
    }

    if installed_cli.is_file():
        result["installed_runtime_stdio"] = _bench_stdio_target(
            str(installed_cli), ["--stdio"], runs=5
        )
    return result
