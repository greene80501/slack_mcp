from __future__ import annotations

import json
import sys
from pathlib import Path

import anyio
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

EXPECTED_TOOLS = {
    "list_workspaces",
    "list_users",
    "get_user_info",
    "find_users",
    "list_channels",
    "get_channel_info",
    "get_channel_history",
    "resolve_existing_conversations",
    "get_thread",
    "search_messages",
    "reader_status",
    "find_conversation",
    "list_recent_conversations",
}

MOCK_SERVER_SCRIPT = """
import sys
from pathlib import Path
import httpx
import respx
from slack_mcp.auth import WorkspaceCredential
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

with respx.mock(assert_all_called=False, assert_all_mocked=True) as mock:
    mock.post("https://slack.com/api/auth.test").mock(
        return_value=httpx.Response(200, json={"ok": True, "team_id": WS_ID, "user_id": "U000ME"})
    )
    mock.post("https://slack.com/api/users.list").mock(
        return_value=httpx.Response(200, json={
            "ok": True,
            "members": [{"id": "U001", "name": "alice", "real_name": "Alice Smith", "profile": {"display_name": "Alice", "email": "alice@acme.com"}}],
            "response_metadata": {"next_cursor": ""},
        })
    )
    mock.post("https://slack.com/api/users.info").mock(
        return_value=httpx.Response(200, json={
            "ok": True,
            "user": {"id": "U001", "name": "alice", "real_name": f"Alice {TOKEN}", "profile": {"display_name": "Alice"}},
        })
    )
    mock.post("https://slack.com/api/conversations.list").mock(
        return_value=httpx.Response(200, json={
            "ok": True,
            "channels": [{"id": "D001", "user": "U001", "is_im": True, "latest": {"ts": "1700000100.000100"}, "unread_count": 1}],
            "response_metadata": {"next_cursor": ""},
        })
    )
    mock.post("https://slack.com/api/conversations.info").mock(
        return_value=httpx.Response(200, json={
            "ok": True,
            "channel": {"id": "C001", "name": "general", "is_private": False, "num_members": 10},
        })
    )
    mock.post("https://slack.com/api/conversations.history").mock(
        return_value=httpx.Response(200, json={
            "ok": True,
            "messages": [{"ts": "1700000100.000100", "user": "U001", "text": f"hello {COOKIE}", "thread_ts": "1700000100.000100", "reply_count": 1}],
            "has_more": False,
        })
    )
    mock.post("https://slack.com/api/conversations.replies").mock(
        return_value=httpx.Response(200, json={
            "ok": True,
            "messages": [
                {"ts": "1700000100.000100", "user": "U001", "text": "parent", "thread_ts": "1700000100.000100"},
                {"ts": "1700000105.000100", "user": "U000ME", "text": "reply", "thread_ts": "1700000100.000100"},
            ],
            "response_metadata": {"next_cursor": ""},
        })
    )
    mock.post("https://slack.com/api/search.messages").mock(
        return_value=httpx.Response(200, json={
            "ok": True,
            "query": "hello",
            "messages": {
                "total": 1,
                "paging": {"pages": 1, "page": 1},
                "matches": [{"ts": "1700000100.000100", "user": "U001", "text": "hello world", "channel": {"id": "C001"}}],
            },
        })
    )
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

            # Exercise every one of the 13 tools
            calls = [
                ("list_workspaces", {}),
                ("reader_status", {}),
                ("list_users", {}),
                ("get_user_info", {"user_id": "U001"}),
                ("find_users", {"query": "Alice"}),
                ("list_channels", {"types": "im"}),
                ("get_channel_info", {"channel_id": "C001"}),
                ("get_channel_history", {"channel_id": "C001"}),
                ("resolve_existing_conversations", {"user_id": "U001"}),
                (
                    "get_thread",
                    {"channel_id": "C001", "thread_ts": "1700000100.000100"},
                ),
                ("search_messages", {"query": "hello"}),
                ("find_conversation", {"person_query": "Alice"}),
                ("list_recent_conversations", {}),
            ]
            for name, args in calls:
                res = await session.call_tool(name, args)
                assert res.isError is False, f"{name} failed: {res.content}"
                payload = json.loads(res.content[0].text)
                raw = res.content[0].text
                assert "xoxc-stdio-secret-token" not in raw
                assert "xoxd-stdio-secret-cookie" not in raw
                if name == "get_user_info":
                    assert "[REDACTED]" in payload["user"]["real_name"]
                if name == "get_channel_history":
                    assert "[REDACTED]" in payload["items"][0]["text"]

            # Strict schema rejects extra argument
            bad = await session.call_tool("list_workspaces", {"unexpected": 1})
            assert bad.isError is True

            # Pause stops reads immediately across processes
            (cfg_dir / "paused").touch()
            paused_res = await session.call_tool(
                "get_channel_info", {"channel_id": "C001"}
            )
            assert paused_res.isError is True
            assert json.loads(paused_res.content[0].text)["error"] == "PAUSED"


def test_real_stdio_mcp_end_to_end(tmp_path: Path) -> None:
    anyio.run(_run_stdio_suite, tmp_path)
