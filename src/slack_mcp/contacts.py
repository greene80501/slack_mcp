"""Fast, bulk-hydrated, concurrent workflows for existing DM contacts and activity."""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor, as_completed
from decimal import Decimal
import hashlib
import re
from typing import Any

from slack_mcp.formatting import ts_to_iso
from slack_mcp.metadata import MetadataCache, TTL
from slack_mcp.pages import compact, emit_page
from slack_mcp.policy import ReaderError
from slack_mcp.reader import MAX_RESPONSE, _compact_user, _limit, _redact, _user

STAMP = re.compile(r"[0-9]{1,20}(?:\.[0-9]{1,6})?")
USER = re.compile(r"[UW][A-Z0-9]{1,32}")
CHANNEL = re.compile(r"[CDG][A-Z0-9]{1,32}")


def _activity_metadata(value: dict[str, Any]) -> dict[str, Any]:
    result: dict[str, Any] = {}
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

    def cached(self, kind: str, key: str):
        return self.cache.get(self.scope, kind, key, budget=self.budget)

    def remember(self, kind: str, key: str, value: Any) -> None:
        self.cache.put(self.scope, kind, key, value, budget=self.budget)

    def request(self, method: str, params: dict[str, Any]) -> dict[str, Any]:
        self.budget.check_active()
        return self.client.request(method, params, self.budget)

    def catalog(self) -> None:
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
                bulk_users_cursor="",
                bulk_users_done=False,
            )
        while data["phase"] == "catalog":
            params: dict[str, Any] = {"types": "im", "limit": 100}
            if data["list_cursor"]:
                params["cursor"] = data["list_cursor"]
            response = self.request("conversations.list", params)
            rows = response.get("channels")
            if not isinstance(rows, list) or len(rows) > 1000:
                raise ReaderError("INVALID_RESPONSE")
            by_id = {row["id"]: row for row in data["catalog"]}
            activity_batch: dict[str, dict[str, Any]] = {}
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
                    activity_batch[cid] = activity
            if activity_batch:
                self.cache.put_many(
                    self.scope, "activity", activity_batch, budget=self.budget
                )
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

    def profiles(self) -> None:
        data = self.data
        if data["phase"] != "profiles":
            return
        catalog = data["catalog"]
        needed_uids = [c["user"] for c in catalog if c["user"] not in data["profiles"]]
        # 1. Single batched SQLite read for all needed profiles
        if needed_uids:
            cached_map = self.cache.get_many(
                self.scope, "profile", needed_uids, budget=self.budget
            )
            data["profiles"].update(cached_map)
            needed_uids = [u for u in needed_uids if u not in data["profiles"]]

        # 2. Bulk-hydrate via users.list(limit=200) when >2 profiles are missing (100x fewer HTTP calls!)
        if len(needed_uids) > 2 and not data.get("bulk_users_done"):
            needed_set = set(needed_uids)
            try:
                while needed_set and not data.get("bulk_users_done"):
                    params: dict[str, Any] = {"limit": 200}
                    if data.get("bulk_users_cursor"):
                        params["cursor"] = data["bulk_users_cursor"]
                    resp = self.request("users.list", params)
                    members = resp.get("members")
                    if not isinstance(members, list):
                        break
                    batch: dict[str, dict[str, Any]] = {}
                    for m in members:
                        if isinstance(m, dict) and isinstance(m.get("id"), str):
                            uid = m["id"]
                            if USER.fullmatch(uid):
                                prof = _user(m)
                                batch[uid] = prof
                                if uid in needed_set:
                                    data["profiles"][uid] = prof
                                    needed_set.discard(uid)
                    if batch:
                        self.cache.put_many(
                            self.scope, "profile", batch, budget=self.budget
                        )
                    nxt = (resp.get("response_metadata") or {}).get("next_cursor") or ""
                    data["bulk_users_cursor"] = nxt
                    if not nxt:
                        data["bulk_users_done"] = True
                        self.remember(
                            "users_dir",
                            "complete",
                            {"complete": True, "count": len(batch)},
                        )
            except ReaderError as err:
                if err.code in ("REQUEST_BUDGET_EXCEEDED", "DEADLINE_EXCEEDED"):
                    data["profile_index"] = sum(
                        1 for c in catalog if c["user"] in data["profiles"]
                    )
                    raise
                # Fall back to users.info if users.list is unavailable/restricted
                data["bulk_users_done"] = True
            needed_uids = [u for u in needed_uids if u not in data["profiles"]]

        # 3. Concurrent users.info fallback for any remaining profiles (e.g. external Connect users)
        if needed_uids:
            # Cap batch to remaining budget so we don't spawn futile threads
            def _fetch_one(uid: str) -> tuple[str, dict[str, Any]]:
                val = self.request("users.info", {"user": uid}).get("user")
                if not isinstance(val, dict) or val.get("id") != uid:
                    raise ReaderError("USER_SCOPE_UNVERIFIED")
                return uid, _user(val)

            new_profiles: dict[str, dict[str, Any]] = {}
            budget_err: ReaderError | None = None
            with ThreadPoolExecutor(max_workers=6) as pool:
                i = 0
                while i < len(needed_uids):
                    self.budget.check_active()
                    rem = self.budget.remaining_requests
                    if rem <= 0:
                        budget_err = ReaderError("REQUEST_BUDGET_EXCEEDED")
                        break
                    wave = needed_uids[i : i + min(6, rem)]
                    i += len(wave)
                    futs = [pool.submit(_fetch_one, uid) for uid in wave]
                    for fut in as_completed(futs):
                        try:
                            uid, prof = fut.result()
                            new_profiles[uid] = prof
                            data["profiles"][uid] = prof
                        except ReaderError as err:
                            if err.code in (
                                "REQUEST_BUDGET_EXCEEDED",
                                "DEADLINE_EXCEEDED",
                            ):
                                budget_err = err
                            else:
                                raise
                    if budget_err is not None:
                        break
            if new_profiles:
                self.cache.put_many(
                    self.scope, "profile", new_profiles, budget=self.budget
                )
            data["profile_index"] = sum(
                1 for c in catalog if c["user"] in data["profiles"]
            )
            if budget_err is not None:
                raise budget_err

        data["profile_index"] = len(catalog)
        data["phase"] = "activity" if self.mode == "recent" else "finished"

    def activity(self) -> None:
        data = self.data
        if data["phase"] != "activity":
            return
        catalog = data["catalog"]
        missing_cids = [c["id"] for c in catalog if c["id"] not in data["activities"]]
        # 1. Batched SQLite lookup for all cached activity records
        if missing_cids:
            cached_act = self.cache.get_many(
                self.scope, "activity", missing_cids, budget=self.budget
            )
            data["activities"].update(cached_act)
            missing_cids = [
                cid for cid in missing_cids if cid not in data["activities"]
            ]

        # 2. Direct concurrent conversations.history(limit=1) fallback (skips redundant conversations.info!)
        if missing_cids:

            def _fetch_latest(cid: str) -> tuple[str, dict[str, Any]]:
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
                return cid, {"latest_ts": stamp}

            new_act: dict[str, dict[str, Any]] = {}
            budget_err: ReaderError | None = None
            with ThreadPoolExecutor(max_workers=6) as pool:
                i = 0
                while i < len(missing_cids):
                    self.budget.check_active()
                    rem = self.budget.remaining_requests
                    if rem <= 0:
                        budget_err = ReaderError("REQUEST_BUDGET_EXCEEDED")
                        break
                    wave = missing_cids[i : i + min(6, rem)]
                    i += len(wave)
                    futs = [pool.submit(_fetch_latest, cid) for cid in wave]
                    for fut in as_completed(futs):
                        try:
                            cid, act = fut.result()
                            new_act[cid] = act
                            data["activities"][cid] = act
                        except ReaderError as err:
                            if err.code in (
                                "REQUEST_BUDGET_EXCEEDED",
                                "DEADLINE_EXCEEDED",
                            ):
                                budget_err = err
                            else:
                                raise
                    if budget_err is not None:
                        break
            if new_act:
                self.cache.put_many(self.scope, "activity", new_act, budget=self.budget)
            data["activity_index"] = sum(
                1 for c in catalog if c["id"] in data["activities"]
            )
            if budget_err is not None:
                raise budget_err

        data["activity_index"] = len(catalog)
        data["phase"] = "finished"

    def finish(self) -> None:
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
            row: dict[str, Any] = {
                "conversation_id": conversation["id"],
                "person": _compact_user(person),
            }
            if self.mode == "recent":
                act = dict(self.data["activities"].get(conversation["id"], {}))
                if act.get("latest_ts"):
                    act["latest_iso"] = ts_to_iso(act["latest_ts"])
                row.update(act)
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


def retrieve(
    reader,
    mode: str,
    query: str = "",
    workspace: str = "",
    limit: int = 20,
    cursor: str = "",
    max_requests: int | None = None,
):
    _limit(limit)
    if not isinstance(cursor, str) or len(cursor) > 128:
        raise ReaderError("INVALID_ARGUMENT", field="cursor")
    if mode == "find" and (
        not isinstance(query, str) or not 1 <= len(query.strip()) <= 2000
    ):
        raise ReaderError("INVALID_ARGUMENT", field="person_query")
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
    cred = reader._credential(selected)
    # Explicit bounded scans get a 50-request budget (safe, concurrent, finishes 50+ DMs in 1-2 turns)
    budget = reader._budget(
        selected,
        max_requests=(
            max_requests
            if max_requests is not None
            else (50 if mode == "recent" else 15)
        ),
    )
    budget.check_active()
    client = reader._get_client(selected, cred)
    identity = reader._verify_cached(client, selected, cred, budget)
    if (
        state.verified_user_id is not None
        and state.verified_user_id != identity["user_id"]
    ):
        raise ReaderError("CURSOR_IDENTITY_MISMATCH")
    state.verified_user_id = identity["user_id"]
    scan = ContactScan(reader, selected, identity, client, budget, state, mode, query)
    original_request = scan.request

    def redacted_request(method: str, params: dict[str, Any]) -> dict[str, Any]:
        return _redact(original_request(method, params), (cred.token, cred.d_cookie))

    scan.request = redacted_request  # type: ignore[method-assign]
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
                reader._maybe_invalidate_auth(selected, error)
                raise
            warning = error.code
    state.backend_cursor["http_requests_total"] = (
        state.backend_cursor.get("http_requests_total", 0) + budget.requests_used
    )
    data = state.backend_cursor
    metadata: dict[str, Any] = {
        "workspace_id": selected.workspace_id,
        "conversation_type": "individual_dm",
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
        if error.code != "DEADLINE_EXCEEDED":
            raise
        metadata["warning"] = error.code
    return emit_page(reader._pages, state, limit, MAX_RESPONSE, metadata)
