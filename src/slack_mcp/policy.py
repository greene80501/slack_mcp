"""Deny-by-default Slack read policy. No write operations are implemented."""

from __future__ import annotations
import re
import time
from dataclasses import dataclass, field
from enum import StrEnum
from pathlib import Path
from typing import Callable
from contextvars import ContextVar
from threading import Event

CANCELLATION: ContextVar[Event | None] = ContextVar(
    "slack_read_cancellation", default=None
)


class ReaderError(Exception):
    def __init__(self, code: str, retry_after: int | None = None):
        self.code = self.error_code = code
        self.retry_after = retry_after
        super().__init__(code)


class ReadMethod(StrEnum):
    IDENTITY = "auth.test"
    USER = "users.info"
    USERS = "users.list"
    CONVERSATIONS = "conversations.list"
    CONVERSATION = "conversations.info"
    HISTORY = "conversations.history"
    THREAD = "conversations.replies"
    SEARCH = "search.messages"


def config_directory() -> Path:
    return Path.home() / ".config/slack-mcp"


@dataclass
class RequestBudget:
    deadline: float = field(default_factory=lambda: time.monotonic() + 60)
    remaining_requests: int = 10
    pause_path: Path = field(default_factory=lambda: config_directory() / "paused")
    configuration_guard: Callable[[], None] | None = field(default=None, repr=False)
    cancellation: Event | None = field(default_factory=CANCELLATION.get, repr=False)

    def check_active(self) -> None:
        if self.cancellation is not None and self.cancellation.is_set():
            raise ReaderError("CANCELLED")
        if self.pause_path.exists():
            raise ReaderError("PAUSED")
        if self.configuration_guard is not None:
            self.configuration_guard()
        if time.monotonic() >= self.deadline:
            raise ReaderError("DEADLINE_EXCEEDED")

    def check(self) -> None:
        self.check_active()
        if self.remaining_requests <= 0:
            raise ReaderError("REQUEST_BUDGET_EXCEEDED")

    def dispatch(self) -> None:
        self.check()
        self.remaining_requests -= 1

    def wait(self, seconds: int) -> None:
        self.check()
        if seconds < 0 or seconds >= self.deadline - time.monotonic():
            raise ReaderError("RATE_LIMITED", retry_after=max(0, seconds))
        if self.cancellation is None:
            time.sleep(seconds)
        else:
            until = time.monotonic() + seconds
            while time.monotonic() < until:
                self.check()
                self.cancellation.wait(min(0.1, max(0, until - time.monotonic())))
        self.check()


_PARAMETERS = {
    ReadMethod.IDENTITY: set(),
    ReadMethod.USER: {"user"},
    ReadMethod.USERS: {"limit", "cursor", "team_id"},
    ReadMethod.CONVERSATIONS: {
        "types",
        "limit",
        "cursor",
        "exclude_archived",
        "team_id",
    },
    ReadMethod.CONVERSATION: {"channel"},
    ReadMethod.HISTORY: {"channel", "limit", "cursor", "oldest", "latest", "inclusive"},
    ReadMethod.THREAD: {
        "channel",
        "ts",
        "limit",
        "cursor",
        "oldest",
        "latest",
        "inclusive",
    },
    ReadMethod.SEARCH: {
        "query",
        "count",
        "page",
        "cursor",
        "sort",
        "sort_dir",
        "highlight",
        "team_id",
    },
}
_REQUIRED = {
    ReadMethod.USER: {"user"},
    ReadMethod.CONVERSATION: {"channel"},
    ReadMethod.HISTORY: {"channel"},
    ReadMethod.THREAD: {"channel", "ts"},
    ReadMethod.SEARCH: {"query"},
}


def validate(method: str, params: dict) -> ReadMethod:
    try:
        if not isinstance(method, str):
            raise ValueError
        selected = ReadMethod(method)
    except (ValueError, TypeError):
        raise ReaderError("METHOD_NOT_ALLOWED") from None
    if (
        not isinstance(params, dict)
        or set(params) - _PARAMETERS[selected]
        or not _REQUIRED.get(selected, set()) <= set(params)
    ):
        raise ReaderError("INVALID_ARGUMENT")
    for key, value in params.items():
        valid = True
        if key in {"limit", "count"}:
            valid = type(value) is int and 1 <= value <= 100
        elif key == "page":
            valid = type(value) is int and 1 <= value <= 10000
        elif key in {"inclusive", "highlight", "exclude_archived"}:
            valid = type(value) is bool
        elif key in {"channel", "user", "team_id"}:
            prefixes = {"channel": "CDG", "user": "UW", "team_id": "T"}[key]
            valid = (
                isinstance(value, str)
                and re.fullmatch(f"[{prefixes}][A-Z0-9]{{1,32}}", value) is not None
            )
        elif key in {"ts", "oldest", "latest"}:
            valid = (
                isinstance(value, str)
                and re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,6})?", value) is not None
            )
        elif key == "sort":
            valid = value in ("score", "timestamp")
        elif key == "sort_dir":
            valid = value in ("asc", "desc")
        elif key == "types":
            valid = (
                isinstance(value, str)
                and bool(value)
                and set(value.split(","))
                <= {"public_channel", "private_channel", "im", "mpim"}
            )
        elif key == "query":
            valid = isinstance(value, str) and 1 <= len(value.strip()) <= 2000
        elif key == "cursor":
            valid = isinstance(value, str) and len(value) <= 4096
        if not valid:
            raise ReaderError("INVALID_ARGUMENT")
    return selected
