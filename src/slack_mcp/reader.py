"""Identity-verified, pooled, multi-layer cached read operations for all MCP tools."""

from __future__ import annotations

from collections import OrderedDict
import hashlib
import re
import threading
import time
from typing import Any

from slack_mcp.auth import WorkspaceCredential, verify_identity
from slack_mcp.client import SlackClient
from slack_mcp.config import Config, WorkspaceSelection, load_config, select_workspace
from slack_mcp.credential_store import CredentialStore
from slack_mcp.metadata import MetadataCache
from slack_mcp.pages import ContinuationStore, compact, emit_page
from slack_mcp.policy import ReaderError, RequestBudget, validate

MAX_RESPONSE = 200 * 1024
IDENTITY_TTL_SECONDS = 300.0
HOT_READ_TTL_SECONDS = 30.0
_AUTH_ERRORS = frozenset(
    {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"}
)


def _limit(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ReaderError(
            "INVALID_ARGUMENT",
            field="limit",
            detail="limit must be an integer between 1 and 100.",
        )


def _redact(value, secrets):
    if isinstance(value, str):
        for secret in secrets:
            if secret:
                value = value.replace(secret, "[REDACTED]")
        return value
    if isinstance(value, list):
        return [_redact(v, secrets) for v in value]
    if isinstance(value, dict):
        return {k: _redact(v, secrets) for k, v in value.items()}
    return value


def _user(value):
    profile = value.get("profile") or {}
    return {
        k: v
        for k, v in {
            "id": value.get("id", ""),
            "name": value.get("name", ""),
            "real_name": value.get("real_name", ""),
            "display_name": profile.get("display_name", ""),
            "email": profile.get("email"),
            "title": profile.get("title"),
            "tz": value.get("tz", ""),
            "is_bot": value.get("is_bot", False),
            "deleted": value.get("deleted", False),
        }.items()
        if v is not None
    }


def _conversation(value):
    return {
        "id": value.get("id", ""),
        "name": value.get("name", ""),
        "user": value.get("user"),
        "is_im": value.get("is_im", False),
        "is_mpim": value.get("is_mpim", False),
        "is_private": value.get("is_private", False),
        "is_archived": value.get("is_archived", False),
        "num_members": value.get("num_members", 0),
        "created": value.get("created"),
        "topic": (value.get("topic") or {}).get("value", ""),
        "purpose": (value.get("purpose") or {}).get("value", ""),
    }


def _message(value, ws: WorkspaceCredential, channel: str | None):
    channel_info = value.get("channel", {})
    actual = channel_info.get("id") if isinstance(channel_info, dict) else channel_info
    if channel and actual and actual != channel:
        raise ReaderError("CONVERSATION_SCOPE_UNVERIFIED")
    selected = channel or actual
    ts = value.get("ts", "")
    if not isinstance(ts, str) or not re.fullmatch(r"[0-9]{1,20}(?:\.[0-9]{1,6})?", ts):
        raise ReaderError("INVALID_RESPONSE")
    if not isinstance(selected, str) or not re.fullmatch(
        r"[CDG][A-Z0-9]{1,32}", selected
    ):
        raise ReaderError("CONVERSATION_SCOPE_UNVERIFIED")
    stamp = ts.split(".")[0] + (ts.split(".")[1] if "." in ts else "").ljust(6, "0")
    result = {
        k: value[k]
        for k in (
            "user",
            "bot_id",
            "subtype",
            "text",
            "thread_ts",
            "reply_count",
            "edited",
        )
        if k in value
    }
    result.update(
        ts=ts,
        channel_id=selected,
        permalink=ws.url.rstrip("/") + "/archives/" + selected + "/p" + stamp,
    )
    if value.get("blocks"):
        result["blocks"] = value["blocks"]
    if value.get("attachments"):
        result["attachments"] = [
            {k: a[k] for k in ("title", "text", "fallback") if k in a}
            for a in value["attachments"]
        ]
    if value.get("files"):
        result["files"] = [
            {
                k: f[k]
                for k in ("id", "title", "mimetype", "size", "permalink")
                if k in f
            }
            for f in value["files"]
        ]
    if value.get("reactions"):
        result["reactions"] = [
            {k: r[k] for k in ("name", "count") if k in r} for r in value["reactions"]
        ]
    return result


class ReaderService:
    def __init__(
        self,
        config: Config | None = None,
        store: CredentialStore | None = None,
        continuations: ContinuationStore | None = None,
        identity_ttl: float = IDENTITY_TTL_SECONDS,
        hot_read_ttl: float = HOT_READ_TTL_SECONDS,
    ):
        self._config = config
        self._store = store
        self._pages = continuations or ContinuationStore()
        self._verified: dict[str, dict[str, str]] = {}
        self._verified_at: dict[tuple[str, str], tuple[float, dict[str, str]]] = {}
        self._metadata_cache: MetadataCache | None = None
        self._clients: dict[tuple[str, str], SlackClient] = {}
        self._creds: dict[tuple[str, str], WorkspaceCredential] = {}
        self._hot_reads: OrderedDict[str, tuple[float, dict[str, Any]]] = OrderedDict()
        self._lock = threading.RLock()
        self._identity_ttl = identity_ttl
        self._hot_read_ttl = hot_read_ttl

    def _cache(self) -> MetadataCache:
        with self._lock:
            if self._metadata_cache is None:
                self._metadata_cache = MetadataCache()
            return self._metadata_cache

    def _cache_scope(
        self, selected: WorkspaceSelection, identity: dict[str, str]
    ) -> str:
        return hashlib.sha256(
            compact(
                [selected.workspace_id, selected.credential_ref, identity["user_id"]]
            ).encode()
        ).hexdigest()

    def _get_client(
        self, selected: WorkspaceSelection, cred: WorkspaceCredential
    ) -> SlackClient:
        key = (selected.workspace_id, selected.credential_ref)
        with self._lock:
            existing = self._clients.get(key)
            if existing is not None:
                return existing
            # Close any stale client for the same workspace with an old credential_ref
            for old_key in [
                k for k in self._clients if k[0] == selected.workspace_id and k != key
            ]:
                old_client = self._clients.pop(old_key)
                old_client.close()
                self._creds.pop(old_key, None)
                self._verified_at.pop(old_key, None)
            client = SlackClient(cred)
            self._clients[key] = client
            return client

    def _verify_cached(
        self,
        client: SlackClient,
        selected: WorkspaceSelection,
        cred: WorkspaceCredential,
        budget: RequestBudget,
    ) -> dict[str, str]:
        budget.check_active()
        key = (selected.workspace_id, selected.credential_ref)
        now = time.monotonic()
        with self._lock:
            cached = self._verified_at.get(key)
            if cached is not None and (now - cached[0]) < self._identity_ttl:
                return cached[1]
        identity = verify_identity(client, cred, budget)
        with self._lock:
            self._verified[cred.workspace_id] = identity
            self._verified_at[key] = (time.monotonic(), identity)
        return identity

    def _maybe_invalidate_auth(
        self, selected: WorkspaceSelection, error: ReaderError
    ) -> None:
        if error.code in _AUTH_ERRORS:
            key = (selected.workspace_id, selected.credential_ref)
            with self._lock:
                self._verified_at.pop(key, None)
                self._verified.pop(selected.workspace_id, None)

    def _hot_get(self, key: str) -> dict[str, Any] | None:
        if self._hot_read_ttl <= 0:
            return None
        now = time.monotonic()
        with self._lock:
            entry = self._hot_reads.get(key)
            if entry is None:
                return None
            if now - entry[0] >= self._hot_read_ttl:
                self._hot_reads.pop(key, None)
                return None
            self._hot_reads.move_to_end(key)
            return entry[1]

    def _hot_put(self, key: str, value: dict[str, Any]) -> None:
        if self._hot_read_ttl <= 0:
            return
        with self._lock:
            self._hot_reads[key] = (time.monotonic(), value)
            self._hot_reads.move_to_end(key)
            while len(self._hot_reads) > 64:
                self._hot_reads.popitem(last=False)

    def find_conversation(
        self, person_query, workspace="", limit=20, cursor="", max_requests=None
    ):
        from slack_mcp.contacts import retrieve

        return retrieve(
            self,
            "find",
            person_query,
            workspace,
            limit,
            cursor,
            max_requests=max_requests,
        )

    def list_recent_conversations(
        self, workspace="", limit=20, cursor="", max_requests=None
    ):
        from slack_mcp.contacts import retrieve

        return retrieve(
            self,
            "recent",
            "",
            workspace,
            limit,
            cursor,
            max_requests=max_requests,
        )

    def configuration(self):
        return self._config if self._config is not None else load_config()

    def list_workspaces(self):
        cfg = self.configuration()
        return {
            "workspaces": [
                {"workspace_id": w.workspace_id, "name": w.name, "url": w.url}
                for w in cfg.workspaces
            ],
            "default_workspace_id": cfg.default_workspace_id,
        }

    def status(self):
        from slack_mcp.policy import config_directory

        cache_stats = (
            self._metadata_cache.stats() if self._metadata_cache is not None else {}
        )
        return {
            **self.list_workspaces(),
            "configured": bool(self.configuration().workspaces),
            "paused": (config_directory() / "paused").exists(),
            "authentication": (
                "not_checked"
                if not self._verified
                else "identity_verified_in_this_process"
            ),
            "verified_workspace_ids": list(self._verified),
            "cache": cache_stats,
            "transport": "stdio",
            "read_only": True,
        }

    def _selected(self, workspace):
        return select_workspace(self.configuration(), workspace)

    def _credential(self, selected: WorkspaceSelection) -> WorkspaceCredential:
        key = (selected.workspace_id, selected.credential_ref)
        with self._lock:
            cached = self._creds.get(key)
            if cached is not None:
                return cached
        cred = (self._store or CredentialStore()).load(selected)
        with self._lock:
            self._creds[key] = cred
        return cred

    def _budget(self, selected: WorkspaceSelection, max_requests: int = 10):
        def guard():
            try:
                current = select_workspace(self.configuration(), selected.workspace_id)
            except ReaderError:
                raise ReaderError("CONFIGURATION_CHANGED") from None
            if current.credential_ref != selected.credential_ref:
                raise ReaderError("CONFIGURATION_CHANGED")

        return RequestBudget(remaining_requests=max_requests, configuration_guard=guard)

    def _single(self, method, params, workspace, field, project):
        validate(method, params)
        selected = self._selected(workspace)
        cred = self._credential(selected)
        budget = self._budget(selected)
        client = self._get_client(selected, cred)
        identity = self._verify_cached(client, selected, cred, budget)
        scope_hash = self._cache_scope(selected, identity)
        cache = self._cache()

        # Check L1/L2 cache for user profile lookups before hitting Slack!
        if method == "users.info":
            cached_prof = cache.get(
                scope_hash, "profile", params["user"], budget=budget
            )
            if cached_prof is not None:
                return {"workspace_id": cred.workspace_id, "user": cached_prof}

        try:
            data = client.request(method, params, budget)
        except ReaderError as err:
            self._maybe_invalidate_auth(selected, err)
            raise
        source = data.get(field)
        if not isinstance(source, dict):
            raise ReaderError("INVALID_RESPONSE")
        expected = params.get("channel") or params.get("user")
        if source.get("id") != expected:
            raise ReaderError(
                "CONVERSATION_SCOPE_UNVERIFIED"
                if field == "channel"
                else "USER_SCOPE_UNVERIFIED"
            )
        projected = _redact(project(source), (cred.token, cred.d_cookie))
        if method == "users.info":
            cache.put(scope_hash, "profile", params["user"], projected, budget=budget)
        return {
            "workspace_id": cred.workspace_id,
            ("conversation" if field == "channel" else "user"): projected,
        }

    def get_user_info(self, user_id, workspace=""):
        return self._single("users.info", {"user": user_id}, workspace, "user", _user)

    def get_channel_info(self, channel_id, workspace=""):
        return self._single(
            "conversations.info",
            {"channel": channel_id},
            workspace,
            "channel",
            _conversation,
        )

    def _collect(
        self,
        method,
        params,
        workspace,
        limit,
        cursor,
        kind,
        filter_query=None,
        dm_user=None,
    ):
        _limit(limit)
        if not isinstance(cursor, str) or len(cursor) > 128:
            raise ReaderError("INVALID_ARGUMENT", field="cursor")
        if filter_query is not None and (
            not isinstance(filter_query, str)
            or not 1 <= len(filter_query.strip()) <= 2000
        ):
            raise ReaderError("INVALID_ARGUMENT", field="query")
        if dm_user is not None:
            validate("users.info", {"user": dm_user})
        size_key = "count" if method == "search.messages" else "limit"
        validate(method, {**params, size_key: limit})
        selected = self._selected(workspace)
        scope = {"method": method, "workspace_id": selected.workspace_id, **params}
        if method == "conversations.replies":
            scope["thread_ts"] = params["ts"]
        if filter_query is not None:
            scope["person_query"] = filter_query
        if dm_user is not None:
            scope.update(user_id=dm_user, conversation_type="individual_dm")
        scope_key = compact(
            {"request": scope, "credential_generation": selected.credential_ref}
        )
        state = (
            self._pages.consume(cursor, scope_key)
            if cursor
            else self._pages.fresh(scope_key)
        )
        self._pages.ensure_capacity()
        cred = self._credential(selected)
        budget = self._budget(selected)
        client = self._get_client(selected, cred)
        identity = self._verify_cached(client, selected, cred, budget)
        if (
            state.verified_user_id is not None
            and state.verified_user_id != identity["user_id"]
        ):
            raise ReaderError("CURSOR_IDENTITY_MISMATCH")
        state.verified_user_id = identity["user_id"]

        cache_scope = self._cache_scope(selected, identity)
        cache = self._cache()

        # Fast-path L1/L2 cache hit for fresh (non-cursor) calls
        if not cursor:
            if method == "conversations.list" and dm_user is None:
                cached_ch = cache.get(
                    cache_scope, "channels", params.get("types", ""), budget=budget
                )
                if cached_ch is not None:
                    state.pending = list(cached_ch)
                    state.done = True
            elif method == "users.list" and filter_query is not None:
                if cache.get(cache_scope, "users_dir", "complete", budget=budget):
                    all_users = cache.get_all_kind(
                        cache_scope, "profile", budget=budget
                    )
                    target = filter_query.casefold()
                    state.pending = [
                        u
                        for u in all_users.values()
                        if any(
                            target in str(u.get(k, "")).casefold()
                            for k in (
                                "id",
                                "name",
                                "real_name",
                                "display_name",
                                "email",
                            )
                        )
                    ]
                    state.done = True
            elif method in ("conversations.history", "conversations.replies"):
                hot_key = f"{scope_key}:{limit}"
                hot = self._hot_get(hot_key)
                if hot is not None:
                    return hot

        warning = None
        collected_all_for_cache: list[dict[str, Any]] = []
        while len(state.pending) < limit and not state.done:
            try:
                budget.check()
            except ReaderError as error:
                if error.code not in ("REQUEST_BUDGET_EXCEEDED", "DEADLINE_EXCEEDED"):
                    raise
                warning = error.code
                break
            fetch_size = 200 if method == "users.list" else limit
            request_params = {**params, size_key: fetch_size, **state.backend_cursor}
            previous = compact(state.backend_cursor)
            try:
                data = client.request(method, request_params, budget)
            except ReaderError as err:
                self._maybe_invalidate_auth(selected, err)
                raise
            first_page = not state.seen
            if method == "search.messages":
                collection = data.get("messages")
                if not isinstance(collection, dict):
                    raise ReaderError("INVALID_RESPONSE")
                raw = collection.get("matches", [])
                total = collection.get("total")
                if type(total) is int:
                    state.total = total
                paging = collection.get("paging") or collection.get("pagination") or {}
                current = request_params.get("page", 1)
                pages = paging.get("pages", paging.get("page_count"))
                backend_count = request_params["count"]
                if type(pages) is not int:
                    pages = (
                        (total + backend_count - 1) // backend_count
                        if type(total) is int
                        else current
                    )
                next_params = (
                    {"page": current + 1, "count": backend_count}
                    if current < pages
                    else {}
                )
                if data.get("query") is not None and data["query"] != params["query"]:
                    raise ReaderError("SEARCH_SCOPE_UNVERIFIED")
            else:
                key = (
                    "members"
                    if method == "users.list"
                    else ("channels" if method == "conversations.list" else "messages")
                )
                raw = data.get(key, [])
                next_value = (data.get("response_metadata") or {}).get("next_cursor")
                next_params = {"cursor": next_value} if next_value else {}
                if data.get("has_more") and not next_value:
                    if method == "conversations.history" and raw:
                        next_params = {"latest": raw[-1]["ts"], "inclusive": False}
                    else:
                        raise ReaderError("BACKEND_CONTINUATION_UNAVAILABLE")
            if not isinstance(raw, list) or any(not isinstance(v, dict) for v in raw):
                raise ReaderError("INVALID_RESPONSE")
            if (
                method == "conversations.replies"
                and first_page
                and raw
                and raw[0].get("ts") != params["ts"]
            ):
                raise ReaderError("THREAD_SCOPE_UNVERIFIED")
            items = []
            user_cache_batch: dict[str, dict[str, Any]] = {}
            for value in raw:
                if kind == "users":
                    item = _redact(_user(value), (cred.token, cred.d_cookie))
                    if item.get("id"):
                        user_cache_batch[item["id"]] = item
                    if filter_query is not None:
                        target = filter_query.casefold()
                        if not any(
                            target in str(item.get(k, "")).casefold()
                            for k in (
                                "id",
                                "name",
                                "real_name",
                                "display_name",
                                "email",
                            )
                        ):
                            continue
                elif kind == "conversations":
                    item = _redact(_conversation(value), (cred.token, cred.d_cookie))
                    if dm_user is not None and (
                        item["is_im"] is not True or item["user"] != dm_user
                    ):
                        continue
                else:
                    if method == "conversations.replies" and value.get(
                        "thread_ts"
                    ) not in (None, params["ts"]):
                        raise ReaderError("THREAD_SCOPE_UNVERIFIED")
                    item = _redact(
                        _message(value, cred, params.get("channel")),
                        (cred.token, cred.d_cookie),
                    )
                items.append(item)
            if user_cache_batch:
                cache.put_many(cache_scope, "profile", user_cache_batch, budget=budget)
            if method == "conversations.list" and dm_user is None and not cursor:
                collected_all_for_cache.extend(items)
            state.pending.extend(items)
            state.seen.append(previous)
            if next_params and compact(next_params) in state.seen:
                raise ReaderError("REPEATED_CURSOR")
            state.backend_cursor = next_params
            state.done = not next_params

        if state.done and not cursor:
            if (
                method == "conversations.list"
                and dm_user is None
                and collected_all_for_cache
            ):
                cache.put(
                    cache_scope,
                    "channels",
                    params.get("types", ""),
                    collected_all_for_cache,
                    budget=budget,
                )
            elif method == "users.list":
                cache.put(
                    cache_scope,
                    "users_dir",
                    "complete",
                    {"complete": True, "count": len(state.pending)},
                    budget=budget,
                )

        order = (
            "relevance"
            if params.get("sort") == "score"
            else (
                params.get("sort_dir")
                if method == "search.messages"
                else (
                    "oldest_first"
                    if method == "conversations.replies"
                    else (
                        "newest_first"
                        if method == "conversations.history"
                        else "backend_order"
                    )
                )
            )
        )
        metadata = {"workspace_id": cred.workspace_id, "scope": scope, "order": order}
        if warning:
            metadata["warning"] = warning
        page = emit_page(self._pages, state, limit, MAX_RESPONSE, metadata)
        if (
            not cursor
            and page["complete"]
            and method in ("conversations.history", "conversations.replies")
        ):
            self._hot_put(f"{scope_key}:{limit}", page)
        return page

    def list_users(self, workspace="", limit=50, cursor=""):
        return self._collect("users.list", {}, workspace, limit, cursor, "users")

    def find_users(self, query, workspace="", limit=50, cursor=""):
        return self._collect(
            "users.list", {}, workspace, limit, cursor, "users", filter_query=query
        )

    def list_channels(
        self, workspace="", types="public_channel,private_channel", limit=50, cursor=""
    ):
        return self._collect(
            "conversations.list",
            {"types": types},
            workspace,
            limit,
            cursor,
            "conversations",
        )

    def resolve_existing_conversations(
        self, user_id, workspace="", limit=50, cursor=""
    ):
        return self._collect(
            "conversations.list",
            {"types": "im"},
            workspace,
            limit,
            cursor,
            "conversations",
            dm_user=user_id,
        )

    def get_channel_history(
        self, channel_id, workspace="", limit=50, oldest="", latest="", cursor=""
    ):
        params = {"channel": channel_id, "inclusive": False}
        if oldest:
            params["oldest"] = oldest
        if latest:
            params["latest"] = latest
        return self._collect(
            "conversations.history", params, workspace, limit, cursor, "messages"
        )

    def get_thread(self, channel_id, thread_ts, workspace="", limit=50, cursor=""):
        return self._collect(
            "conversations.replies",
            {"channel": channel_id, "ts": thread_ts},
            workspace,
            limit,
            cursor,
            "messages",
        )

    def search_messages(
        self, query, workspace="", limit=50, sort="score", sort_dir="desc", cursor=""
    ):
        return self._collect(
            "search.messages",
            {"query": query, "sort": sort, "sort_dir": sort_dir},
            workspace,
            limit,
            cursor,
            "messages",
        )
