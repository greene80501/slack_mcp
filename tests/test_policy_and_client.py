from __future__ import annotations

import threading
import time
from pathlib import Path

import pytest

from slack_mcp.auth import WorkspaceCredential, verify_identity
from slack_mcp.client import SlackClient
from slack_mcp.policy import ReadMethod, ReaderError, RequestBudget, validate
from tests.conftest import (
    MockSlackTransport,
    TEST_COOKIE,
    TEST_TOKEN,
    TEST_WORKSPACE_ID,
    TEST_WORKSPACE_URL,
)


class TestPolicyValidation:
    @pytest.mark.parametrize(
        "method,params",
        [
            ("auth.test", {}),
            ("users.info", {"user": "U12345"}),
            ("users.list", {"limit": 50, "cursor": "abc", "team_id": "T123"}),
            (
                "conversations.list",
                {
                    "types": "public_channel,private_channel,im,mpim",
                    "limit": 100,
                    "exclude_archived": True,
                },
            ),
            ("conversations.info", {"channel": "C12345"}),
            ("conversations.info", {"channel": "C12345", "include_num_members": True}),
            (
                "conversations.history",
                {
                    "channel": "D12345",
                    "limit": 10,
                    "oldest": "1700000000.000100",
                    "latest": "1700000100",
                    "inclusive": False,
                },
            ),
            (
                "conversations.replies",
                {"channel": "G12345", "ts": "1700000000.000100", "limit": 50},
            ),
            (
                "search.messages",
                {
                    "query": "in:general outage",
                    "count": 20,
                    "page": 1,
                    "sort": "timestamp",
                    "sort_dir": "asc",
                    "highlight": False,
                },
            ),
        ],
    )
    def test_allowed_read_methods(self, method: str, params: dict) -> None:
        assert validate(method, params) == ReadMethod(method)

    @pytest.mark.parametrize(
        "forbidden_method",
        [
            "chat.postMessage",
            "chat.update",
            "chat.delete",
            "reactions.add",
            "conversations.open",
            "conversations.mark",
            "conversations.join",
            "conversations.invite",
            "files.upload",
            "files.getUploadURLExternal",
            "users.setPresence",
            "../chat.postMessage",
            "",
            123,
        ],
    )
    def test_forbidden_methods_rejected(self, forbidden_method) -> None:
        with pytest.raises(ReaderError) as exc:
            validate(forbidden_method, {})
        assert exc.value.code == "METHOD_NOT_ALLOWED"

    @pytest.mark.parametrize(
        "method,params",
        [
            ("auth.test", {"extra": 1}),
            ("users.info", {}),
            ("users.info", {"user": "C12345"}),
            ("conversations.info", {"channel": "U12345"}),
            ("conversations.history", {"channel": "C123", "limit": 0}),
            ("conversations.history", {"channel": "C123", "limit": 101}),
            ("conversations.history", {"channel": "C123", "limit": True}),
            ("conversations.history", {"channel": "C123", "inclusive": 1}),
            ("conversations.history", {"channel": "C123", "oldest": "not-a-ts"}),
            ("conversations.list", {"types": "im,invalid_type"}),
            ("conversations.list", {"types": ""}),
            ("search.messages", {"query": "   "}),
            ("search.messages", {"query": "x" * 2001}),
            ("search.messages", {"query": "ok", "sort": "relevance"}),
            ("search.messages", {"query": "ok", "sort_dir": "up"}),
            ("search.messages", {"query": "ok", "page": 0}),
            ("users.list", {"cursor": "a" * 4097}),
        ],
    )
    def test_invalid_arguments_rejected(self, method: str, params: dict) -> None:
        with pytest.raises(ReaderError) as exc:
            validate(method, params)
        assert exc.value.code == "INVALID_ARGUMENT"


class TestRequestBudget:
    def test_budget_exhaustion(self, tmp_path: Path) -> None:
        budget = RequestBudget(remaining_requests=2, pause_path=tmp_path / "paused")
        budget.dispatch()
        budget.dispatch()
        with pytest.raises(ReaderError) as exc:
            budget.dispatch()
        assert exc.value.code == "REQUEST_BUDGET_EXCEEDED"

    def test_pause_file_blocks_dispatch(self, tmp_path: Path) -> None:
        pause = tmp_path / "paused"
        pause.touch()
        budget = RequestBudget(pause_path=pause)
        with pytest.raises(ReaderError) as exc:
            budget.check_active()
        assert exc.value.code == "PAUSED"

    def test_cancellation_blocks_dispatch_and_wait(self, tmp_path: Path) -> None:
        ev = threading.Event()
        budget = RequestBudget(pause_path=tmp_path / "paused", cancellation=ev)
        ev.set()
        with pytest.raises(ReaderError) as exc:
            budget.check_active()
        assert exc.value.code == "CANCELLED"

    def test_deadline_exceeded(self, tmp_path: Path) -> None:
        budget = RequestBudget(
            deadline=time.monotonic() - 1, pause_path=tmp_path / "paused"
        )
        with pytest.raises(ReaderError) as exc:
            budget.check_active()
        assert exc.value.code == "DEADLINE_EXCEEDED"

    def test_wait_exceeding_deadline_raises_rate_limited(self, tmp_path: Path) -> None:
        budget = RequestBudget(
            deadline=time.monotonic() + 2, pause_path=tmp_path / "paused"
        )
        with pytest.raises(ReaderError) as exc:
            budget.wait(5)
        assert exc.value.code == "RATE_LIMITED"
        assert exc.value.retry_after == 5


class TestSlackClient:
    def _cred(self) -> WorkspaceCredential:
        return WorkspaceCredential(
            "Acme", TEST_WORKSPACE_URL, TEST_TOKEN, TEST_COOKIE, TEST_WORKSPACE_ID
        )

    def test_valid_request_and_identity_verification(self, tmp_path: Path) -> None:
        with MockSlackTransport() as mock:
            mock.route(
                "auth.test",
                json_body={
                    "ok": True,
                    "team_id": TEST_WORKSPACE_ID,
                    "user_id": "U12345",
                },
            )
            budget = RequestBudget(pause_path=tmp_path / "paused")
            with SlackClient(self._cred()) as client:
                ident = verify_identity(client, self._cred(), budget)
            assert ident == {"workspace_id": TEST_WORKSPACE_ID, "user_id": "U12345"}
            assert mock.call_count("auth.test") == 1
            _, _, hdrs = mock.calls[0]
            assert hdrs["Authorization"] == f"Bearer {TEST_TOKEN}"
            assert hdrs["Cookie"] == f"d={TEST_COOKIE}"

    def test_identity_mismatch_rejected(self, tmp_path: Path) -> None:
        with MockSlackTransport() as mock:
            mock.route(
                "auth.test",
                json_body={"ok": True, "team_id": "TOTHER999", "user_id": "U12345"},
            )
            budget = RequestBudget(pause_path=tmp_path / "paused")
            with SlackClient(self._cred()) as client:
                with pytest.raises(ReaderError) as exc:
                    verify_identity(client, self._cred(), budget)
            assert exc.value.code == "WORKSPACE_IDENTITY_MISMATCH"

    def test_429_retry_once_then_succeed(self, tmp_path: Path) -> None:
        with MockSlackTransport() as mock:
            mock.route(
                "auth.test",
                side_effect=[
                    (429, {"retry-after": "0"}, b""),
                    (
                        200,
                        {},
                        {"ok": True, "team_id": TEST_WORKSPACE_ID, "user_id": "U12345"},
                    ),
                ],
            )
            budget = RequestBudget(pause_path=tmp_path / "paused")
            with SlackClient(self._cred()) as client:
                data = client.request("auth.test", {}, budget)
            assert data["ok"] is True
            assert mock.call_count("auth.test") == 2
            assert budget.remaining_requests == 8

    def test_429_twice_raises_rate_limited(self, tmp_path: Path) -> None:
        with MockSlackTransport() as mock:
            mock.route(
                "auth.test",
                side_effect=[
                    (429, {"retry-after": "0"}, b""),
                    (429, {"retry-after": "30"}, b""),
                ],
            )
            budget = RequestBudget(pause_path=tmp_path / "paused")
            with SlackClient(self._cred()) as client:
                with pytest.raises(ReaderError) as exc:
                    client.request("auth.test", {}, budget)
            assert exc.value.code == "RATE_LIMITED"
            assert exc.value.retry_after == 30

    def test_redirect_refused_as_http_error(self, tmp_path: Path) -> None:
        with MockSlackTransport() as mock:
            mock.route(
                "auth.test",
                status=302,
                headers={"Location": "https://evil.example.com/"},
                raw_body=b"",
            )
            budget = RequestBudget(pause_path=tmp_path / "paused")
            with SlackClient(self._cred()) as client:
                with pytest.raises(ReaderError) as exc:
                    client.request("auth.test", {}, budget)
            assert exc.value.code == "HTTP_ERROR"

    def test_safe_vs_unknown_slack_error(self, tmp_path: Path) -> None:
        with MockSlackTransport() as mock:
            mock.route(
                "auth.test",
                side_effect=[
                    {"ok": False, "error": "token_revoked"},
                    {"ok": False, "error": "weird_internal_xoxc_leak"},
                ],
            )
            budget = RequestBudget(pause_path=tmp_path / "paused")
            with SlackClient(self._cred()) as client:
                with pytest.raises(ReaderError) as exc1:
                    client.request("auth.test", {}, budget)
                assert exc1.value.code == "token_revoked"
                with pytest.raises(ReaderError) as exc2:
                    client.request("auth.test", {}, budget)
                assert exc2.value.code == "SLACK_API_ERROR"

    def test_response_too_large_rejected(self, tmp_path: Path) -> None:
        with MockSlackTransport() as mock:
            mock.route("users.list", raw_body=b"x" * (8 * 1024 * 1024 + 10))
            budget = RequestBudget(pause_path=tmp_path / "paused")
            with SlackClient(self._cred()) as client:
                with pytest.raises(ReaderError) as exc:
                    client.request("users.list", {}, budget)
            assert exc.value.code == "RESPONSE_TOO_LARGE"
