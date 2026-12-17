from __future__ import annotations

import pytest

from slack_mcp.policy import ReaderError
from tests.conftest import (
    MockSlackTransport,
    TEST_COOKIE,
    TEST_TOKEN,
    TEST_WORKSPACE_ID,
    TestEnvironment,
    auth_ok,
    make_message,
    make_user,
)


class TestReaderOperations:
    def test_status_and_list_workspaces_offline(
        self, isolated_env: TestEnvironment
    ) -> None:
        ws = isolated_env.reader.list_workspaces()
        assert ws["default_workspace_id"] == TEST_WORKSPACE_ID
        assert len(ws["workspaces"]) == 1

        st = isolated_env.reader.status()
        assert st["configured"] is True
        assert st["paused"] is False
        assert st["read_only"] is True
        assert st["authentication"] == "not_checked"

    def test_users_and_redaction(self, isolated_env: TestEnvironment) -> None:
        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            mock.route(
                "users.info",
                json_body={
                    "ok": True,
                    "user": make_user(
                        "U000ALICE",
                        "alice",
                        f"Alice {TEST_TOKEN}",
                        email="alice@acme.com",
                        title=f"Eng {TEST_COOKIE}",
                    ),
                },
            )
            res = isolated_env.reader.get_user_info("U000ALICE")
        assert res["user"]["id"] == "U000ALICE"
        assert TEST_TOKEN not in res["user"]["real_name"]
        assert TEST_COOKIE not in res["user"]["title"]
        assert "[REDACTED]" in res["user"]["real_name"]

    def test_find_users_pagination_and_empty_intermediate_page(
        self, isolated_env: TestEnvironment
    ) -> None:
        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            mock.route(
                "users.list",
                side_effect=[
                    {
                        "ok": True,
                        "members": [make_user("U1", "bob", "Bob Jones")],
                        "response_metadata": {"next_cursor": "c2"},
                    },
                    {
                        "ok": True,
                        "members": [],
                        "response_metadata": {"next_cursor": "c3"},
                    },
                    {
                        "ok": True,
                        "members": [
                            make_user("U2", "alex1", "Alex Chen"),
                            make_user("U3", "alex2", "Alex Rivera"),
                        ],
                        "response_metadata": {"next_cursor": ""},
                    },
                ],
            )
            res = isolated_env.reader.find_users("Alex")
        assert res["complete"] is True
        assert [u["id"] for u in res["items"]] == ["U2", "U3"]

    def test_channels_history_thread_and_search(
        self, isolated_env: TestEnvironment
    ) -> None:
        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            mock.route(
                "users.list",
                json_body={
                    "ok": True,
                    "members": [
                        make_user(
                            "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                        )
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.info",
                json_body={
                    "ok": True,
                    "user": make_user(
                        "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                    ),
                },
            )
            mock.route(
                "conversations.list",
                json_body={
                    "ok": True,
                    "channels": [
                        {
                            "id": "C001ENG",
                            "name": "engineering",
                            "is_private": False,
                            "num_members": 42,
                        },
                        {"id": "D001ALICE", "is_im": True, "user": "U000ALICE"},
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            ch = isolated_env.reader.list_channels(types="public_channel,im")
            assert ch["complete"] is True
            assert len(ch["items"]) == 2
            assert ch["items"][1]["person_name"] == "Alice Smith"

            resolved = isolated_env.reader.resolve_existing_conversations("U000ALICE")
            assert [c["id"] for c in resolved["items"]] == ["D001ALICE"]

            mock.route(
                "conversations.info",
                json_body={
                    "ok": True,
                    "channel": {
                        "id": "C001ENG",
                        "name": "engineering",
                        "num_members": 42,
                    },
                },
            )
            info = isolated_env.reader.get_channel_info("C001ENG")
            assert info["conversation"]["name"] == "engineering"

            mock.route(
                "conversations.history",
                side_effect=[
                    {
                        "ok": True,
                        "messages": [
                            make_message(
                                "1700000200.000100",
                                "newer",
                                reply_count=2,
                                thread_ts="1700000200.000100",
                            )
                        ],
                        "has_more": True,
                    },
                    {
                        "ok": True,
                        "messages": [make_message("1700000100.000100", "older")],
                        "has_more": False,
                    },
                ],
            )
            hist1 = isolated_env.reader.get_channel_history("C001ENG", limit=1)
            assert hist1["complete"] is False
            assert hist1["items"][0]["text"] == "newer"
            assert hist1["items"][0]["author"] == "Alice Smith"
            assert hist1["items"][0]["iso"].endswith("Z")
            assert hist1["items"][0]["permalink"].endswith(
                "/archives/C001ENG/p1700000200000100"
            )

            hist2 = isolated_env.reader.get_channel_history(
                "C001ENG", limit=1, cursor=hist1["next_cursor"]
            )
            assert hist2["complete"] is True
            assert hist2["items"][0]["text"] == "older"

            mock.route(
                "conversations.replies",
                json_body={
                    "ok": True,
                    "messages": [
                        make_message(
                            "1700000200.000100", "parent", thread_ts="1700000200.000100"
                        ),
                        make_message(
                            "1700000205.000100",
                            "reply 1",
                            thread_ts="1700000200.000100",
                        ),
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            thread = isolated_env.reader.get_thread("C001ENG", "1700000200.000100")
            assert thread["complete"] is True
            assert thread["order"] == "oldest_first"
            assert len(thread["items"]) == 2

            mock.route(
                "search.messages",
                side_effect=[
                    {
                        "ok": True,
                        "query": "outage",
                        "messages": {
                            "total": 2,
                            "paging": {"pages": 2, "page": 1},
                            "matches": [
                                make_message(
                                    "1700000300.000100", "outage p1", channel="C001ENG"
                                )
                            ],
                        },
                    },
                    {
                        "ok": True,
                        "query": "outage",
                        "messages": {
                            "total": 2,
                            "paging": {"pages": 2, "page": 2},
                            "matches": [
                                make_message(
                                    "1700000301.000100", "outage p2", channel="C001ENG"
                                )
                            ],
                        },
                    },
                ],
            )
            s1 = isolated_env.reader.search_messages("outage", limit=1)
            assert s1["total"] == 2
            assert s1["complete"] is False
            s2 = isolated_env.reader.search_messages(
                "outage", limit=1, cursor=s1["next_cursor"]
            )
            assert s2["complete"] is True
            assert s2["items"][0]["text"] == "outage p2"

    def test_find_conversation_and_recent_cold_then_warm(
        self, isolated_env: TestEnvironment
    ) -> None:
        users_db = {
            "U001": make_user("U001", "alex.chen", "Alex Chen", email="alex@acme.com"),
            "U002": make_user(
                "U002", "maria.lopez", "Maria Lopez", email="maria@acme.com"
            ),
        }
        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            mock.route(
                "users.list",
                json_body={
                    "ok": True,
                    "members": [
                        make_user(
                            "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                        )
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.info",
                json_body={
                    "ok": True,
                    "user": make_user(
                        "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                    ),
                },
            )
            mock.route(
                "conversations.list",
                json_body={
                    "ok": True,
                    "channels": [
                        {
                            "id": "D001",
                            "user": "U001",
                            "is_im": True,
                            "latest": {"ts": "1700000500.000100"},
                            "unread_count": 3,
                        },
                        {"id": "D002", "user": "U002", "is_im": True},
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.info",
                side_effect=lambda p, _: {"ok": True, "user": users_db[p["user"]]},
            )
            mock.route(
                "conversations.info",
                json_body={
                    "ok": True,
                    "channel": {
                        "id": "D002",
                        "user": "U002",
                        "is_im": True,
                        "is_open": True,
                    },
                },
            )
            mock.route(
                "conversations.history",
                json_body={
                    "ok": True,
                    "messages": [
                        make_message("1700000900.000100", "latest msg", user="U002")
                    ],
                    "has_more": False,
                },
            )

            found = isolated_env.reader.find_conversation("Alex Chen")
            assert found["complete"] is True
            assert found["resolution"] == "unique"
            assert found["items"][0]["conversation_id"] == "D001"
            assert mock.call_count("conversations.list") == 1
            assert mock.call_count("users.info") == 2

            found_warm = isolated_env.reader.find_conversation("Maria")
            assert found_warm["complete"] is True
            assert found_warm["items"][0]["conversation_id"] == "D002"
            assert mock.call_count("conversations.list") == 1
            assert mock.call_count("users.info") == 2

            recent = isolated_env.reader.list_recent_conversations()
            assert recent["complete"] is True
            assert recent["order"] == "latest_message_desc"
            assert [item["conversation_id"] for item in recent["items"]] == [
                "D002",
                "D001",
            ]
            assert recent["items"][0]["latest_ts"] == "1700000900.000100"
            assert recent["items"][1]["unread_count"] == 3

    def test_contact_scan_budget_exhaustion_and_resumption(
        self, isolated_env: TestEnvironment
    ) -> None:
        dms = [
            {"id": f"D{i:03d}", "user": f"U{i:03d}", "is_im": True} for i in range(12)
        ]
        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            mock.route(
                "users.list",
                json_body={
                    "ok": True,
                    "members": [
                        make_user(
                            "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                        )
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.info",
                json_body={
                    "ok": True,
                    "user": make_user(
                        "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                    ),
                },
            )
            mock.route(
                "conversations.list",
                json_body={
                    "ok": True,
                    "channels": dms,
                    "response_metadata": {"next_cursor": ""},
                },
            )
            # Simulate users.list unavailable so ContactScan falls back to users.info and exercises budget resumption
            mock.route("users.list", json_body={"ok": False, "error": "missing_scope"})
            mock.route(
                "users.info",
                side_effect=lambda p, _: {
                    "ok": True,
                    "user": make_user(
                        p["user"], f"user_{p['user']}", f"Person {p['user']}"
                    ),
                },
            )
            p1 = isolated_env.reader.find_conversation("Person U011", max_requests=6)
            assert p1["complete"] is False
            assert p1["resolution"] == "incomplete"
            assert p1["warning"] == "REQUEST_BUDGET_EXCEEDED"
            assert p1["next_cursor"]

            p2 = isolated_env.reader.find_conversation(
                "Person U011", cursor=p1["next_cursor"], max_requests=20
            )
            assert p2["complete"] is True
            assert p2["resolution"] == "unique"
            assert p2["items"][0]["conversation_id"] == "D011"

    def test_bulk_users_hydration_and_auth_ttl_cache(
        self, isolated_env: TestEnvironment
    ) -> None:
        dms = [
            {"id": f"D{i:03d}", "user": f"U{i:03d}", "is_im": True} for i in range(50)
        ]
        users = [make_user(f"U{i:03d}", f"user_{i}", f"Person {i}") for i in range(50)]
        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            mock.route(
                "users.list",
                json_body={
                    "ok": True,
                    "members": [
                        make_user(
                            "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                        )
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.info",
                json_body={
                    "ok": True,
                    "user": make_user(
                        "U000ALICE", "alice", "Alice Smith", email="alice@acme.com"
                    ),
                },
            )
            mock.route(
                "conversations.list",
                json_body={
                    "ok": True,
                    "channels": dms,
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.list",
                json_body={
                    "ok": True,
                    "members": users,
                    "response_metadata": {"next_cursor": ""},
                },
            )
            res = isolated_env.reader.find_conversation("Person 49")
            assert res["complete"] is True
            assert res["items"][0]["conversation_id"] == "D049"
            # 1 auth.test + 1 conversations.list + 1 users.list = ONLY 3 HTTP calls for 50 DMs!
            assert mock.call_count("auth.test") == 1
            assert mock.call_count("conversations.list") == 1
            assert mock.call_count("users.list") == 1
            assert mock.call_count("users.info") == 0

            # Second call hits both auth TTL cache AND MetadataCache -> 0 HTTP calls!
            res2 = isolated_env.reader.find_conversation("Person 12")
            assert res2["complete"] is True
            assert res2["items"][0]["conversation_id"] == "D012"
            assert len(mock.calls) == 3

    def test_enrichment_compact_format_natural_targets_and_threads(
        self, isolated_env: TestEnvironment
    ) -> None:
        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            users_map = {
                "U001": make_user(
                    "U001", "alice", "Alice Smith", email="alice@acme.com"
                ),
                "U002": make_user("U002", "bob", "Bob Jones", email="bob@acme.com"),
            }
            mock.route(
                "users.list",
                json_body={
                    "ok": True,
                    "members": list(users_map.values()),
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.info",
                side_effect=lambda p, _: {"ok": True, "user": users_map[p["user"]]},
            )
            mock.route(
                "conversations.list",
                json_body={
                    "ok": True,
                    "channels": [
                        {"id": "C001ENG", "name": "engineering", "num_members": 42},
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "conversations.history",
                json_body={
                    "ok": True,
                    "messages": [
                        make_message(
                            "1765900000.000100",
                            "Hey <@U002>, check the deploy!",
                            user="U001",
                            thread_ts="1765900000.000100",
                            reply_count=1,
                            blocks=[{"type": "rich_text", "elements": []}],
                        ),
                        make_message(
                            "1765899900.000100",
                            "",
                            user="U002",
                            blocks=[
                                {
                                    "type": "section",
                                    "text": {
                                        "type": "mrkdwn",
                                        "text": "Alert card fallback",
                                    },
                                }
                            ],
                        ),
                    ],
                    "has_more": False,
                },
            )
            mock.route(
                "conversations.replies",
                json_body={
                    "ok": True,
                    "messages": [
                        make_message(
                            "1765900000.000100",
                            "Hey <@U002>, check the deploy!",
                            user="U001",
                            thread_ts="1765900000.000100",
                        ),
                        make_message(
                            "1765900060.000100",
                            "On it <@U001>!",
                            user="U002",
                            thread_ts="1765900000.000100",
                        ),
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )

            # Natural '#engineering' + relative '7d' + include_threads=True + compact format!
            transcript = isolated_env.reader.get_channel_history(
                "#engineering",
                oldest="7d",
                include_threads=True,
                output_format="compact",
            )
            assert isinstance(transcript, str)
            assert "#engineering (C001ENG)" in transcript
            assert "Alice Smith" in transcript
            assert "@Bob Jones" in transcript
            assert "On it @Alice Smith!" in transcript
            assert "Alert card fallback" in transcript
            assert "2025-12-16T" in transcript
            assert '"blocks"' not in transcript

            # JSON format strips blocks by default and includes author/iso/replies
            json_page = isolated_env.reader.get_channel_history(
                "#engineering",
                include_threads=True,
                output_format="json",
            )
            assert "blocks" not in json_page["items"][0]
            assert json_page["items"][0]["author"] == "Alice Smith"
            assert json_page["items"][0]["text"] == "Hey @Bob Jones, check the deploy!"
            assert json_page["items"][0]["replies"][0]["author"] == "Bob Jones"
            assert json_page["items"][1]["text"] == "Alert card fallback"

    def test_pause_blocks_reader(self, isolated_env: TestEnvironment) -> None:
        (isolated_env.config_dir / "paused").touch()
        with pytest.raises(ReaderError) as exc:
            isolated_env.reader.get_user_info("U001")
        assert exc.value.code == "PAUSED"

    def test_live_audit_regressions(self, isolated_env: TestEnvironment) -> None:
        """Covers all 8 bugs caught during live Enterprise Grid probing."""
        from slack_mcp.formatting import (
            format_channels_compact,
            format_messages_compact,
        )
        from slack_mcp.mcp_stdio import StdioMCPServer

        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())
            mock.route(
                "users.info",
                json_body={
                    "ok": True,
                    "user": make_user("U001", "alice", "Alice Smith"),
                },
            )
            # Multi-page conversations.list: target channel is on page 2!
            mock.route(
                "conversations.list",
                side_effect=[
                    {
                        "ok": True,
                        "channels": [
                            {
                                "id": "C001",
                                "name": "mpdm-group-1",
                                "is_private": True,
                                "is_mpim": True,
                                "num_members": 4,
                            },
                            {
                                "id": "C002",
                                "name": "random",
                                "topic": {"value": "A &amp; B"},
                            },
                        ],
                        "response_metadata": {"next_cursor": "page2"},
                    },
                    {
                        "ok": True,
                        "channels": [
                            {
                                "id": "C999",
                                "name": "security-deep",
                                "topic": {"value": "Security &amp; Ops"},
                            },
                        ],
                        "response_metadata": {"next_cursor": ""},
                    },
                ],
            )
            # Search finds channel on page 2 even with limit=1
            found_ch = isolated_env.reader.list_channels(query="security-deep", limit=1)
            assert [c["id"] for c in found_ch["items"]] == ["C999"]
            assert found_ch["items"][0]["topic"] == "Security & Ops"

            # mpim renders as (mpim | 4 members), not (private | ...)
            mpim_txt = format_channels_compact(
                {
                    "workspace_id": TEST_WORKSPACE_ID,
                    "order": "backend_order",
                    "complete": True,
                    "items": [
                        {
                            "id": "C001",
                            "name": "mpdm-group-1",
                            "is_private": True,
                            "is_mpim": True,
                            "num_members": 4,
                        }
                    ],
                }
            )
            assert "(mpim | 4 members)" in mpim_txt

            # Search preserves inline channel.name (0 extra conversations.list calls!)
            # and compact suffix includes channel_id/p... for valid base + suffix URLs
            mock.route(
                "search.messages",
                json_body={
                    "ok": True,
                    "query": "audit",
                    "messages": {
                        "total": 1,
                        "paging": {"pages": 1, "page": 1},
                        "matches": [
                            {
                                "ts": "1765900100.000100",
                                "user": "U001",
                                "text": "R&amp;D audit &gt; ready",
                                "channel": {"id": "C777BIG", "name": "advocacy-team"},
                            }
                        ],
                    },
                },
            )
            calls_before = mock.call_count("conversations.list")
            search_txt = isolated_env.reader.search_messages(
                "audit", limit=5, output_format="compact"
            )
            assert mock.call_count("conversations.list") == calls_before
            assert "#advocacy-team" in search_txt
            assert "C777BIG/p1765900100000100" in search_txt
            assert "R&D audit > ready" in search_txt

            # DM header has no double '# #DM:' and multiline replies indent every line
            dm_txt = format_messages_compact(
                {
                    "workspace_id": TEST_WORKSPACE_ID,
                    "channel_name": "DM:Alice Smith",
                    "scope": {"method": "conversations.history", "channel": "D001"},
                    "order": "newest_first",
                    "complete": True,
                    "items": [
                        {
                            "ts": "1765900100.000100",
                            "iso": "2025-12-16T15:48:20Z",
                            "author": "Alice Smith",
                            "text": "parent",
                            "permalink": "https://acme.slack.com/archives/D001/p1765900100000100",
                            "replies": [
                                {
                                    "ts": "1765900105.000100",
                                    "iso": "2025-12-16T15:48:25Z",
                                    "author": "Bob",
                                    "text": "line one\nline two",
                                    "permalink": "https://acme.slack.com/archives/D001/p1765900105000100",
                                }
                            ],
                        }
                    ],
                }
            )
            assert dm_txt.startswith("# DM:Alice Smith (D001)")
            assert "# #DM:" not in dm_txt
            assert "  ↳ line one\n  ↳ line two" in dm_txt

        # Oversized compact string trims cleanly within 200 KiB wire budget
        srv = StdioMCPServer("wire-test")
        srv.register_tool(
            "huge", "huge", {"type": "object", "properties": {}}, lambda: "X\n" * 150000
        )
        res = srv.call_tool_sync("huge", {})
        assert res["isError"] is False
        assert res["content"][0]["text"].endswith("[truncated to 200 KiB wire budget]")
        assert len(res["content"][0]["text"].encode("utf-8")) < 200 * 1024

    def test_verification_round2_fixes(self, isolated_env: TestEnvironment) -> None:
        """Regression tests for verification round 2:
        1) #nonexistent channel on huge workspace returns CONVERSATION_NOT_FOUND (not REQUEST_BUDGET_EXCEEDED)
           and deep channel resolves via 1-call search.messages('in:<name>') fallback.
        2) get_channel_info passes include_num_members=True and preserves boolean is_private.
        3) people_lookup(dm_only=False) opportunistically attaches cached dm_id (0 extra HTTP calls).
        4) Singular '1 member' and Slack special mentions (<!channel>, <!here>, <!everyone>, <!subteam>, <#C|name>).
        """
        from slack_mcp.formatting import format_channels_compact, resolve_mentions

        # 4a) Special mentions & channel links work even with empty user_names
        assert (
            resolve_mentions(
                "Hey <!channel>, <!here|here>, <!everyone>, <!subteam^S123|@sec-ops> check <#C001ENG|engineering>",
                {},
            )
            == "Hey @channel, @here, @everyone, @sec-ops check #engineering"
        )

        # 4b) Singular '1 member' vs plural '2 members'
        ch_txt = format_channels_compact(
            {
                "workspace_id": TEST_WORKSPACE_ID,
                "order": "backend_order",
                "complete": True,
                "items": [
                    {"id": "C001", "name": "solo", "num_members": 1},
                    {"id": "C002", "name": "duo", "num_members": 2},
                ],
            }
        )
        assert "(public | 1 member)" in ch_txt
        assert "(public | 2 members)" in ch_txt

        with MockSlackTransport() as mock:
            mock.route("auth.test", json_body=auth_ok())

            # 2) get_channel_info passes include_num_members=True and returns is_private + num_members
            def _conv_info(params, _):
                assert params.get("include_num_members") is True
                return {
                    "ok": True,
                    "channel": {
                        "id": params["channel"],
                        "name": "general",
                        "is_private": False,
                        "num_members": 15000,
                        "topic": {"value": "Org &amp; News"},
                    },
                }

            mock.route("conversations.info", side_effect=_conv_info)
            info = isolated_env.reader.get_channel_info("C001GEN")
            assert info["conversation"]["is_private"] is False
            assert info["conversation"]["num_members"] == 15000
            assert info["conversation"]["topic"] == "Org & News"

            # 1a) Infinite conversations.list pages + empty search fallback -> CONVERSATION_NOT_FOUND
            page_counter = {"n": 0}

            def _infinite_channels(params, _):
                page_counter["n"] += 1
                return {
                    "ok": True,
                    "channels": [
                        {
                            "id": f"C{page_counter['n']:05d}",
                            "name": f"other-{page_counter['n']}",
                        }
                    ],
                    "response_metadata": {"next_cursor": f"c{page_counter['n']}"},
                }

            mock.route("conversations.list", side_effect=_infinite_channels)
            mock.route(
                "search.messages",
                json_body={
                    "ok": True,
                    "query": "in:nonexistent-xyz-999",
                    "messages": {
                        "total": 0,
                        "paging": {"pages": 0, "page": 1},
                        "matches": [],
                    },
                },
            )
            with pytest.raises(ReaderError) as exc:
                isolated_env.reader.get_channel_history("#nonexistent-xyz-999")
            assert exc.value.code == "CONVERSATION_NOT_FOUND"
            assert exc.value.field == "channel"
            assert exc.value.hint

            # 1b) Deep channel past page 10 resolves cleanly via 1-call search.messages fallback!
            mock.route(
                "search.messages",
                json_body={
                    "ok": True,
                    "query": "in:deep-channel",
                    "messages": {
                        "total": 1,
                        "paging": {"pages": 1, "page": 1},
                        "matches": [
                            {
                                "ts": "1765900100.000100",
                                "user": "U001",
                                "text": "hello <!channel>",
                                "channel": {"id": "CDEEP999", "name": "deep-channel"},
                            }
                        ],
                    },
                },
            )
            mock.route(
                "conversations.history",
                json_body={
                    "ok": True,
                    "messages": [
                        make_message(
                            "1765900100.000100", "hello <!channel>", user="U001"
                        )
                    ],
                    "has_more": False,
                },
            )
            mock.route(
                "users.info",
                json_body={
                    "ok": True,
                    "user": make_user("U001", "alice", "Alice Smith"),
                },
            )
            hist = isolated_env.reader.get_channel_history(
                "#deep-channel", output_format="json"
            )
            assert hist["scope"]["channel"] == "CDEEP999"
            assert hist["items"][0]["text"] == "hello @channel"

            # 3) people_lookup(dm_only=False) attaches cached dm_id when DM catalog is warm
            mock.route(
                "conversations.list",
                json_body={
                    "ok": True,
                    "channels": [
                        {"id": "D001ALICE", "user": "U001", "is_im": True},
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            mock.route(
                "users.list",
                json_body={
                    "ok": True,
                    "members": [
                        make_user(
                            "U001", "alice", "Alice Smith", email="alice@acme.com"
                        ),
                        make_user("U002", "bob", "Bob Jones", email="bob@acme.com"),
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
            # Warm DM catalog via dm_only=True
            dm_txt = isolated_env.reader.people_lookup(query="Alice", dm_only=True)
            assert "dm=D001ALICE" in dm_txt

            # Now call dm_only=False -> Alice should still carry dm=D001ALICE with 0 extra DM calls
            conv_calls_before = mock.call_count("conversations.list")
            all_txt = isolated_env.reader.people_lookup(query="Alice", dm_only=False)
            assert mock.call_count("conversations.list") == conv_calls_before
            assert "dm=D001ALICE" in all_txt
