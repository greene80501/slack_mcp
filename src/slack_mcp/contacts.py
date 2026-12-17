"""Bounded workflows for existing DM contacts and latest-message activity."""

from __future__ import annotations

from decimal import Decimal
import hashlib
import re

from slack_mcp.auth import verify_identity
from slack_mcp.client import SlackClient
from slack_mcp.metadata import MetadataCache, TTL
from slack_mcp.pages import compact, emit_page
from slack_mcp.policy import ReaderError
from slack_mcp.reader import MAX_RESPONSE, _limit, _redact, _user

STAMP = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,6})?")
USER = re.compile(r"[UW][A-Z0-9]{1,32}")
CHANNEL = re.compile(r"[CDG][A-Z0-9]{1,32}")


def _activity_metadata(value):
    result = {}
    latest = value.get("latest")
    stamp = latest.get("ts") if isinstance(latest, dict) else latest
    if isinstance(stamp, str) and STAMP.fullmatch(stamp):
        result["latest_ts"] = stamp
    read = value.get("last_read")
    if isinstance(read, str) and STAMP.fullmatch(read):
        result["last_read"] = read
    unread = value.get("unread_count")
    if type(unread) is int and unread >= 0:
        result["unread_count"] = unread
    if type(value.get("is_open")) is bool:
        result["is_open"] = value["is_open"]
    return result


class ContactScan:
    def __init__(self, reader, selected, identity, client, budget, state, mode, query):
        self.reader, self.selected, self.identity = reader, selected, identity
        self.client, self.budget, self.state = client, budget, state
        self.mode, self.query = mode, query
        if reader._metadata_cache is None:
            reader._metadata_cache = MetadataCache()
        self.cache = reader._metadata_cache
        self.scope = hashlib.sha256(
            compact(
                [selected.workspace_id, selected.credential_ref, identity["user_id"]]
            ).encode()
        ).hexdigest()
        self.data = state.backend_cursor

    def cached(self, kind, key):
        return self.cache.get(self.scope, kind, key, budget=self.budget)

    def remember(self, kind, key, value):
        self.cache.put(self.scope, kind, key, value, budget=self.budget)

    def request(self, method, params):
        self.budget.check_active()
        return self.client.request(method, params, self.budget)

    def catalog(self):
        data = self.data
        if "phase" not in data:
            cached = self.cached("catalog", "individual_dms")
            data.update(
                phase="profiles" if cached is not None else "catalog",
                catalog=cached or [],
                profile_index=0,
                activity_index=0,
                profiles={},
                activities={},
                list_cursor="",
                seen_cursors=[],
            )
        while data["phase"] == "catalog":
            params = {"types": "im", "limit": 100}
            if data["list_cursor"]:
                params["cursor"] = data["list_cursor"]
            response = self.request("conversations.list", params)
            rows = response.get("channels")
            if not isinstance(rows, list) or len(rows) > 1000:
                raise ReaderError("INVALID_RESPONSE")
            by_id = {row["id"]: row for row in data["catalog"]}
            for row in rows:
                if not isinstance(row, dict) or row.get("is_im") is not True:
                    raise ReaderError("CONVERSATION_SCOPE_UNVERIFIED")
                cid, uid = row.get("id"), row.get("user")
                if (
                    not isinstance(cid, str)
                    or not CHANNEL.fullmatch(cid)
                    or not isinstance(uid, str)
                    or not USER.fullmatch(uid)
                ):
                    raise ReaderError("CONVERSATION_SCOPE_UNVERIFIED")
                if cid in by_id and by_id[cid]["user"] != uid:
                    raise ReaderError("CONVERSATION_SCOPE_UNVERIFIED")
                by_id[cid] = {"id": cid, "user": uid, "is_im": True}
                activity = _activity_metadata(row)
                if "latest_ts" in activity:
                    self.remember("activity", cid, activity)
            if len(by_id) > 5000:
                raise ReaderError("CONTACT_INDEX_TOO_LARGE")
            data["catalog"] = list(by_id.values())
            next_cursor = (response.get("response_metadata") or {}).get(
                "next_cursor"
            ) or ""
            if not isinstance(next_cursor, str) or len(next_cursor) > 4096:
                raise ReaderError("INVALID_RESPONSE")
            if next_cursor and next_cursor in data["seen_cursors"]:
                raise ReaderError("REPEATED_CURSOR")
            data["seen_cursors"].append(next_cursor)
            data["list_cursor"] = next_cursor
            if not next_cursor:
                self.remember("catalog", "individual_dms", data["catalog"])
                data["phase"] = "profiles"
        if self.query and USER.fullmatch(self.query):
            data["catalog"] = [c for c in data["catalog"] if c["user"] == self.query]

    def profiles(self):
        data = self.data
        while data["phase"] == "profiles" and data["profile_index"] < len(
            data["catalog"]
        ):
            self.budget.check_active()
            conversation = data["catalog"][data["profile_index"]]
            uid = conversation["user"]
            profile = self.cached("profile", uid)
            if profile is None:
                value = self.request("users.info", {"user": uid}).get("user")
                if not isinstance(value, dict) or value.get("id") != uid:
                    raise ReaderError("USER_SCOPE_UNVERIFIED")
                profile = _user(value)
                self.remember("profile", uid, profile)
            data["profiles"][uid] = profile
            data["profile_index"] += 1
        if data["phase"] == "profiles":
            data["phase"] = "activity" if self.mode == "recent" else "finished"

    def activity(self):
        data = self.data
        while data["phase"] == "activity" and data["activity_index"] < len(
            data["catalog"]
        ):
            self.budget.check_active()
            conversation = data["catalog"][data["activity_index"]]
            cid = conversation["id"]
            activity = self.cached("activity", cid)
            if activity is None:
                probe = data.get("activity_probe")
                activity = (
                    probe["metadata"]
                    if probe and probe.get("conversation_id") == cid
                    else None
                )
                if activity is None:
                    value = self.request("conversations.info", {"channel": cid}).get(
                        "channel"
                    )
                    if (
                        not isinstance(value, dict)
                        or value.get("id") != cid
                        or value.get("is_im") is not True
                        or value.get("user") != conversation["user"]
                    ):
                        raise ReaderError("CONVERSATION_SCOPE_UNVERIFIED")
                    activity = _activity_metadata(value)
                    data["activity_probe"] = {
                        "conversation_id": cid,
                        "metadata": activity,
                    }
                if "latest_ts" not in activity:
                    response = self.request(
                        "conversations.history", {"channel": cid, "limit": 1}
                    )
                    messages = response.get("messages")
                    if not isinstance(messages, list) or (
                        not messages and response.get("has_more")
                    ):
                        raise ReaderError("INVALID_RESPONSE")
                    stamp = None
                    if messages:
                        first = messages[0]
                        stamp = first.get("ts") if isinstance(first, dict) else None
                        if not isinstance(stamp, str) or not STAMP.fullmatch(stamp):
                            raise ReaderError("INVALID_RESPONSE")
                    activity["latest_ts"] = stamp
                self.remember("activity", cid, activity)
            data.pop("activity_probe", None)
            data["activities"][cid] = activity
            data["activity_index"] += 1
        if data["phase"] == "activity":
            data["phase"] = "finished"

    def finish(self):
        rows = []
        for conversation in self.data["catalog"]:
            person = self.data["profiles"].get(conversation["user"])
            if person is None:
                continue
            if self.query and not USER.fullmatch(self.query):
                terms = self.query.casefold().split()
                fields = [
                    str(person.get(k, "")).casefold()
                    for k in ("name", "real_name", "display_name", "email")
                ]
                if not any(all(term in field for term in terms) for field in fields):
                    continue
            row = {"conversation_id": conversation["id"], "person": person}
            if self.mode == "recent":
                row.update(self.data["activities"][conversation["id"]])
            rows.append(row)
        if self.mode == "recent":
            rows.sort(
                key=lambda x: (
                    Decimal(x["latest_ts"]) if x.get("latest_ts") else Decimal(-1),
                    x["conversation_id"],
                ),
                reverse=True,
            )
        self.data["result_count"] = len(rows)
        self.state.pending = rows
        self.state.done = True


def retrieve(reader, mode, query="", workspace="", limit=20, cursor=""):
    _limit(limit)
    if not isinstance(cursor, str) or len(cursor) > 128:
        raise ReaderError("INVALID_ARGUMENT")
    if mode == "find" and (
        not isinstance(query, str) or not 1 <= len(query.strip()) <= 2000
    ):
        raise ReaderError("INVALID_ARGUMENT")
    query = " ".join(query.split())
    selected = reader._selected(workspace)
    scope = compact(
        {
            "operation": mode,
            "query": query,
            "workspace_id": selected.workspace_id,
            "credential_generation": selected.credential_ref,
        }
    )
    state = (
        reader._pages.consume(cursor, scope) if cursor else reader._pages.fresh(scope)
    )
    reader._pages.ensure_capacity()
    cred, budget = reader._credential(selected), reader._budget(selected)
    budget.check_active()
    with SlackClient(cred) as client:
        identity = verify_identity(client, cred, budget)
        if (
            state.verified_user_id is not None
            and state.verified_user_id != identity["user_id"]
        ):
            raise ReaderError("CURSOR_IDENTITY_MISMATCH")
        state.verified_user_id = identity["user_id"]
        reader._verified[cred.workspace_id] = identity
        scan = ContactScan(
            reader, selected, identity, client, budget, state, mode, query
        )
        # Redact before either a cache write or a continuation can retain source fields.
        original_request = scan.request

        def redacted_request(method, params):
            return _redact(
                original_request(method, params), (cred.token, cred.d_cookie)
            )

        scan.request = redacted_request
        warning = None
        if not state.done:
            try:
                scan.catalog()
                scan.profiles()
                scan.activity()
                budget.check_active()
                scan.finish()
            except ReaderError as error:
                if error.code not in ("REQUEST_BUDGET_EXCEEDED", "DEADLINE_EXCEEDED"):
                    raise
                warning = error.code
        state.backend_cursor["http_requests_total"] = (
            state.backend_cursor.get("http_requests_total", 0)
            + 10
            - budget.remaining_requests
        )
    data = state.backend_cursor
    metadata = {
        "workspace_id": selected.workspace_id,
        "conversation_type": "individual_dm",
        "cache_ttl_seconds": TTL.copy(),
        "activity_snapshot": "observed_during_scan_not_atomic",
        "activity_basis": "slack_latest_metadata_or_top_level_history",
        "coverage": {
            "catalog_complete": data.get("phase")
            in {"profiles", "activity", "finished"},
            "profiles_checked": data.get("profile_index", 0),
            "conversations": len(data.get("catalog", [])),
            "activity_complete": mode == "recent" and state.done,
            "http_requests_total": data["http_requests_total"],
        },
    }
    if mode == "find":
        count = data.get("result_count", 0)
        metadata["resolution"] = (
            "incomplete"
            if not state.done
            else (
                "not_found" if count == 0 else "unique" if count == 1 else "ambiguous"
            )
        )
    else:
        metadata["order"] = "latest_message_desc" if state.done else "not_yet_sorted"
    if warning:
        metadata["warning"] = warning
    try:
        budget.check_active()
    except ReaderError as error:
        # A deadline stops retrieval, but must not discard its resumable progress.
        # check_active still enforces cancellation, pause and configuration first.
        if error.code != "DEADLINE_EXCEEDED":
            raise
        metadata["warning"] = error.code
    return emit_page(reader._pages, state, limit, MAX_RESPONSE, metadata)
