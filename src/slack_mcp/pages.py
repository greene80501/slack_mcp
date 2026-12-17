"""Bounded in-memory continuations; no message bodies are persisted."""

from __future__ import annotations
import copy
import json
import secrets
import time
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import Callable
from slack_mcp.policy import ReaderError


def compact(value) -> str:
    return json.dumps(value, ensure_ascii=False, separators=(",", ":"))


def wire_size(value) -> int:
    # Account for text escaping in MCP's content envelope, with protocol headroom.
    return (
        len(
            compact(
                {
                    "content": [{"type": "text", "text": compact(value)}],
                    "isError": False,
                }
            ).encode()
        )
        + 128
    )


@dataclass
class PageState:
    scope: str
    backend_cursor: dict = field(default_factory=dict)
    pending: list[dict] = field(default_factory=list)
    done: bool = False
    seen: list[str] = field(default_factory=list)
    origin: str | None = None
    total: int | None = None
    verified_user_id: str | None = None


class ContinuationStore:
    def __init__(
        self,
        clock: Callable[[], float] = time.monotonic,
        max_bytes: int = 16 * 1024 * 1024,
    ):
        self._clock = clock
        self._max_bytes = max_bytes
        self._entries = OrderedDict()

    def fresh(self, scope: str) -> PageState:
        return PageState(scope)

    def _prune(self):
        now = self._clock()
        for key, (created, _, _) in list(self._entries.items()):
            if now - created >= 900:
                del self._entries[key]

    def ensure_capacity(self):
        self._prune()
        if sum(v[2] for v in self._entries.values()) >= self._max_bytes:
            raise ReaderError("CONTINUATION_MEMORY_FULL")

    def issue(
        self, scope: str, backend_cursor: dict, buffered_items: list[dict]
    ) -> str:
        return self.issue_state(PageState(scope, backend_cursor, buffered_items))

    def issue_state(self, state: PageState) -> str:
        self._prune()
        size = len(
            compact(
                {
                    "scope": state.scope,
                    "cursor": state.backend_cursor,
                    "items": state.pending,
                    "seen": state.seen,
                }
            ).encode()
        )
        used = sum(v[2] for key, v in self._entries.items() if key != state.origin)
        if size + used > self._max_bytes:
            raise ReaderError("CONTINUATION_MEMORY_FULL")
        handle = secrets.token_urlsafe(24)
        stored = copy.deepcopy(state)
        stored.origin = None
        self._entries[handle] = (self._clock(), stored, size)
        if state.origin:
            self._entries.pop(state.origin, None)
        while len(self._entries) > 128:
            self._entries.popitem(last=False)
        return handle

    def consume(self, handle: str, scope: str) -> PageState:
        self._prune()
        item = self._entries.get(handle)
        if item is None:
            raise ReaderError("CURSOR_EXPIRED_OR_RESTARTED")
        if item[1].scope != scope:
            raise ReaderError("CURSOR_SCOPE_MISMATCH")
        state = copy.deepcopy(item[1])
        state.origin = handle
        return state

    def finish(self, state: PageState):
        if state.origin:
            self._entries.pop(state.origin, None)


def emit_page(
    store: ContinuationStore,
    state: PageState,
    limit: int,
    byte_limit: int,
    metadata: dict,
) -> dict:
    result = {
        **metadata,
        "items": [],
        "next_cursor": "x" * 32,
        "complete": False,
        "truncated": False,
    }
    if state.total is not None:
        result["total"] = state.total
    pending = list(state.pending)
    shortened = False
    while pending and len(result["items"]) < limit:
        item = pending[0]
        candidate = {**result, "items": result["items"] + [item]}
        if wire_size(candidate) <= byte_limit:
            result["items"].append(pending.pop(0))
            continue
        if result["items"]:
            break
        original_bytes = len(compact(item).encode())
        excerpt = {
            k: item[k]
            for k in ("id", "ts", "user", "channel_id", "permalink")
            if k in item
        }
        text = str(item.get("text", ""))
        excerpt.update(
            text="",
            content_truncated=True,
            original_bytes=original_bytes,
            omitted_fields=list(item.keys())[:16],
        )
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            excerpt["text"] = text[:mid]
            if wire_size({**result, "items": [excerpt]}) <= byte_limit:
                low = mid
            else:
                high = mid - 1
        excerpt["text"] = text[:low]
        if wire_size({**result, "items": [excerpt]}) > byte_limit:
            raise ReaderError("OUTPUT_BUDGET_TOO_SMALL")
        result["items"].append(excerpt)
        pending.pop(0)
        shortened = True
    state.pending = pending
    complete = state.done and not pending
    result["complete"] = complete
    result["truncated"] = shortened or not complete
    result["next_cursor"] = None if complete else "x" * 32
    if wire_size(result) > byte_limit:
        raise ReaderError("OUTPUT_BUDGET_TOO_SMALL")
    if complete:
        store.finish(state)
    else:
        result["next_cursor"] = store.issue_state(state)
    return result
