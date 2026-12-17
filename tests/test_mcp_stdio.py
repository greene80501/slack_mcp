from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {
    "slack_status",
    "slack_channels",
    "slack_channel_info",
    "slack_people",
    "slack_read",
    "slack_thread",
    "slack_search",
}

MOCK_SERVER_SCRIPT = """
import json, sys
from pathlib import Path
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.client import set_transport_override
from slack_mcp.config import Config, WorkspaceSelection, save_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.metadata import MetadataCache
import slack_mcp.policy as policy_mod
from slack_mcp.reader import ReaderService
from slack_mcp.server import create_server

cfg_dir = Path(sys.argv[1])
policy_mod.config_directory = lambda: cfg_dir

class MemKeyring:
    def __init__(self): self.d = {}
    def set_password(self, s, u, p): self.d[(s, u)] = p
    def get_password(self, s, u): return self.d.get((s, u))
    def delete_password(self, s, u): self.d.pop((s, u), None)

TOKEN = "xoxc-stdio-secret-token"
COOKIE = "xoxd-stdio-secret-cookie"
WS_ID = "T12345ABC"

store = CredentialStore(backend=MemKeyring())
cred = WorkspaceCredential("Acme", "https://acme.slack.com/", TOKEN, COOKIE, WS_ID)
ref = store.save(cred)
ws = WorkspaceSelection(WS_ID, "Acme", "https://acme.slack.com/", ref)
cfg = Config([ws], WS_ID)
save_config(cfg, cfg_dir / "config.json")

reader = ReaderService(config=cfg, store=store)
reader._metadata_cache = MetadataCache(cfg_dir / "metadata.sqlite3")

def _dispatch(m, p, h, t):
    if m == "auth.test":
        body = {"ok": True, "team_id": WS_ID, "user_id": "U000ME"}
    elif m == "users.list":
        body = {
            "ok": True,
            "members": [
                {"id": "U001", "name": "alice", "real_name": f"Alice {TOKEN}", "profile": {"display_name": "Alice", "email": "alice@acme.com"}},
                {"id": "U000ME", "name": "wyatt", "real_name": "Wyatt Greene", "profile": {"display_name": "Wyatt"}},
            ],
            "response_metadata": {"next_cursor": ""},
        }
    elif m == "users.info":
        body = {"ok": True, "user": {"id": "U001", "name": "alice", "real_name": f"Alice {TOKEN}", "profile": {"display_name": "Alice"}}}
    elif m == "conversations.list":
        if p.get("types") == "im":
            ch = [{"id": "D001", "user": "U001", "is_im": True, "latest": {"ts": "1765900100.000100"}, "unread_count": 1}]
        else:
            ch = [{"id": "C001", "name": "general", "is_private": False, "num_members": 10}]
        body = {"ok": True, "channels": ch, "response_metadata": {"next_cursor": ""}}
    elif m == "conversations.info":
        body = {"ok": True, "channel": {"id": "C001", "name": "general", "is_private": False, "num_members": 10}}
    elif m == "conversations.history":
        body = {
            "ok": True,
            "messages": [{"ts": "1765900100.000100", "user": "U001", "text": f"hello <@U000ME> {COOKIE}", "thread_ts": "1765900100.000100", "reply_count": 1}],
            "has_more": False,
        }
    elif m == "conversations.replies":
        body = {
            "ok": True,
            "messages": [
                {"ts": "1765900100.000100", "user": "U001", "text": "parent", "thread_ts": "1765900100.000100"},
                {"ts": "1765900105.000100", "user": "U000ME", "text": "reply to <@U001>", "thread_ts": "1765900100.000100"},
            ],
            "response_metadata": {"next_cursor": ""},
        }
    elif m == "search.messages":
        body = {
            "ok": True,
            "query": "hello",
            "messages": {
                "total": 1,
                "paging": {"pages": 1, "page": 1},
                "matches": [{"ts": "1765900100.000100", "user": "U001", "text": "hello world", "channel": {"id": "C001"}}],
            },
        }
    else:
        raise AssertionError(m)
    return 200, {}, json.dumps(body).encode("utf-8")

set_transport_override(_dispatch)
create_server(reader).run(transport="stdio")
"""


async def _run_stdio_suite(tmp_path: Path) -> None:
    cfg_dir = tmp_path / "cfg"
    params = StdioServerParameters(
        command=sys.executable,
        args=["-c", MOCK_SERVER_SCRIPT, str(cfg_dir)],
    )
    async with stdio_client(params) as (read, write):
        async with ClientSession(read, write) as session:
            init = await session.initialize()
            assert init.serverInfo.name == "local-slack-mcp"

            tools_resp = await session.list_tools()
            names = {t.name for t in tools_resp.tools}
            assert names == EXPECTED_TOOLS
            for tool in tools_resp.tools:
                assert tool.annotations is not None
                assert tool.annotations.readOnlyHint is True
                assert tool.annotations.destructiveHint is False
                assert tool.inputSchema.get("additionalProperties") is False
                # Every parameter must have a description!
                for pname, pschema in tool.inputSchema.get("properties", {}).items():
                    assert pschema.get(
                        "description"
                    ), f"Missing description on {tool.name}.{pname}"

            calls = [
                ("slack_status", {}),
                ("slack_channels", {"types": "public_channel,private_channel"}),
                ("slack_channels", {"sort": "recent"}),
                ("slack_channel_info", {"channel": "#general"}),
                ("slack_people", {"query": "Alice", "dm_only": True}),
                (
                    "slack_people",
                    {"query": "Alice", "dm_only": False, "format": "json"},
                ),
                ("slack_read", {"channel": "#general", "include_threads": True}),
                ("slack_read", {"channel": "C001", "format": "json"}),
                (
                    "slack_thread",
                    {"channel": "#general", "thread_ts": "1765900100.000100"},
                ),
                ("slack_search", {"query": "hello", "include_threads": True}),
            ]
            for name, args in calls:
                res = await session.call_tool(name, args)
                assert res.isError is False, f"{name} failed: {res.content}"
                raw = res.content[0].text
                assert "xoxc-stdio-secret-token" not in raw
                assert "xoxd-stdio-secret-cookie" not in raw
                if name == "slack_read" and args.get("format") != "json":
                    assert "[REDACTED]" in raw
                    assert "@Wyatt Greene" in raw
                    assert "2025-12-16T" in raw
                    assert "↳" in raw  # inline expanded thread reply!

            # Strict schema rejects extra argument with actionable field/detail/hint
            bad = await session.call_tool("slack_status", {"unexpected": 1})
            assert bad.isError is True
            err = json.loads(bad.content[0].text)
            assert err["error"] == "INVALID_ARGUMENT"
            assert err["field"] == "unexpected"
            assert err.get("hint")

            # Pause stops reads immediately across processes with actionable hint
            (cfg_dir / "paused").touch()
            paused_res = await session.call_tool(
                "slack_channel_info", {"channel": "C001"}
            )
            assert paused_res.isError is True
            perr = json.loads(paused_res.content[0].text)
            assert perr["error"] == "PAUSED"
            assert perr.get("hint")


def test_real_stdio_mcp_end_to_end(tmp_path: Path) -> None:
    anyio.run(_run_stdio_suite, tmp_path)
