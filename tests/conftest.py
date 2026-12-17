from __future__ import annotations

import json
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Callable

import pytest

from slack_mcp.auth import WorkspaceCredential
from slack_mcp.client import set_transport_override
from slack_mcp.config import Config, WorkspaceSelection, save_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.metadata import MetadataCache
from slack_mcp.reader import ReaderService


class MockSlackTransport:
    """Zero-dependency offline HTTP mock for SlackClient."""

    def __init__(self) -> None:
        self._routes: dict[str, Any] = {}
        self.calls: list[tuple[str, dict[str, Any], dict[str, str]]] = []

    def route(
        self,
        method: str,
        *,
        json_body: dict[str, Any] | None = None,
        status: int = 200,
        headers: dict[str, str] | None = None,
        raw_body: bytes | None = None,
        side_effect: Any = None,
    ) -> None:
        if side_effect is not None:
            self._routes[method] = side_effect
        else:
            body = (
                raw_body
                if raw_body is not None
                else json.dumps(json_body or {"ok": True}).encode("utf-8")
            )
            self._routes[method] = (
                status,
                {k.lower(): v for k, v in (headers or {}).items()},
                body,
            )

    def call_count(self, method: str) -> int:
        return sum(1 for m, _, _ in self.calls if m == method)

    def _dispatch(
        self,
        method: str,
        params: dict[str, Any],
        headers: dict[str, str],
        timeout: float,
    ) -> tuple[int, dict[str, str], bytes]:
        self.calls.append((method, dict(params), dict(headers)))
        if method not in self._routes:
            raise AssertionError(f"Unmocked Slack method: {method}")
        handler = self._routes[method]
        if isinstance(handler, list):
            item = handler.pop(0)
            return self._normalize(item, params, headers)
        if callable(handler):
            return self._normalize(handler(params, headers), params, headers)
        return handler

    @staticmethod
    def _normalize(
        item: Any, params: dict[str, Any], headers: dict[str, str]
    ) -> tuple[int, dict[str, str], bytes]:
        if isinstance(item, tuple) and len(item) == 3:
            status, hdrs, body = item
            if isinstance(body, dict):
                body = json.dumps(body).encode("utf-8")
            return status, {k.lower(): v for k, v in hdrs.items()}, body
        if isinstance(item, dict):
            return 200, {}, json.dumps(item).encode("utf-8")
        raise TypeError(f"Unsupported mock return: {type(item)}")

    def __enter__(self) -> MockSlackTransport:
        set_transport_override(self._dispatch)
        return self

    def __exit__(self, *args: object) -> None:
        set_transport_override(None)


class MemoryKeyring:
    """In-memory Keyring backend for offline tests and benchmarks."""

    def __init__(self) -> None:
        self._store: dict[tuple[str, str], str] = {}
        self.fail_on: set[str] = set()

    def set_password(self, service: str, username: str, password: str) -> None:
        if "set" in self.fail_on:
            raise RuntimeError("keychain denied")
        self._store[(service, username)] = password

    def get_password(self, service: str, username: str) -> str | None:
        if "get" in self.fail_on:
            raise RuntimeError("keychain denied")
        return self._store.get((service, username))

    def delete_password(self, service: str, username: str) -> None:
        if "delete" in self.fail_on:
            raise RuntimeError("keychain denied")
        self._store.pop((service, username), None)


TEST_WORKSPACE_ID = "T12345ABC"
TEST_WORKSPACE_NAME = "Acme Engineering"
TEST_WORKSPACE_URL = "https://acme-eng.slack.com/"
TEST_USER_ID = "U000ME001"
TEST_TOKEN = "xoxc-test-secret-token-1234567890"
TEST_COOKIE = "xoxd-test-secret-cookie-abcdef123456"


@dataclass
class TestEnvironment:
    __test__ = False
    config_dir: Path
    config: Config
    keyring: MemoryKeyring
    store: CredentialStore
    cache: MetadataCache
    reader: ReaderService
    workspace: WorkspaceSelection
    credential: WorkspaceCredential


@pytest.fixture
def isolated_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> TestEnvironment:
    config_dir = tmp_path / ".config" / "slack-mcp"
    monkeypatch.setattr("slack_mcp.policy.config_directory", lambda: config_dir)
    monkeypatch.setattr("slack_mcp.config.config_directory", lambda: config_dir)
    monkeypatch.setattr("slack_mcp.hosts.config_directory", lambda: config_dir)
    monkeypatch.setattr("slack_mcp.cli.config_directory", lambda: config_dir)
    monkeypatch.setattr("slack_mcp.installation.config_directory", lambda: config_dir)

    keyring = MemoryKeyring()
    store = CredentialStore(backend=keyring)
    cred = WorkspaceCredential(
        name=TEST_WORKSPACE_NAME,
        url=TEST_WORKSPACE_URL,
        token=TEST_TOKEN,
        d_cookie=TEST_COOKIE,
        workspace_id=TEST_WORKSPACE_ID,
    )
    ref = store.save(cred)
    ws = WorkspaceSelection(
        workspace_id=TEST_WORKSPACE_ID,
        name=TEST_WORKSPACE_NAME,
        url=TEST_WORKSPACE_URL,
        credential_ref=ref,
    )
    cfg = Config(workspaces=[ws], default_workspace_id=TEST_WORKSPACE_ID)
    save_config(cfg, config_dir / "config.json")
    cache = MetadataCache(path=config_dir / "metadata.sqlite3")
    reader = ReaderService(config=cfg, store=store)
    reader._metadata_cache = cache

    return TestEnvironment(
        config_dir=config_dir,
        config=cfg,
        keyring=keyring,
        store=store,
        cache=cache,
        reader=reader,
        workspace=ws,
        credential=cred,
    )


def auth_ok(
    team_id: str = TEST_WORKSPACE_ID, user_id: str = TEST_USER_ID
) -> dict[str, Any]:
    return {
        "ok": True,
        "team_id": team_id,
        "user_id": user_id,
        "team": TEST_WORKSPACE_NAME,
    }


def make_user(
    user_id: str,
    name: str,
    real_name: str,
    display_name: str = "",
    email: str | None = None,
    title: str | None = None,
    is_bot: bool = False,
    deleted: bool = False,
    tz: str = "America/Denver",
) -> dict[str, Any]:
    profile: dict[str, Any] = {"display_name": display_name or name}
    if email is not None:
        profile["email"] = email
    if title is not None:
        profile["title"] = title
    return {
        "id": user_id,
        "name": name,
        "real_name": real_name,
        "tz": tz,
        "is_bot": is_bot,
        "deleted": deleted,
        "profile": profile,
    }


def make_message(
    ts: str,
    text: str,
    user: str = "U000ALICE",
    channel: str | None = None,
    thread_ts: str | None = None,
    reply_count: int | None = None,
    blocks: list[dict[str, Any]] | None = None,
    attachments: list[dict[str, Any]] | None = None,
    files: list[dict[str, Any]] | None = None,
    reactions: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    msg: dict[str, Any] = {"ts": ts, "user": user, "text": text}
    if channel is not None:
        msg["channel"] = {"id": channel}
    if thread_ts is not None:
        msg["thread_ts"] = thread_ts
    if reply_count is not None:
        msg["reply_count"] = reply_count
    if blocks is not None:
        msg["blocks"] = blocks
    if attachments is not None:
        msg["attachments"] = attachments
    if files is not None:
        msg["files"] = files
    if reactions is not None:
        msg["reactions"] = reactions
    return msg
