"""Benchmark 3: HTTP request efficiency, budget pressure, ContactScan scaling, and E2E agent workflows."""

from __future__ import annotations

import json
import threading
import time
from collections import Counter
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from benchmarks.metrics import SyntheticWorkspace, estimate_json_tokens, estimate_tokens
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.client import set_transport_override
from slack_mcp.config import Config, WorkspaceSelection, save_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.metadata import MetadataCache
import slack_mcp.policy as policy_mod
from slack_mcp.reader import ReaderService

RTT_FAST_MS = 100.0
RTT_REALISTIC_MS = 200.0
LLM_TURN_MS = 1500.0


class _MemKeyring:
    def __init__(self) -> None:
        self.d: dict[tuple[str, str], str] = {}

    def set_password(self, s: str, u: str, p: str) -> None:
        self.d[(s, u)] = p

    def get_password(self, s: str, u: str) -> str | None:
        return self.d.get((s, u))

    def delete_password(self, s: str, u: str) -> None:
        self.d.pop((s, u), None)


def _resp_tokens(obj: Any) -> int:
    if isinstance(obj, str):
        return estimate_tokens(obj)
    return estimate_json_tokens(obj)["est_tokens"]


def _setup_workspace_env(base_dir: Path, ws: SyntheticWorkspace):
    policy_mod.config_directory = lambda: base_dir
    store = CredentialStore(backend=_MemKeyring())
    cred = WorkspaceCredential(
        ws.workspace_name,
        ws.workspace_url,
        "xoxc-wf-token",
        "xoxd-wf-cookie",
        ws.workspace_id,
    )
    ref = store.save(cred)
    sel = WorkspaceSelection(ws.workspace_id, ws.workspace_name, ws.workspace_url, ref)
    cfg = Config([sel], ws.workspace_id)
    save_config(cfg, base_dir / "config.json")
    reader = ReaderService(config=cfg, store=store)
    reader._metadata_cache = MetadataCache(base_dir / "metadata.sqlite3")
    counts: Counter = Counter()
    lock = threading.Lock()

    def _dispatch(
        method: str, params: dict[str, Any], headers: dict[str, str], timeout: float
    ):
        with lock:
            counts[method] += 1
        if method == "auth.test":
            body = {"ok": True, "team_id": ws.workspace_id, "user_id": ws.me_user_id}
        elif method == "users.list":
            lim = int(params.get("limit", 100))
            offset = int(params["cursor"]) if params.get("cursor") else 0
            chunk = ws.users[offset : offset + lim]
            nxt = str(offset + lim) if offset + lim < len(ws.users) else ""
            body = {
                "ok": True,
                "members": chunk,
                "response_metadata": {"next_cursor": nxt},
            }
        elif method == "users.info":
            body = {"ok": True, "user": ws.users_by_id[params["user"]]}
        elif method == "conversations.list":
            types = params.get("types", "")
            lim = int(params.get("limit", 100))
            offset = int(params["cursor"]) if params.get("cursor") else 0
            source = ws.dms if types == "im" else ws.channels
            chunk = source[offset : offset + lim]
            nxt = str(offset + lim) if offset + lim < len(source) else ""
            body = {
                "ok": True,
                "channels": chunk,
                "response_metadata": {"next_cursor": nxt},
            }
        elif method == "conversations.info":
            cid = params["channel"]
            row = next(
                (c for c in ws.channels + ws.dms if c["id"] == cid), ws.channels[0]
            )
            body = {"ok": True, "channel": row}
        elif method == "conversations.history":
            cid = params["channel"]
            lim = int(params.get("limit", 50))
            msgs = ws.messages_by_channel.get(cid, [])
            body = {"ok": True, "messages": msgs[:lim], "has_more": False}
        elif method == "conversations.replies":
            msgs = ws.threads_by_key.get((params["channel"], params["ts"]), [])
            body = {
                "ok": True,
                "messages": msgs,
                "response_metadata": {"next_cursor": ""},
            }
        elif method == "search.messages":
            matches = [
                {**m, "channel": {"id": "C00000001"}}
                for m in ws.messages_by_channel["C00000001"][:12]
            ]
            body = {
                "ok": True,
                "query": params["query"],
                "messages": {
                    "total": len(matches),
                    "paging": {"pages": 1, "page": 1},
                    "matches": matches,
                },
            }
        else:
            raise AssertionError(method)
        return 200, {}, json.dumps(body).encode("utf-8")

    @contextmanager
    def _mock_ctx():
        set_transport_override(_dispatch)
        try:
            yield
        finally:
            set_transport_override(None)

    return reader, _mock_ctx, counts


def _project_times(
    cpu_ms: float, http_calls: int, mcp_turns: int, concurrency: float = 1.0
) -> dict[str, float]:
    eff_http = http_calls / max(1.0, concurrency)
    return {
        "local_cpu_ms": round(cpu_ms, 2),
        "projected_network_only_100ms_rtt_s": round(
            (cpu_ms + eff_http * RTT_FAST_MS) / 1000.0, 2
        ),
        "projected_network_only_200ms_rtt_s": round(
            (cpu_ms + eff_http * RTT_REALISTIC_MS) / 1000.0, 2
        ),
        "projected_e2e_with_agent_turns_s": round(
            (cpu_ms + eff_http * RTT_REALISTIC_MS + mcp_turns * LLM_TURN_MS) / 1000.0, 2
        ),
    }


def _bench_contact_scan_scaling(tmp_dir: Path) -> list[dict[str, Any]]:
    rows: list[dict[str, Any]] = []
    for n_dms in (10, 25, 50, 100):
        ws = SyntheticWorkspace.generate(
            n_users=max(120, n_dms),
            n_channels=10,
            n_dms=n_dms,
            messages_per_channel=10,
            dm_has_latest_ratio=0.0,
        )
        reader, mock_ctx, counts = _setup_workspace_env(
            tmp_dir / f"scan_find_{n_dms}", ws
        )
        with mock_ctx():
            t0 = time.perf_counter()
            turns = 0
            total_tokens = 0
            cursor = ""
            while True:
                turns += 1
                res = reader.find_conversation("Alex Chen", cursor=cursor)
                total_tokens += _resp_tokens(res)
                if res["complete"]:
                    break
                cursor = res["next_cursor"]
            cpu_ms = (time.perf_counter() - t0) * 1000.0
            total_http = sum(counts.values())
            rows.append(
                {
                    "scenario": "find_conversation (cold)",
                    "n_dms": n_dms,
                    "mcp_turns": turns,
                    "http_total": total_http,
                    "auth_test_pct": round(
                        counts["auth.test"] / max(1, total_http) * 100, 1
                    ),
                    "http_by_method": dict(counts),
                    "total_response_est_tokens": total_tokens,
                    **_project_times(cpu_ms, total_http, turns),
                }
            )

            counts.clear()
            t0 = time.perf_counter()
            res_w = reader.find_conversation("Alex Rivera")
            cpu_w = (time.perf_counter() - t0) * 1000.0
            http_w = sum(counts.values())
            rows.append(
                {
                    "scenario": "find_conversation (warm)",
                    "n_dms": n_dms,
                    "mcp_turns": 1,
                    "http_total": http_w,
                    "auth_test_pct": round(
                        counts["auth.test"] / max(1, http_w) * 100, 1
                    ),
                    "http_by_method": dict(counts),
                    "total_response_est_tokens": _resp_tokens(res_w),
                    **_project_times(cpu_w, http_w, 1),
                }
            )

            counts.clear()
            t0 = time.perf_counter()
            turns = 0
            total_tokens = 0
            cursor = ""
            while True:
                turns += 1
                res = reader.list_recent_conversations(limit=20, cursor=cursor)
                total_tokens += _resp_tokens(res)
                if res["complete"] or turns >= 40:
                    break
                cursor = res["next_cursor"]
            cpu_ms = (time.perf_counter() - t0) * 1000.0
            total_http = sum(counts.values())
            rows.append(
                {
                    "scenario": "list_recent_conversations (warm profiles, no latest -> info+history fallback)",
                    "n_dms": n_dms,
                    "mcp_turns": turns,
                    "http_total": total_http,
                    "auth_test_pct": round(
                        counts["auth.test"] / max(1, total_http) * 100, 1
                    ),
                    "http_by_method": dict(counts),
                    "total_response_est_tokens": total_tokens,
                    **_project_times(cpu_ms, total_http, turns),
                }
            )

        ws_lat = SyntheticWorkspace.generate(
            n_users=max(120, n_dms),
            n_channels=10,
            n_dms=n_dms,
            messages_per_channel=10,
            dm_has_latest_ratio=1.0,
        )
        reader2, mock_ctx2, counts2 = _setup_workspace_env(
            tmp_dir / f"scan_recent_lat_{n_dms}", ws_lat
        )
        with mock_ctx2():
            t0 = time.perf_counter()
            turns = 0
            total_tokens = 0
            cursor = ""
            while True:
                turns += 1
                res = reader2.list_recent_conversations(limit=20, cursor=cursor)
                total_tokens += _resp_tokens(res)
                if res["complete"]:
                    break
                cursor = res["next_cursor"]
            cpu_ms = (time.perf_counter() - t0) * 1000.0
            total_http = sum(counts2.values())
            rows.append(
                {
                    "scenario": "list_recent_conversations (cold, Slack provides latest)",
                    "n_dms": n_dms,
                    "mcp_turns": turns,
                    "http_total": total_http,
                    "auth_test_pct": round(
                        counts2["auth.test"] / max(1, total_http) * 100, 1
                    ),
                    "http_by_method": dict(counts2),
                    "total_response_est_tokens": total_tokens,
                    **_project_times(cpu_ms, total_http, turns),
                }
            )
    return rows


def _bench_end_to_end_workflows(tmp_dir: Path) -> list[dict[str, Any]]:
    ws = SyntheticWorkspace.generate(
        n_users=200,
        n_channels=40,
        n_dms=50,
        messages_per_channel=60,
        include_blocks=True,
        dm_has_latest_ratio=0.3,
    )
    workflows: list[dict[str, Any]] = []

    def _record(name: str, description: str, fn, dir_name: str) -> None:
        reader, mock_ctx, counts = _setup_workspace_env(tmp_dir / dir_name, ws)
        with mock_ctx():
            t0 = time.perf_counter()
            turns, tokens, notes = fn(reader)
            cpu_ms = (time.perf_counter() - t0) * 1000.0
            total_http = sum(counts.values())
            workflows.append(
                {
                    "workflow": name,
                    "description": description,
                    "mcp_tool_calls": turns,
                    "http_total": total_http,
                    "auth_test_calls": counts["auth.test"],
                    "auth_test_pct": round(
                        counts["auth.test"] / max(1, total_http) * 100, 1
                    ),
                    "http_by_method": dict(counts),
                    "total_response_est_tokens": tokens,
                    "notes": notes,
                    **_project_times(cpu_ms, total_http, turns),
                }
            )

    def wf1_cold(reader: ReaderService):
        turns, tokens = 0, 0
        cursor = ""
        while True:
            turns += 1
            res = reader.find_conversation("Alex Chen", cursor=cursor)
            tokens += _resp_tokens(res)
            if res["complete"]:
                dm_id = res["items"][0]["conversation_id"]
                break
            cursor = res["next_cursor"]
        turns += 1
        hist = reader.get_channel_history(dm_id, limit=20)
        tokens += _resp_tokens(hist)
        for m in hist["items"]:
            if m.get("reply_count", 0) > 0:
                turns += 1
                th = reader.get_thread(dm_id, m["ts"])
                tokens += _resp_tokens(th)
        return (
            turns,
            tokens,
            "50 DMs cold cache -> find_conversation + history + 1 thread",
        )

    _record(
        "WF1_dm_lookup_cold",
        "Read recent DM with Alex Chen + thread (cold cache, 50 DMs)",
        wf1_cold,
        "wf1_cold",
    )

    warm_dir = tmp_dir / "wf1_warm"
    reader_warm, mock_warm, counts_warm = _setup_workspace_env(warm_dir, ws)
    with mock_warm():
        c = ""
        while True:
            r = reader_warm.find_conversation("Alex Chen", cursor=c)
            if r["complete"]:
                break
            c = r["next_cursor"]
        counts_warm.clear()

        t0 = time.perf_counter()
        turns, tokens = 0, 0
        turns += 1
        res = reader_warm.find_conversation("Alex Chen")
        tokens += _resp_tokens(res)
        dm_id = res["items"][0]["conversation_id"]
        turns += 1
        hist = reader_warm.get_channel_history(dm_id, limit=20)
        tokens += _resp_tokens(hist)
        for m in hist["items"]:
            if m.get("reply_count", 0) > 0:
                turns += 1
                th = reader_warm.get_thread(dm_id, m["ts"])
                tokens += _resp_tokens(th)
        cpu_ms = (time.perf_counter() - t0) * 1000.0
        total_http = sum(counts_warm.values())
        workflows.append(
            {
                "workflow": "WF1_dm_lookup_warm",
                "description": "Read recent DM with Alex Chen + thread (warm cache, 50 DMs)",
                "mcp_tool_calls": turns,
                "http_total": total_http,
                "auth_test_calls": counts_warm["auth.test"],
                "auth_test_pct": round(
                    counts_warm["auth.test"] / max(1, total_http) * 100, 1
                ),
                "http_by_method": dict(counts_warm),
                "total_response_est_tokens": tokens,
                "notes": "Warm SQLite contact cache -> find_conversation + history + 1 thread",
                **_project_times(cpu_ms, total_http, turns),
            }
        )

    def wf2_channel_summary(reader: ReaderService):
        turns, tokens = 0, 0
        turns += 1
        chans = reader.list_channels(limit=50)
        tokens += _resp_tokens(chans)
        cid = next(c["id"] for c in chans["items"] if c["name"] == "engineering")

        turns += 1
        hist = reader.get_channel_history(cid, limit=50)
        tokens += _resp_tokens(hist)

        unique_users: set[str] = set()
        threads_expanded = 0
        for m in hist["items"]:
            if m.get("user") and not m.get("author"):
                unique_users.add(m["user"])
            if m.get("reply_count", 0) > 0 and "replies" not in m:
                turns += 1
                threads_expanded += 1
                th = reader.get_thread(cid, m["ts"])
                tokens += _resp_tokens(th)
                for rm in th["items"]:
                    if rm.get("user") and not rm.get("author"):
                        unique_users.add(rm["user"])

        for uid in sorted(unique_users):
            turns += 1
            u = reader.get_user_info(uid)
            tokens += _resp_tokens(u)
        return (
            turns,
            tokens,
            f"1 list_channels + 1 history(50) + {threads_expanded} threads + {len(unique_users)} get_user_info lookups",
        )

    _record(
        "WF2_channel_summary_with_authors",
        "Summarize #engineering (50 msgs + threads + author resolution)",
        wf2_channel_summary,
        "wf2_chan",
    )

    def wf3_search(reader: ReaderService):
        turns, tokens = 0, 0
        turns += 1
        s = reader.search_messages("deployment outage", limit=12)
        tokens += _resp_tokens(s)

        channels_seen: set[str] = set()
        users_seen: set[str] = set()
        threads = 0
        for m in s["items"]:
            if not m.get("channel_name"):
                channels_seen.add(m["channel_id"])
            if m.get("user") and not m.get("author"):
                users_seen.add(m["user"])
            if m.get("reply_count", 0) > 0 and threads < 3 and "replies" not in m:
                turns += 1
                threads += 1
                th = reader.get_thread(m["channel_id"], m["ts"])
                tokens += _resp_tokens(th)
        for cid in sorted(channels_seen):
            turns += 1
            ci = reader.get_channel_info(cid)
            tokens += _resp_tokens(ci)
        for uid in sorted(list(users_seen)[:5]):
            turns += 1
            ui = reader.get_user_info(uid)
            tokens += _resp_tokens(ui)
        return (
            turns,
            tokens,
            f"search(12) + {threads} threads + {len(channels_seen)} channel_info + {min(5, len(users_seen))} user_info",
        )

    _record(
        "WF3_search_and_context",
        "Search 'deployment outage' + expand threads + resolve channel & authors",
        wf3_search,
        "wf3_search",
    )

    def wf4_recent(reader: ReaderService):
        turns, tokens = 0, 0
        cursor = ""
        while True:
            turns += 1
            res = reader.list_recent_conversations(limit=20, cursor=cursor)
            tokens += _resp_tokens(res)
            if res["complete"] or turns >= 40:
                break
            cursor = res["next_cursor"]
        return (
            turns,
            tokens,
            "50 DMs, cold cache, 30% latest metadata present / 70% fallback",
        )

    _record(
        "WF4_recent_dms_realistic",
        "List recent conversations across 50 DMs (cold, 30% latest metadata)",
        wf4_recent,
        "wf4_recent",
    )

    def wf5_directory_resolve(reader: ReaderService):
        turns, tokens = 0, 0
        turns += 1
        found = reader.find_users("Alex", limit=50)
        tokens += _resp_tokens(found)
        for u in found["items"]:
            turns += 1
            dm = reader.resolve_existing_conversations(u["id"])
            tokens += _resp_tokens(dm)
        return (
            turns,
            tokens,
            f"find_users('Alex') over 200 users -> {len(found['items'])} resolve_existing_conversations",
        )

    _record(
        "WF5_find_users_then_resolve_dm",
        "Find 'Alex' users via directory scan + resolve each DM",
        wf5_directory_resolve,
        "wf5_dir",
    )

    return workflows


def run_request_and_workflow_benchmarks(tmp_dir: Path) -> dict[str, Any]:
    old_cfg_dir = policy_mod.config_directory
    try:
        scaling = _bench_contact_scan_scaling(tmp_dir / "scaling")
        workflows = _bench_end_to_end_workflows(tmp_dir / "workflows")
    finally:
        policy_mod.config_directory = old_cfg_dir

    return {
        "assumptions": {
            "slack_rtt_fast_ms": RTT_FAST_MS,
            "slack_rtt_realistic_ms": RTT_REALISTIC_MS,
            "llm_turn_overhead_ms": LLM_TURN_MS,
            "request_budget_per_call": 10,
            "auth_test_per_call": 1,
            "effective_useful_requests_per_call": 9,
        },
        "contact_scan_scaling": scaling,
        "end_to_end_workflows": workflows,
    }
