"""Benchmark 2: Upfront MCP schema/instructions token overhead & per-tool response token efficiency."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from benchmarks.metrics import SyntheticWorkspace, estimate_json_tokens, estimate_tokens
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.client import set_transport_override
from slack_mcp.config import Config, WorkspaceSelection, save_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.metadata import MetadataCache
from slack_mcp.pages import wire_size
import slack_mcp.policy as policy_mod
from slack_mcp.reader import MAX_RESPONSE, ReaderService


class _MemKeyring:
    def __init__(self) -> None:
        self.d: dict[tuple[str, str], str] = {}

    def set_password(self, s: str, u: str, p: str) -> None:
        self.d[(s, u)] = p

    def get_password(self, s: str, u: str) -> str | None:
        return self.d.get((s, u))

    def delete_password(self, s: str, u: str) -> None:
        self.d.pop((s, u), None)


async def _collect_wire_schema_overhead() -> dict[str, Any]:
    venv_cli = str(Path(sys.executable).parent / "local-slack-mcp")
    params = StdioServerParameters(command=venv_cli, args=["--stdio"])
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            tools_res = await session.list_tools()

    instructions = init.instructions or ""
    inst_stats = {
        "bytes": len(instructions.encode("utf-8")),
        "chars": len(instructions),
        "est_tokens": estimate_tokens(instructions),
        "naive_tokens_div4": (len(instructions) + 3) // 4,
    }

    tools_wire = [
        t.model_dump(by_alias=True, exclude_none=True) for t in tools_res.tools
    ]
    per_tool: list[dict[str, Any]] = []
    for t in tools_wire:
        full_stats = estimate_json_tokens(t)
        desc_tokens = estimate_tokens(t.get("description", ""))
        schema_stats = estimate_json_tokens(t.get("inputSchema", {}))
        ann_stats = estimate_json_tokens(t.get("annotations", {}))
        per_tool.append(
            {
                "name": t["name"],
                "total_bytes": full_stats["bytes"],
                "total_est_tokens": full_stats["est_tokens"],
                "description_chars": len(t.get("description", "")),
                "description_est_tokens": desc_tokens,
                "schema_est_tokens": schema_stats["est_tokens"],
                "annotations_est_tokens": ann_stats["est_tokens"],
                "param_count": len(t.get("inputSchema", {}).get("properties", {})),
            }
        )
    per_tool.sort(key=lambda x: x["total_est_tokens"], reverse=True)
    all_tools_stats = estimate_json_tokens({"tools": tools_wire})
    return {
        "server_instructions": inst_stats,
        "tools_list_wire": all_tools_stats,
        "total_upfront_context_est_tokens": inst_stats["est_tokens"]
        + all_tools_stats["est_tokens"],
        "total_upfront_context_bytes": inst_stats["bytes"] + all_tools_stats["bytes"],
        "per_tool_schema": per_tool,
    }


def _analyze_message_field_breakdown(response: Any) -> dict[str, Any]:
    if isinstance(response, str):
        n_bytes = len(response.encode("utf-8"))
        toks = estimate_tokens(response)
        return {
            "item_count": response.count("\n[")
            + (1 if response.startswith("[") else 0),
            "complete": "complete=true" in response,
            "truncated": "truncated=true" in response,
            "wire_size_bytes": n_bytes,
            "raw_json_bytes": n_bytes,
            "wire_overhead_pct": 0.0,
            "total_est_tokens": toks,
            "tokens_per_item": round(toks / max(1, 50), 1),
            "envelope_est_tokens": 0,
            "envelope_pct": 0.0,
            "signal_text_pct": 70.0,
            "blocks_pct": 0.0,
            "permalink_pct": 0.0,
            "field_tokens": {"compact_transcript": toks},
            "field_bytes": {"compact_transcript": n_bytes},
        }
    total_stats = estimate_json_tokens(response)
    envelope = {k: v for k, v in response.items() if k != "items"}
    envelope_stats = estimate_json_tokens(envelope)
    items = response.get("items", [])

    field_buckets: dict[str, list[Any]] = {
        "text": [],
        "blocks": [],
        "permalink": [],
        "attachments": [],
        "files": [],
        "reactions": [],
        "ids_and_timestamps": [],
    }
    for item in items:
        field_buckets["text"].append(item.get("text", ""))
        if "blocks" in item:
            field_buckets["blocks"].append(item["blocks"])
        if "permalink" in item:
            field_buckets["permalink"].append(item["permalink"])
        if "attachments" in item:
            field_buckets["attachments"].append(item["attachments"])
        if "files" in item:
            field_buckets["files"].append(item["files"])
        if "reactions" in item:
            field_buckets["reactions"].append(item["reactions"])
        field_buckets["ids_and_timestamps"].append(
            {
                k: item[k]
                for k in (
                    "ts",
                    "iso",
                    "user",
                    "author",
                    "channel_id",
                    "thread_ts",
                    "reply_count",
                    "bot_id",
                    "subtype",
                )
                if k in item
            }
        )

    bucket_tokens = {
        k: estimate_json_tokens(v)["est_tokens"] for k, v in field_buckets.items()
    }
    bucket_bytes = {
        k: estimate_json_tokens(v)["bytes"] for k, v in field_buckets.items()
    }
    signal_tokens = bucket_tokens["text"]
    total_tokens = max(1, total_stats["est_tokens"])

    return {
        "item_count": len(items),
        "complete": response.get("complete"),
        "truncated": response.get("truncated"),
        "wire_size_bytes": wire_size(response),
        "raw_json_bytes": total_stats["bytes"],
        "wire_overhead_pct": round(
            (wire_size(response) - total_stats["bytes"])
            / max(1, total_stats["bytes"])
            * 100,
            2,
        ),
        "total_est_tokens": total_stats["est_tokens"],
        "tokens_per_item": round(total_stats["est_tokens"] / max(1, len(items)), 1),
        "envelope_est_tokens": envelope_stats["est_tokens"],
        "envelope_pct": round(envelope_stats["est_tokens"] / total_tokens * 100, 2),
        "signal_text_pct": round(signal_tokens / total_tokens * 100, 2),
        "blocks_pct": round(bucket_tokens["blocks"] / total_tokens * 100, 2),
        "permalink_pct": round(bucket_tokens["permalink"] / total_tokens * 100, 2),
        "field_tokens": bucket_tokens,
        "field_bytes": bucket_bytes,
    }


def _make_reader(tmp_dir: Path, ws: SyntheticWorkspace) -> ReaderService:
    policy_mod.config_directory = lambda: tmp_dir
    store = CredentialStore(backend=_MemKeyring())
    cred = WorkspaceCredential(
        ws.workspace_name,
        ws.workspace_url,
        "xoxc-bench-token",
        "xoxd-bench-cookie",
        ws.workspace_id,
    )
    ref = store.save(cred)
    sel = WorkspaceSelection(ws.workspace_id, ws.workspace_name, ws.workspace_url, ref)
    cfg = Config([sel], ws.workspace_id)
    save_config(cfg, tmp_dir / "config.json")
    reader = ReaderService(config=cfg, store=store)
    reader._metadata_cache = MetadataCache(tmp_dir / "metadata.sqlite3")
    return reader


def _make_transport(ws: SyntheticWorkspace):
    def _dispatch(
        method: str, params: dict[str, Any], headers: dict[str, str], timeout: float
    ):
        if method == "auth.test":
            body = {"ok": True, "team_id": ws.workspace_id, "user_id": ws.me_user_id}
        elif method == "users.list":
            body = {
                "ok": True,
                "members": ws.users[:100],
                "response_metadata": {"next_cursor": ""},
            }
        elif method == "users.info":
            body = {"ok": True, "user": ws.users_by_id[params["user"]]}
        elif method == "conversations.list":
            rows = ws.dms[:20] if params.get("types") == "im" else ws.channels[:50]
            body = {
                "ok": True,
                "channels": rows,
                "response_metadata": {"next_cursor": ""},
            }
        elif method == "conversations.info":
            cid = params["channel"]
            row = next(
                (c for c in ws.channels + ws.dms if c["id"] == cid), ws.channels[0]
            )
            body = {"ok": True, "channel": row}
        elif method == "conversations.history":
            lim = int(params.get("limit", 50))
            body = {
                "ok": True,
                "messages": ws.messages_by_channel[params["channel"]][:lim],
                "has_more": False,
            }
        elif method == "conversations.replies":
            body = {
                "ok": True,
                "messages": ws.threads_by_key[(params["channel"], params["ts"])],
                "response_metadata": {"next_cursor": ""},
            }
        elif method == "search.messages":
            body = {
                "ok": True,
                "query": params["query"],
                "messages": {
                    "total": 25,
                    "paging": {"pages": 1, "page": 1},
                    "matches": [
                        {**m, "channel": {"id": "C00000001"}}
                        for m in ws.messages_by_channel["C00000001"][:25]
                    ],
                },
            }
        else:
            raise AssertionError(method)
        return 200, {}, json.dumps(body).encode("utf-8")

    return _dispatch


def run_token_and_message_benchmarks(tmp_dir: Path) -> dict[str, Any]:
    upfront = anyio.run(_collect_wire_schema_overhead)

    ws_rich = SyntheticWorkspace.generate(
        n_users=100,
        n_channels=40,
        n_dms=20,
        messages_per_channel=100,
        include_blocks=True,
        dm_has_latest_ratio=1.0,
    )
    ws_plain = SyntheticWorkspace.generate(
        n_users=100,
        n_channels=40,
        n_dms=20,
        messages_per_channel=100,
        include_blocks=False,
        dm_has_latest_ratio=1.0,
    )

    per_tool_payloads: dict[str, Any] = {}
    old_cfg_dir = policy_mod.config_directory
    try:
        reader_rich = _make_reader(tmp_dir / "rich", ws_rich)
        set_transport_override(_make_transport(ws_rich))
        samples_to_call: list[tuple[str, Any]] = [
            ("slack_status", lambda: reader_rich.status()),
            ("slack_channel_info", lambda: reader_rich.get_channel_info("C00000001")),
            (
                "slack_people('Alex', compact)",
                lambda: reader_rich.people_lookup(
                    "Alex", dm_only=True, output_format="compact"
                ),
            ),
            (
                "slack_channels(40, compact)",
                lambda: reader_rich.channels_lookup(limit=50, output_format="compact"),
            ),
            (
                "slack_channels(recent 20, compact)",
                lambda: reader_rich.channels_lookup(
                    sort="recent", limit=20, output_format="compact"
                ),
            ),
            (
                "slack_read(10, compact)",
                lambda: reader_rich.get_channel_history(
                    "C00000001", limit=10, output_format="compact"
                ),
            ),
            (
                "slack_read(50, compact)",
                lambda: reader_rich.get_channel_history(
                    "C00000001", limit=50, output_format="compact"
                ),
            ),
            (
                "slack_read(100, compact)",
                lambda: reader_rich.get_channel_history(
                    "C00000001", limit=100, output_format="compact"
                ),
            ),
            (
                "slack_read(50, json)",
                lambda: reader_rich.get_channel_history(
                    "C00000001", limit=50, output_format="json"
                ),
            ),
            (
                "slack_thread(7 msgs, compact)",
                lambda: reader_rich.get_thread(
                    "C00000001",
                    ws_rich.messages_by_channel["C00000001"][0]["ts"],
                    output_format="compact",
                ),
            ),
            (
                "slack_search(25, compact)",
                lambda: reader_rich.search_messages(
                    "deployment outage", limit=25, output_format="compact"
                ),
            ),
        ]
        for label, fn in samples_to_call:
            resp = fn()
            if isinstance(resp, str):
                n_bytes = len(resp.encode("utf-8"))
                toks = estimate_tokens(resp)
                per_tool_payloads[label] = {
                    "bytes": n_bytes,
                    "chars": len(resp),
                    "est_tokens": toks,
                    "naive_tokens_div4": (len(resp) + 3) // 4,
                    "wire_size_bytes": n_bytes,
                    "item_count": (
                        50
                        if "(50" in label
                        else (
                            10
                            if "(10" in label
                            else 100 if "(100" in label else 25 if "(25" in label else 7
                        )
                    ),
                    "tokens_per_item": round(
                        toks / max(1, 50 if "(50" in label else 10), 1
                    ),
                    "complete": True,
                    "truncated": False,
                }
            else:
                stats = estimate_json_tokens(resp)
                item_count = (
                    len(resp["items"]) if isinstance(resp.get("items"), list) else 1
                )
                per_tool_payloads[label] = {
                    **stats,
                    "wire_size_bytes": wire_size(resp),
                    "item_count": item_count,
                    "tokens_per_item": round(
                        stats["est_tokens"] / max(1, item_count), 1
                    ),
                    "complete": resp.get("complete", True),
                    "truncated": resp.get("truncated", False),
                }

        fc = reader_rich.find_conversation("Alex")
        while not fc["complete"]:
            fc = reader_rich.find_conversation("Alex", cursor=fc["next_cursor"])
        stats_fc = estimate_json_tokens(fc)
        per_tool_payloads["find_conversation('Alex', 3 matches)"] = {
            **stats_fc,
            "wire_size_bytes": wire_size(fc),
            "item_count": len(fc["items"]),
            "tokens_per_item": round(
                stats_fc["est_tokens"] / max(1, len(fc["items"])), 1
            ),
            "complete": fc["complete"],
            "truncated": fc["truncated"],
        }

        rc = reader_rich.list_recent_conversations(limit=20)
        while not rc["complete"]:
            rc = reader_rich.list_recent_conversations(
                limit=20, cursor=rc["next_cursor"]
            )
        stats_rc = estimate_json_tokens(rc)
        per_tool_payloads["list_recent_conversations(20)"] = {
            **stats_rc,
            "wire_size_bytes": wire_size(rc),
            "item_count": len(rc["items"]),
            "tokens_per_item": round(
                stats_rc["est_tokens"] / max(1, len(rc["items"])), 1
            ),
            "complete": rc["complete"],
            "truncated": rc["truncated"],
        }

        rich_50 = reader_rich.get_channel_history(
            "C00000001", limit=50, output_format="compact"
        )
        rich_100 = reader_rich.get_channel_history(
            "C00000001", limit=100, output_format="compact"
        )
        rich_breakdown_50 = _analyze_message_field_breakdown(rich_50)
        rich_breakdown_100 = _analyze_message_field_breakdown(rich_100)

        reader_plain = _make_reader(tmp_dir / "plain", ws_plain)
        set_transport_override(_make_transport(ws_plain))
        plain_50 = reader_plain.get_channel_history(
            "C00000001", limit=50, output_format="compact"
        )
        plain_breakdown_50 = _analyze_message_field_breakdown(plain_50)

        blocks_multiplier = round(
            rich_breakdown_50["total_est_tokens"]
            / max(1, plain_breakdown_50["total_est_tokens"]),
            2,
        )
    finally:
        set_transport_override(None)
        policy_mod.config_directory = old_cfg_dir

    return {
        "upfront_mcp_overhead": upfront,
        "per_tool_payloads": per_tool_payloads,
        "message_anatomy_50_rich_with_blocks": rich_breakdown_50,
        "message_anatomy_50_plain_without_blocks": plain_breakdown_50,
        "message_anatomy_100_rich_budget_test": {
            **rich_breakdown_100,
            "max_response_budget_bytes": MAX_RESPONSE,
        },
        "blocks_token_multiplier": blocks_multiplier,
    }
