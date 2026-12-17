"""Benchmark 2: Upfront MCP schema/instructions token overhead & per-tool response token efficiency."""

from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

import anyio
import httpx
import respx
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

from benchmarks.metrics import SyntheticWorkspace, estimate_json_tokens, estimate_tokens
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.config import Config, WorkspaceSelection, save_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.metadata import MetadataCache
from slack_mcp.pages import wire_size
import slack_mcp.policy as policy_mod
from slack_mcp.reader import MAX_RESPONSE, ReaderService
from slack_mcp.server import create_server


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


def _analyze_message_field_breakdown(response: dict[str, Any]) -> dict[str, Any]:
    """Break down exactly where tokens/bytes go in a message collection response."""
    total_stats = estimate_json_tokens(response)
    envelope = {k: v for k, v in response.items() if k != "items"}
    envelope_stats = estimate_json_tokens(envelope)
    items = response.get("items", [])

    field_buckets = {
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
                    "user",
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


def _install_mock_routes(mock: respx.MockRouter, ws: SyntheticWorkspace) -> None:
    mock.post("https://slack.com/api/auth.test").mock(
        return_value=httpx.Response(
            200, json={"ok": True, "team_id": ws.workspace_id, "user_id": ws.me_user_id}
        )
    )
    mock.post("https://slack.com/api/users.list").mock(
        return_value=httpx.Response(
            200,
            json={
                "ok": True,
                "members": ws.users[:100],
                "response_metadata": {"next_cursor": ""},
            },
        )
    )
    mock.post("https://slack.com/api/users.info").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "ok": True,
                "user": ws.users_by_id[
                    dict(x.split("=", 1) for x in req.content.decode().split("&"))[
                        "user"
                    ]
                ],
            },
        )
    )

    def _conv_list(req: httpx.Request) -> httpx.Response:
        params = dict(x.split("=", 1) for x in req.content.decode().split("&"))
        types = params.get("types", "")
        if types == "im":
            rows = ws.dms[:20]
        else:
            rows = ws.channels[:50]
        return httpx.Response(
            200,
            json={
                "ok": True,
                "channels": rows,
                "response_metadata": {"next_cursor": ""},
            },
        )

    mock.post("https://slack.com/api/conversations.list").mock(side_effect=_conv_list)
    mock.post("https://slack.com/api/conversations.info").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "ok": True,
                "channel": next(
                    (
                        c
                        for c in ws.channels + ws.dms
                        if c["id"]
                        == dict(
                            x.split("=", 1) for x in req.content.decode().split("&")
                        )["channel"]
                    ),
                    ws.channels[0],
                ),
            },
        )
    )
    mock.post("https://slack.com/api/conversations.history").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "ok": True,
                "messages": ws.messages_by_channel[
                    dict(x.split("=", 1) for x in req.content.decode().split("&"))[
                        "channel"
                    ]
                ][
                    : int(
                        dict(
                            x.split("=", 1) for x in req.content.decode().split("&")
                        ).get("limit", "50")
                    )
                ],
                "has_more": False,
            },
        )
    )
    mock.post("https://slack.com/api/conversations.replies").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "ok": True,
                "messages": ws.threads_by_key[
                    (
                        dict(x.split("=", 1) for x in req.content.decode().split("&"))[
                            "channel"
                        ],
                        dict(x.split("=", 1) for x in req.content.decode().split("&"))[
                            "ts"
                        ],
                    )
                ],
                "response_metadata": {"next_cursor": ""},
            },
        )
    )
    mock.post("https://slack.com/api/search.messages").mock(
        side_effect=lambda req: httpx.Response(
            200,
            json={
                "ok": True,
                "query": "deployment outage",
                "messages": {
                    "total": 25,
                    "paging": {"pages": 1, "page": 1},
                    "matches": [
                        {**m, "channel": {"id": "C00000001"}}
                        for m in ws.messages_by_channel["C00000001"][:25]
                    ],
                },
            },
        )
    )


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
        with respx.mock(assert_all_called=False) as mock:
            _install_mock_routes(mock, ws_rich)
            # Pre-populate warm cache for find_conversation / list_recent_conversations
            samples_to_call: list[tuple[str, Any]] = [
                ("list_workspaces", lambda: reader_rich.list_workspaces()),
                ("reader_status", lambda: reader_rich.status()),
                ("get_user_info", lambda: reader_rich.get_user_info("U00000001")),
                ("list_users(50)", lambda: reader_rich.list_users(limit=50)),
                (
                    "find_users('Alex')",
                    lambda: reader_rich.find_users("Alex", limit=50),
                ),
                ("list_channels(40)", lambda: reader_rich.list_channels(limit=50)),
                ("get_channel_info", lambda: reader_rich.get_channel_info("C00000001")),
                (
                    "resolve_existing_conversations",
                    lambda: reader_rich.resolve_existing_conversations("U00000001"),
                ),
                (
                    "get_channel_history(10, rich)",
                    lambda: reader_rich.get_channel_history("C00000001", limit=10),
                ),
                (
                    "get_channel_history(50, rich)",
                    lambda: reader_rich.get_channel_history("C00000001", limit=50),
                ),
                (
                    "get_channel_history(100, rich)",
                    lambda: reader_rich.get_channel_history("C00000001", limit=100),
                ),
                (
                    "get_thread(7 msgs, rich)",
                    lambda: reader_rich.get_thread(
                        "C00000001", ws_rich.messages_by_channel["C00000001"][0]["ts"]
                    ),
                ),
                (
                    "search_messages(25, rich)",
                    lambda: reader_rich.search_messages("deployment outage", limit=25),
                ),
            ]
            for label, fn in samples_to_call:
                resp = fn()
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

            # Warm contact tools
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

            rich_50 = reader_rich.get_channel_history("C00000001", limit=50)
            rich_100 = reader_rich.get_channel_history("C00000001", limit=100)
            rich_breakdown_50 = _analyze_message_field_breakdown(rich_50)
            rich_breakdown_100 = _analyze_message_field_breakdown(rich_100)

        reader_plain = _make_reader(tmp_dir / "plain", ws_plain)
        with respx.mock(assert_all_called=False) as mock:
            _install_mock_routes(mock, ws_plain)
            plain_50 = reader_plain.get_channel_history("C00000001", limit=50)
            plain_breakdown_50 = _analyze_message_field_breakdown(plain_50)

        blocks_multiplier = round(
            rich_breakdown_50["total_est_tokens"]
            / max(1, plain_breakdown_50["total_est_tokens"]),
            2,
        )
    finally:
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
