"""Identity-verified, bounded read operations used by all MCP tools."""

from __future__ import annotations
import re
from dataclasses import asdict
from typing import Any
from slack_mcp.auth import WorkspaceCredential, verify_identity
from slack_mcp.client import SlackClient
from slack_mcp.config import Config, load_config, select_workspace
from slack_mcp.credential_store import CredentialStore
from slack_mcp.pages import ContinuationStore, PageState, compact, emit_page
from slack_mcp.policy import ReaderError, RequestBudget, validate

MAX_RESPONSE = 200 * 1024


def _limit(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ReaderError("INVALID_ARGUMENT")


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
    # These are data only; no attachment URLs are fetched and no interactive blocks are executed.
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
    ):
        self._config = config
        self._store = store
        self._pages = continuations or ContinuationStore()
        self._verified = {}
        self._metadata_cache = None

    def find_conversation(self, person_query, workspace="", limit=20, cursor=""):
        from slack_mcp.contacts import retrieve

        return retrieve(self, "find", person_query, workspace, limit, cursor)

    def list_recent_conversations(self, workspace="", limit=20, cursor=""):
        from slack_mcp.contacts import retrieve

        return retrieve(self, "recent", "", workspace, limit, cursor)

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
            "transport": "stdio",
            "read_only": True,
        }

    def _selected(self, workspace):
        return select_workspace(self.configuration(), workspace)

    def _credential(self, selected):
        return (self._store or CredentialStore()).load(selected)

    def _budget(self, selected):
        def guard():
            try:
                current = select_workspace(self.configuration(), selected.workspace_id)
            except ReaderError:
                raise ReaderError("CONFIGURATION_CHANGED") from None
            if current.credential_ref != selected.credential_ref:
                raise ReaderError("CONFIGURATION_CHANGED")

        return RequestBudget(configuration_guard=guard)

    def _single(self, method, params, workspace, field, project):
        validate(method, params)
        selected = self._selected(workspace)
        cred = self._credential(selected)
        budget = self._budget(selected)
        with SlackClient(cred) as client:
            identity = verify_identity(client, cred, budget)
            self._verified[cred.workspace_id] = identity
            data = client.request(method, params, budget)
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
        result = {
            "workspace_id": cred.workspace_id,
            ("conversation" if field == "channel" else "user"): project(source),
        }
        return _redact(result, (cred.token, cred.d_cookie))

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
            raise ReaderError("INVALID_ARGUMENT")
        if filter_query is not None and (
            not isinstance(filter_query, str)
            or not 1 <= len(filter_query.strip()) <= 2000
        ):
            raise ReaderError("INVALID_ARGUMENT")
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
        warning = None
        with SlackClient(cred) as client:
            identity = verify_identity(client, cred, budget)
            if (
                state.verified_user_id is not None
                and state.verified_user_id != identity["user_id"]
            ):
                raise ReaderError("CURSOR_IDENTITY_MISMATCH")
            state.verified_user_id = identity["user_id"]
            self._verified[cred.workspace_id] = identity
            while len(state.pending) < limit and not state.done:
                try:
                    budget.check()
                except ReaderError as error:
                    if error.code not in (
                        "REQUEST_BUDGET_EXCEEDED",
                        "DEADLINE_EXCEEDED",
                    ):
                        raise
                    warning = error.code
                    break
                request_params = {**params, size_key: limit, **state.backend_cursor}
                previous = compact(state.backend_cursor)
                data = client.request(method, request_params, budget)
                first_page = not state.seen
                if method == "search.messages":
                    collection = data.get("messages")
                    if not isinstance(collection, dict):
                        raise ReaderError("INVALID_RESPONSE")
                    raw = collection.get("matches", [])
                    total = collection.get("total")
                    if type(total) is int:
                        state.total = total
                    paging = (
                        collection.get("paging") or collection.get("pagination") or {}
                    )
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
                    if (
                        data.get("query") is not None
                        and data["query"] != params["query"]
                    ):
                        raise ReaderError("SEARCH_SCOPE_UNVERIFIED")
                else:
                    key = (
                        "members"
                        if method == "users.list"
                        else (
                            "channels" if method == "conversations.list" else "messages"
                        )
                    )
                    raw = data.get(key, [])
                    next_value = (data.get("response_metadata") or {}).get(
                        "next_cursor"
                    )
                    next_params = {"cursor": next_value} if next_value else {}
                    if data.get("has_more") and not next_value:
                        if method == "conversations.history" and raw:
                            next_params = {"latest": raw[-1]["ts"], "inclusive": False}
                        else:
                            raise ReaderError("BACKEND_CONTINUATION_UNAVAILABLE")
                if not isinstance(raw, list) or any(
                    not isinstance(v, dict) for v in raw
                ):
                    raise ReaderError("INVALID_RESPONSE")
                if (
                    method == "conversations.replies"
                    and first_page
                    and raw
                    and raw[0].get("ts") != params["ts"]
                ):
                    raise ReaderError("THREAD_SCOPE_UNVERIFIED")
                items = []
                for value in raw:
                    if kind == "users":
                        item = _user(value)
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
                        item = _conversation(value)
                        if dm_user is not None and (
                            item["is_im"] is not True or item["user"] != dm_user
                        ):
                            continue
                    else:
                        if method == "conversations.replies" and value.get(
                            "thread_ts"
                        ) not in (None, params["ts"]):
                            raise ReaderError("THREAD_SCOPE_UNVERIFIED")
                        item = _message(value, cred, params.get("channel"))
                    items.append(_redact(item, (cred.token, cred.d_cookie)))
                state.pending.extend(items)
                state.seen.append(previous)
                if next_params and compact(next_params) in state.seen:
                    raise ReaderError("REPEATED_CURSOR")
                state.backend_cursor = next_params
                state.done = not next_params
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
        return emit_page(self._pages, state, limit, MAX_RESPONSE, metadata)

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
