from __future__ import annotations

import httpx
import pytest
import respx

from slack_mcp.policy import ReaderError
from tests.conftest import (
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

    @respx.mock
    def test_users_and_redaction(self, isolated_env: TestEnvironment) -> None:
        respx.post("https://slack.com/api/auth.test").mock(
            return_value=httpx.Response(200, json=auth_ok())
        )
        respx.post("https://slack.com/api/users.info").mock(
            return_value=httpx.Response(
                200,
                json={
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
        )
        res = isolated_env.reader.get_user_info("U000ALICE")
        assert res["user"]["id"] == "U000ALICE"
        assert TEST_TOKEN not in res["user"]["real_name"]
        assert TEST_COOKIE not in res["user"]["title"]
        assert "[REDACTED]" in res["user"]["real_name"]

    @respx.mock
    def test_find_users_pagination_and_empty_intermediate_page(
        self, isolated_env: TestEnvironment
    ) -> None:
        respx.post("https://slack.com/api/auth.test").mock(
            return_value=httpx.Response(200, json=auth_ok())
        )
        respx.post("https://slack.com/api/users.list").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "members": [make_user("U1", "bob", "Bob Jones")],
                        "response_metadata": {"next_cursor": "c2"},
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "members": [],
                        "response_metadata": {"next_cursor": "c3"},
                    },
                ),
                httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "members": [
                            make_user("U2", "alex1", "Alex Chen"),
                            make_user("U3", "alex2", "Alex Rivera"),
                        ],
                        "response_metadata": {"next_cursor": ""},
                    },
                ),
            ]
        )
        res = isolated_env.reader.find_users("Alex")
        assert res["complete"] is True
        assert [u["id"] for u in res["items"]] == ["U2", "U3"]

    @respx.mock
    def test_channels_history_thread_and_search(
        self, isolated_env: TestEnvironment
    ) -> None:
        respx.post("https://slack.com/api/auth.test").mock(
            return_value=httpx.Response(200, json=auth_ok())
        )
        respx.post("https://slack.com/api/conversations.list").mock(
            return_value=httpx.Response(
                200,
                json={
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
        )
        ch = isolated_env.reader.list_channels(types="public_channel,im")
        assert ch["complete"] is True
        assert len(ch["items"]) == 2

        resolved = isolated_env.reader.resolve_existing_conversations("U000ALICE")
        assert [c["id"] for c in resolved["items"]] == ["D001ALICE"]

        respx.post("https://slack.com/api/conversations.info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "ok": True,
                    "channel": {
                        "id": "C001ENG",
                        "name": "engineering",
                        "num_members": 42,
                    },
                },
            )
        )
        info = isolated_env.reader.get_channel_info("C001ENG")
        assert info["conversation"]["name"] == "engineering"

        # History with has_more fallback (no next_cursor)
        respx.post("https://slack.com/api/conversations.history").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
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
                ),
                httpx.Response(
                    200,
                    json={
                        "ok": True,
                        "messages": [make_message("1700000100.000100", "older")],
                        "has_more": False,
                    },
                ),
            ]
        )
        hist1 = isolated_env.reader.get_channel_history("C001ENG", limit=1)
        assert hist1["complete"] is False
        assert hist1["items"][0]["text"] == "newer"
        assert hist1["items"][0]["permalink"].endswith(
            "/archives/C001ENG/p1700000200000100"
        )

        hist2 = isolated_env.reader.get_channel_history(
            "C001ENG", limit=1, cursor=hist1["next_cursor"]
        )
        assert hist2["complete"] is True
        assert hist2["items"][0]["text"] == "older"

        # Thread replies
        respx.post("https://slack.com/api/conversations.replies").mock(
            return_value=httpx.Response(
                200,
                json={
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
        )
        thread = isolated_env.reader.get_thread("C001ENG", "1700000200.000100")
        assert thread["complete"] is True
        assert thread["order"] == "oldest_first"
        assert len(thread["items"]) == 2

        # Search messages across 2 pages
        respx.post("https://slack.com/api/search.messages").mock(
            side_effect=[
                httpx.Response(
                    200,
                    json={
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
                ),
                httpx.Response(
                    200,
                    json={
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
                ),
            ]
        )
        s1 = isolated_env.reader.search_messages("outage", limit=1)
        assert s1["total"] == 2
        assert s1["complete"] is False
        s2 = isolated_env.reader.search_messages(
            "outage", limit=1, cursor=s1["next_cursor"]
        )
        assert s2["complete"] is True
        assert s2["items"][0]["text"] == "outage p2"

    @respx.mock
    def test_find_conversation_and_recent_cold_then_warm(
        self, isolated_env: TestEnvironment
    ) -> None:
        auth_route = respx.post("https://slack.com/api/auth.test").mock(
            return_value=httpx.Response(200, json=auth_ok())
        )
        list_route = respx.post("https://slack.com/api/conversations.list").mock(
            return_value=httpx.Response(
                200,
                json={
                    "ok": True,
                    "channels": [
                        {
                            "id": "D001",
                            "user": "U001",
                            "is_im": True,
                            "latest": {"ts": "1700000500.000100"},
                            "unread_count": 3,
                        },
                        {
                            "id": "D002",
                            "user": "U002",
                            "is_im": True,
                        },  # missing latest -> forces info + history fallback
                    ],
                    "response_metadata": {"next_cursor": ""},
                },
            )
        )
        users_db = {
            "U001": make_user("U001", "alex.chen", "Alex Chen", email="alex@acme.com"),
            "U002": make_user(
                "U002", "maria.lopez", "Maria Lopez", email="maria@acme.com"
            ),
        }
        user_route = respx.post("https://slack.com/api/users.info").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "ok": True,
                    "user": users_db[
                        dict(x.split("=") for x in req.content.decode().split("&"))[
                            "user"
                        ]
                    ],
                },
            )
        )
        respx.post("https://slack.com/api/conversations.info").mock(
            return_value=httpx.Response(
                200,
                json={
                    "ok": True,
                    "channel": {
                        "id": "D002",
                        "user": "U002",
                        "is_im": True,
                        "is_open": True,
                    },
                },
            )
        )
        respx.post("https://slack.com/api/conversations.history").mock(
            return_value=httpx.Response(
                200,
                json={
                    "ok": True,
                    "messages": [
                        make_message("1700000900.000100", "latest msg", user="U002")
                    ],
                    "has_more": False,
                },
            )
        )

        # Cold find_conversation
        found = isolated_env.reader.find_conversation("Alex Chen")
        assert found["complete"] is True
        assert found["resolution"] == "unique"
        assert found["items"][0]["conversation_id"] == "D001"
        assert list_route.call_count == 1
        assert user_route.call_count == 2

        # Warm find_conversation: zero conversations.list or users.info calls!
        found_warm = isolated_env.reader.find_conversation("Maria")
        assert found_warm["complete"] is True
        assert found_warm["items"][0]["conversation_id"] == "D002"
        assert list_route.call_count == 1
        assert user_route.call_count == 2
        assert auth_route.call_count == 2

        # list_recent_conversations: D002 (1700000900 via history fallback) sorts ahead of D001 (1700000500)
        recent = isolated_env.reader.list_recent_conversations()
        assert recent["complete"] is True
        assert recent["order"] == "latest_message_desc"
        assert [item["conversation_id"] for item in recent["items"]] == ["D002", "D001"]
        assert recent["items"][0]["latest_ts"] == "1700000900.000100"
        assert recent["items"][1]["unread_count"] == 3

    @respx.mock
    def test_contact_scan_budget_exhaustion_and_resumption(
        self, isolated_env: TestEnvironment
    ) -> None:
        # 12 DMs > 9 remaining HTTP requests per call -> forces continuation across turns
        respx.post("https://slack.com/api/auth.test").mock(
            return_value=httpx.Response(200, json=auth_ok())
        )
        dms = [
            {"id": f"D{i:03d}", "user": f"U{i:03d}", "is_im": True} for i in range(12)
        ]
        respx.post("https://slack.com/api/conversations.list").mock(
            return_value=httpx.Response(
                200,
                json={
                    "ok": True,
                    "channels": dms,
                    "response_metadata": {"next_cursor": ""},
                },
            )
        )
        respx.post("https://slack.com/api/users.info").mock(
            side_effect=lambda req: httpx.Response(
                200,
                json={
                    "ok": True,
                    "user": make_user(
                        uid := dict(
                            x.split("=") for x in req.content.decode().split("&")
                        )["user"],
                        f"user_{uid}",
                        f"Person {uid}",
                    ),
                },
            )
        )
        p1 = isolated_env.reader.find_conversation("Person U011")
        assert p1["complete"] is False
        assert p1["resolution"] == "incomplete"
        assert p1["warning"] == "REQUEST_BUDGET_EXCEEDED"
        assert p1["next_cursor"]

        p2 = isolated_env.reader.find_conversation(
            "Person U011", cursor=p1["next_cursor"]
        )
        assert p2["complete"] is True
        assert p2["resolution"] == "unique"
        assert p2["items"][0]["conversation_id"] == "D011"

    def test_pause_blocks_reader(self, isolated_env: TestEnvironment) -> None:
        (isolated_env.config_dir / "paused").touch()
        with pytest.raises(ReaderError) as exc:
            isolated_env.reader.get_user_info("U001")
        assert exc.value.code == "PAUSED"
