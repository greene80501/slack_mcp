"""Bounded thread-safe in-memory continuations and linear O(N) wire-budget pagination."""

from __future__ import annotations

from collections import OrderedDict
import copy
from dataclasses import dataclass, field
import json
import secrets
import threading
import time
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
            ).encode("utf-8")
        )
        + 128
    )


def _escaped_json_len(value) -> int:
    """Exact UTF-8 byte contribution of an item inside the JSON-escaped MCP text field."""
    # json.dumps(compact(value)) adds 2 outer quotes; strip them for exact inner escaped delta.
    return len(json.dumps(compact(value), ensure_ascii=False).encode("utf-8")) - 2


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
        self._entries: OrderedDict = OrderedDict()
        self._lock = threading.Lock()

    def fresh(self, scope: str) -> PageState:
        return PageState(scope)

    def _prune_locked(self) -> None:
        now = self._clock()
        for key, (created, _, _) in list(self._entries.items()):
            if now - created >= 900:
                del self._entries[key]

    def ensure_capacity(self) -> None:
        with self._lock:
            self._prune_locked()
            if sum(v[2] for v in self._entries.values()) >= self._max_bytes:
                raise ReaderError("CONTINUATION_MEMORY_FULL")

    def issue(
        self, scope: str, backend_cursor: dict, buffered_items: list[dict]
    ) -> str:
        return self.issue_state(PageState(scope, backend_cursor, buffered_items))

    def issue_state(self, state: PageState) -> str:
        size = len(
            compact(
                {
                    "scope": state.scope,
                    "cursor": state.backend_cursor,
                    "items": state.pending,
                    "seen": state.seen,
                }
            ).encode("utf-8")
        )
        with self._lock:
            self._prune_locked()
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
        with self._lock:
            self._prune_locked()
            item = self._entries.get(handle)
            if item is None:
                raise ReaderError(
                    "CURSOR_EXPIRED_OR_RESTARTED",
                    detail="Continuation cursor expired (15m TTL) or server restarted.",
                    hint="Re-run the query from the beginning without a cursor.",
                )
            if item[1].scope != scope:
                raise ReaderError(
                    "CURSOR_SCOPE_MISMATCH",
                    detail="Cursor does not match the current query/workspace parameters.",
                    hint="Reuse the exact same arguments when passing next_cursor, or omit cursor for a new query.",
                )
            state = copy.deepcopy(item[1])
            state.origin = handle
            return state

    def finish(self, state: PageState) -> None:
        if state.origin:
            with self._lock:
                self._entries.pop(state.origin, None)


def emit_page(
    store: ContinuationStore,
    state: PageState,
    limit: int,
    byte_limit: int,
    metadata: dict,
) -> dict:
    """Linear O(N) wire-budget pagination (incremental byte tracking, exact final check)."""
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
    # Measure empty envelope ONCE, then accumulate exact per-item escaped byte deltas in O(N).
    current_wire = wire_size(result)

    while pending and len(result["items"]) < limit:
        item = pending[0]
        sep = 1 if result["items"] else 0
        delta = _escaped_json_len(item) + sep
        if current_wire + delta <= byte_limit:
            result["items"].append(pending.pop(0))
            current_wire += delta
            continue
        if result["items"]:
            break
        # Single item exceeds byte_limit: binary-search excerpt within budget
        original_bytes = len(compact(item).encode("utf-8"))
        excerpt = {
            k: item[k]
            for k in ("id", "ts", "iso", "user", "author", "channel_id", "permalink")
            if k in item
        }
        text = str(item.get("text", ""))
        excerpt.update(
            text="",
            content_truncated=True,
            original_bytes=original_bytes,
            omitted_fields=list(item.keys())[:16],
        )
        base_excerpt_wire = current_wire + _escaped_json_len(excerpt)
        if base_excerpt_wire > byte_limit:
            raise ReaderError("OUTPUT_BUDGET_TOO_SMALL")
        low, high = 0, len(text)
        while low < high:
            mid = (low + high + 1) // 2
            excerpt["text"] = text[:mid]
            if current_wire + _escaped_json_len(excerpt) <= byte_limit:
                low = mid
            else:
                high = mid - 1
        excerpt["text"] = text[:low]
        result["items"].append(excerpt)
        current_wire += _escaped_json_len(excerpt)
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
