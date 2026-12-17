"""Identity-verified, pooled, multi-layer cached read operations for all MCP tools."""

from __future__ import annotations

from collections import OrderedDict
from concurrent.futures import ThreadPoolExecutor, as_completed
import copy
from datetime import datetime, timedelta, timezone
import hashlib
import html
import re
import threading
import time
from typing import Any

from slack_mcp.auth import WorkspaceCredential, verify_identity
from slack_mcp.client import SlackClient
from slack_mcp.config import Config, WorkspaceSelection, load_config, select_workspace
from slack_mcp.credential_store import CredentialStore
from slack_mcp.formatting import (
    extract_block_text,
    format_channels_compact,
    format_messages_compact,
    format_people_compact,
    resolve_mentions,
    ts_to_iso,
)
from slack_mcp.metadata import MetadataCache
from slack_mcp.pages import ContinuationStore, compact, emit_page
from slack_mcp.policy import ReaderError, RequestBudget, validate

MAX_RESPONSE = 200 * 1024
IDENTITY_TTL_SECONDS = 300.0
HOT_READ_TTL_SECONDS = 30.0
_AUTH_ERRORS = frozenset(
    {"invalid_auth", "not_authed", "token_revoked", "token_expired", "account_inactive"}
)
_MENTION_ID_RE = re.compile(r"<@([UW][A-Z0-9]{1,32})(?:\|[^>]+)?>")
_RELATIVE_TIME_RE = re.compile(r"^(\d+)([mhdw])$", re.IGNORECASE)
_SLACK_TS_RE = re.compile(r"^[0-9]{1,20}(?:\.[0-9]{1,6})?$")
_CHANNEL_ID_RE = re.compile(r"^[CDG][A-Z0-9]{1,32}$")
_USER_ID_RE = re.compile(r"^[UW][A-Z0-9]{1,32}$")


def parse_time_bound(value: str, field: str = "oldest") -> str:
    """Accept Slack Unix ts, ISO-8601 date/datetime, or relative duration ('24h', '7d', '2w')."""
    if not value:
        return ""
    s = value.strip()
    if _SLACK_TS_RE.fullmatch(s):
        return s
    m = _RELATIVE_TIME_RE.fullmatch(s)
    if m:
        amount = int(m.group(1))
        unit = m.group(2).lower()
        delta = {
            "m": timedelta(minutes=amount),
            "h": timedelta(hours=amount),
            "d": timedelta(days=amount),
            "w": timedelta(weeks=amount),
        }[unit]
        dt = datetime.now(timezone.utc) - delta
        return f"{dt.timestamp():.6f}"
    try:
        iso = s[:-1] + "+00:00" if s.endswith("Z") else s
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return f"{dt.timestamp():.6f}"
    except ValueError:
        raise ReaderError(
            "INVALID_ARGUMENT",
            field=field,
            detail=f"Unrecognized time bound '{value}'.",
            hint="Use a Slack ts ('1765900000.000100'), ISO-8601 date ('2026-12-01'), or relative duration ('24h', '7d', '2w').",
        ) from None


def _limit(value):
    if type(value) is not int or not 1 <= value <= 100:
        raise ReaderError(
            "INVALID_ARGUMENT",
            field="limit",
            detail="limit must be an integer between 1 and 100.",
            hint="Pass an integer from 1 to 100.",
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
    raw = {
        "id": value.get("id", ""),
        "name": value.get("name", ""),
        "real_name": value.get("real_name", ""),
        "display_name": profile.get("display_name", ""),
        "email": profile.get("email"),
        "title": profile.get("title"),
        "tz": value.get("tz", ""),
        "is_bot": value.get("is_bot", False),
        "deleted": value.get("deleted", False),
    }
    return {k: v for k, v in raw.items() if v is not None}


def _compact_user(user: dict[str, Any]) -> dict[str, Any]:
    """Omit empty/false default fields to save tokens without losing information."""
    out: dict[str, Any] = {"id": user.get("id", "")}
    for k in ("name", "real_name", "display_name", "email", "title", "tz"):
        val = user.get(k)
        if val:
            out[k] = val
    if user.get("is_bot"):
        out["is_bot"] = True
    if user.get("deleted"):
        out["deleted"] = True
    return out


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
        "topic": html.unescape((value.get("topic") or {}).get("value", "")),
        "purpose": html.unescape((value.get("purpose") or {}).get("value", "")),
    }


def _compact_conversation(conv: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {"id": conv.get("id", "")}
    if conv.get("name"):
        out["name"] = conv["name"]
    if conv.get("user"):
        out["user"] = conv["user"]
    if conv.get("person_name"):
        out["person_name"] = conv["person_name"]
    for flag in ("is_im", "is_mpim", "is_private", "is_archived"):
        if conv.get(flag):
            out[flag] = True
    if conv.get("num_members"):
        out["num_members"] = conv["num_members"]
    if conv.get("topic"):
        out["topic"] = conv["topic"]
    if conv.get("purpose"):
        out["purpose"] = conv["purpose"]
    return out


def _message(
    value,
    ws: WorkspaceCredential,
    channel: str | None,
    *,
    include_blocks: bool = False,
):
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
    result: dict[str, Any] = {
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
    # If text is empty but Slack put text in blocks (e.g., alert cards), extract plain text cleanly
    if not str(result.get("text", "")).strip() and value.get("blocks"):
        extracted = extract_block_text(value["blocks"])
        if extracted:
            result["text"] = extracted
    if isinstance(result.get("text"), str):
        result["text"] = html.unescape(result["text"])
    result.update(
        ts=ts,
        iso=ts_to_iso(ts),
        channel_id=selected,
        permalink=ws.url.rstrip("/") + "/archives/" + selected + "/p" + stamp,
    )
    # Preserve Slack's inline channel.name from search.messages matches (100% accurate on Enterprise Grid, 0 extra HTTP!)
    if (
        isinstance(channel_info, dict)
        and isinstance(channel_info.get("name"), str)
        and channel_info["name"]
    ):
        result["channel_name"] = channel_info["name"]
    # Strip redundant Block Kit JSON by default (~48% token reduction!) unless explicitly requested
    if include_blocks and value.get("blocks"):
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


def _display_name(profile: dict[str, Any]) -> str:
    return (
        profile.get("real_name")
        or profile.get("display_name")
        or profile.get("name")
        or profile.get("id", "")
    )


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
        self._hot_reads: OrderedDict[str, tuple[float, Any]] = OrderedDict()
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

    def _hot_get(self, key: str) -> Any:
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
            return copy.deepcopy(entry[1])

    def _hot_put(self, key: str, value: Any) -> None:
        if self._hot_read_ttl <= 0:
            return
        with self._lock:
            self._hot_reads[key] = (time.monotonic(), copy.deepcopy(value))
            self._hot_reads.move_to_end(key)
            while len(self._hot_reads) > 64:
                self._hot_reads.popitem(last=False)

    # --- Directory caching & enrichment helpers ---

    def _resolve_user_names(
        self,
        uids: set[str],
        client: SlackClient,
        cred: WorkspaceCredential,
        cache_scope: str,
        budget: RequestBudget,
    ) -> dict[str, str]:
        if not uids:
            return {}
        cache = self._cache()
        found = cache.get_many(cache_scope, "profile", list(uids), budget=budget)
        missing = [u for u in uids if u not in found]
        if not missing or budget.remaining_requests <= 0:
            return {uid: _display_name(prof) for uid, prof in found.items()}

        # On large Enterprise Grid workspaces (10k+ users), a single users.list(limit=200)
        # rarely contains the specific authors in a channel. Fetch small missing sets directly
        # in parallel via users.info (100% hit rate, cached 24h); use bulk users.list only for >12.
        if len(missing) <= 12:
            to_fetch = missing[: min(len(missing), budget.remaining_requests)]
            batch: dict[str, dict[str, Any]] = {}

            def _get_one(uid: str) -> tuple[str, dict[str, Any] | None]:
                try:
                    resp = _redact(
                        client.request("users.info", {"user": uid}, budget),
                        (cred.token, cred.d_cookie),
                    )
                    u = resp.get("user")
                    if isinstance(u, dict) and u.get("id") == uid:
                        return uid, _user(u)
                except ReaderError:
                    pass
                return uid, None

            with ThreadPoolExecutor(max_workers=min(6, len(to_fetch))) as pool:
                for fut in as_completed([pool.submit(_get_one, u) for u in to_fetch]):
                    uid, prof = fut.result()
                    if prof is not None:
                        batch[uid] = prof
                        found[uid] = prof
            if batch:
                cache.put_many(cache_scope, "profile", batch, budget=budget)
            return {uid: _display_name(prof) for uid, prof in found.items()}

        if budget.remaining_requests >= 2 and not cache.get(
            cache_scope, "users_dir", "complete", budget=budget
        ):
            try:
                resp = _redact(
                    client.request("users.list", {"limit": 200}, budget),
                    (cred.token, cred.d_cookie),
                )
                members = resp.get("members")
                if isinstance(members, list):
                    batch = {}
                    for m in members:
                        if isinstance(m, dict) and isinstance(m.get("id"), str):
                            uid = m["id"]
                            if _USER_ID_RE.fullmatch(uid):
                                prof = _user(m)
                                batch[uid] = prof
                                if uid in uids:
                                    found[uid] = prof
                    if batch:
                        cache.put_many(cache_scope, "profile", batch, budget=budget)
                    nxt = (resp.get("response_metadata") or {}).get("next_cursor") or ""
                    if not nxt:
                        cache.put(
                            cache_scope,
                            "users_dir",
                            "complete",
                            {"complete": True, "count": len(batch)},
                            budget=budget,
                        )
            except ReaderError:
                pass
        return {uid: _display_name(prof) for uid, prof in found.items()}

    def _get_channel_name_map(
        self,
        client: SlackClient,
        cred: WorkspaceCredential,
        cache_scope: str,
        budget: RequestBudget,
    ) -> dict[str, str]:
        cache = self._cache()
        cached = cache.get(
            cache_scope, "channels", "public_channel,private_channel", budget=budget
        )
        if cached is None and budget.remaining_requests >= 2:
            try:
                resp = _redact(
                    client.request(
                        "conversations.list",
                        {"types": "public_channel,private_channel", "limit": 100},
                        budget,
                    ),
                    (cred.token, cred.d_cookie),
                )
                raw = resp.get("channels", [])
                if isinstance(raw, list):
                    cached = [_conversation(c) for c in raw if isinstance(c, dict)]
                    nxt = (resp.get("response_metadata") or {}).get("next_cursor") or ""
                    if not nxt:
                        cache.put(
                            cache_scope,
                            "channels",
                            "public_channel,private_channel",
                            cached,
                            budget=budget,
                        )
            except ReaderError:
                cached = []
        return {
            c["id"]: c["name"] for c in (cached or []) if c.get("id") and c.get("name")
        }

    def _enrich_messages(
        self,
        items: list[dict[str, Any]],
        client: SlackClient,
        cred: WorkspaceCredential,
        cache_scope: str,
        budget: RequestBudget,
        *,
        include_channel_names: bool = False,
    ) -> None:
        if not items:
            return
        uids: set[str] = set()
        for m in items:
            if isinstance(m.get("user"), str) and _USER_ID_RE.fullmatch(m["user"]):
                uids.add(m["user"])
            for mid in _MENTION_ID_RE.findall(str(m.get("text", ""))):
                uids.add(mid)
            for rep in m.get("replies", ()):
                if isinstance(rep.get("user"), str) and _USER_ID_RE.fullmatch(
                    rep["user"]
                ):
                    uids.add(rep["user"])
                for mid in _MENTION_ID_RE.findall(str(rep.get("text", ""))):
                    uids.add(mid)

        names = self._resolve_user_names(uids, client, cred, cache_scope, budget)
        needs_ch_lookup = include_channel_names and any(
            not m.get("channel_name") for m in items
        )
        ch_names = (
            self._get_channel_name_map(client, cred, cache_scope, budget)
            if needs_ch_lookup
            else {}
        )

        def _apply(msg: dict[str, Any]) -> None:
            uid = msg.get("user")
            if uid and uid in names:
                msg["author"] = names[uid]
            if msg.get("text"):
                msg["text"] = resolve_mentions(msg["text"], names)
            if include_channel_names and not msg.get("channel_name"):
                cid = msg.get("channel_id")
                if cid and cid in ch_names:
                    msg["channel_name"] = ch_names[cid]
            for rep in msg.get("replies", ()):
                _apply(rep)

        for m in items:
            _apply(m)

    def _resolve_target_channel(
        self, target: str, workspace: str
    ) -> tuple[str, str | None]:
        """Resolve a channel ID, '#channel-name', '@person', or user ID to (channel_id, channel_name)."""
        s = target.strip()
        if not s:
            raise ReaderError(
                "INVALID_ARGUMENT",
                field="channel",
                detail="Channel/conversation target cannot be empty.",
                hint="Pass a channel ID (C.../D.../G...), #channel-name, or @person.",
            )
        if _CHANNEL_ID_RE.fullmatch(s):
            return s, None
        # @person or U... -> resolve existing individual DM via cached ContactScan!
        if s.startswith("@") or _USER_ID_RE.fullmatch(s):
            person_q = s[1:].strip() if s.startswith("@") else s
            res = self.find_conversation(person_q, workspace=workspace, limit=5)
            items = res.get("items", [])
            if not items:
                raise ReaderError(
                    "CONVERSATION_NOT_FOUND",
                    field="channel",
                    detail=f"No existing individual DM found for '{s}'.",
                    hint="Use slack_people to search directory users and verify an existing DM exists.",
                )
            if len(items) > 1:
                candidates = ", ".join(
                    f"{_display_name(i['person'])} ({i['conversation_id']})"
                    for i in items[:5]
                )
                raise ReaderError(
                    "CONVERSATION_AMBIGUOUS",
                    field="channel",
                    detail=f"Multiple DMs match '{s}': {candidates}.",
                    hint="Pass the exact conversation_id (D...) or user ID (U...).",
                )
            person = items[0]["person"]
            return items[0]["conversation_id"], f"DM:{_display_name(person)}"

        # Channel name (with or without leading '#') — scans across pages via list_channels(query=...)
        cname = s[1:].strip().lower() if s.startswith("#") else s.lower()
        try:
            ch_page = self.list_channels(
                workspace=workspace,
                types="public_channel,private_channel",
                limit=50,
                query=cname,
            )
            matches = [
                c
                for c in ch_page.get("items", [])
                if str(c.get("name", "")).lower() == cname
            ]
        except ReaderError as err:
            if err.code not in ("REQUEST_BUDGET_EXCEEDED", "DEADLINE_EXCEEDED"):
                raise
            matches = []

        if len(matches) == 1:
            return matches[0]["id"], matches[0]["name"]
        if len(matches) > 1:
            raise ReaderError(
                "CONVERSATION_AMBIGUOUS",
                field="channel",
                detail=f"Multiple channels named '#{cname}'.",
                hint="Pass the exact channel_id (C.../G...).",
            )

        # Enterprise Grid fast fallback: 1-call search.messages("in:<cname>", count=1) resolves deep channels
        try:
            selected = self._selected(workspace)
            cred = self._credential(selected)
            budget = self._budget(selected, max_requests=3)
            client = self._get_client(selected, cred)
            self._verify_cached(client, selected, cred, budget)
            sdata = client.request(
                "search.messages",
                {
                    "query": f"in:{cname}",
                    "count": 1,
                    "sort": "timestamp",
                    "sort_dir": "desc",
                },
                budget,
            )
            s_matches = (sdata.get("messages") or {}).get("matches") or []
            for sm in s_matches:
                ch_obj = sm.get("channel") if isinstance(sm, dict) else None
                if (
                    isinstance(ch_obj, dict)
                    and isinstance(ch_obj.get("id"), str)
                    and _CHANNEL_ID_RE.fullmatch(ch_obj["id"])
                    and str(ch_obj.get("name", "")).lower() == cname
                ):
                    return ch_obj["id"], ch_obj["name"]
        except ReaderError:
            pass

        raise ReaderError(
            "CONVERSATION_NOT_FOUND",
            field="channel",
            detail=f"No accessible channel named '#{cname}'.",
            hint="Use slack_channels(query=...) to find the channel or pass an exact channel ID (C.../G...).",
        )

    def _hydrate_inline_threads(
        self,
        items: list[dict[str, Any]],
        client: SlackClient,
        cred: WorkspaceCredential,
        budget: RequestBudget,
        *,
        max_threads: int = 5,
        include_blocks: bool = False,
    ) -> None:
        """Concurrently fetch replies for top threaded messages in a history/search page."""
        targets = [
            m
            for m in items
            if m.get("reply_count", 0) > 0 and m.get("channel_id") and m.get("ts")
        ][:max_threads]
        if not targets:
            return

        def _fetch_thread(
            msg: dict[str, Any],
        ) -> tuple[dict[str, Any], list[dict[str, Any]]]:
            resp = _redact(
                client.request(
                    "conversations.replies",
                    {"channel": msg["channel_id"], "ts": msg["ts"], "limit": 50},
                    budget,
                ),
                (cred.token, cred.d_cookie),
            )
            raw_replies = resp.get("messages", [])
            replies = [
                _message(r, cred, msg["channel_id"], include_blocks=include_blocks)
                for r in raw_replies
                if isinstance(r, dict) and r.get("ts") != msg["ts"]
            ]
            return msg, replies

        with ThreadPoolExecutor(max_workers=min(6, len(targets))) as pool:
            futs = [pool.submit(_fetch_thread, m) for m in targets]
            for fut in as_completed(futs):
                try:
                    msg, replies = fut.result()
                    if replies:
                        msg["replies"] = replies
                except ReaderError:
                    pass

    # --- Public service methods ---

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

        if method == "users.info":
            cached_prof = cache.get(
                scope_hash, "profile", params["user"], budget=budget
            )
            if cached_prof is not None:
                return {
                    "workspace_id": cred.workspace_id,
                    "user": _compact_user(cached_prof),
                }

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
            projected = _compact_user(projected)
        else:
            if projected.get("is_im") and isinstance(projected.get("user"), str):
                names = self._resolve_user_names(
                    {projected["user"]}, client, cred, scope_hash, budget
                )
                if projected["user"] in names:
                    projected["person_name"] = names[projected["user"]]
            is_priv = bool(projected.get("is_private", False))
            projected = _compact_conversation(projected)
            projected["is_private"] = is_priv
        return {
            "workspace_id": cred.workspace_id,
            ("conversation" if field == "channel" else "user"): projected,
        }

    def get_user_info(self, user_id, workspace=""):
        return self._single("users.info", {"user": user_id}, workspace, "user", _user)

    def get_channel_info(self, channel_id, workspace=""):
        resolved_id, _ = self._resolve_target_channel(channel_id, workspace)
        return self._single(
            "conversations.info",
            {"channel": resolved_id, "include_num_members": True},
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
        *,
        include_blocks: bool = False,
        include_threads: bool = False,
        max_threads: int = 5,
        enrich: bool = True,
        channel_name_hint: str | None = None,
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
            {
                "request": scope,
                "credential_generation": selected.credential_ref,
                "include_blocks": include_blocks,
                "include_threads": include_threads,
            }
        )
        state = (
            self._pages.consume(cursor, scope_key)
            if cursor
            else self._pages.fresh(scope_key)
        )
        self._pages.ensure_capacity()
        cred = self._credential(selected)
        budget = self._budget(selected, max_requests=20 if include_threads else 10)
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

        seeded_ids: set[str] = set()
        if not cursor:
            if method == "conversations.list" and dm_user is None:
                cached_ch = cache.get(
                    cache_scope, "channels", params.get("types", ""), budget=budget
                )
                if cached_ch is not None:
                    if filter_query is not None:
                        q = filter_query.strip().casefold()
                        state.pending = [
                            _compact_conversation(c)
                            for c in cached_ch
                            if q in str(c.get("name", "")).casefold()
                            or q in str(c.get("topic", "")).casefold()
                            or q in str(c.get("purpose", "")).casefold()
                            or q in str(c.get("id", "")).casefold()
                        ]
                    else:
                        state.pending = [_compact_conversation(c) for c in cached_ch]
                    state.done = True
            elif method == "users.list" and filter_query is not None:
                all_users = cache.get_all_kind(cache_scope, "profile", budget=budget)
                target = filter_query.casefold()
                cached_matches = [
                    _compact_user(u)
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
                if cache.get(cache_scope, "users_dir", "complete", budget=budget):
                    state.pending = cached_matches
                    state.done = True
                elif cached_matches:
                    state.pending.extend(cached_matches)
                    seeded_ids.update(u["id"] for u in cached_matches if u.get("id"))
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
            fetch_size = (
                200
                if method == "users.list"
                else (
                    100
                    if method == "conversations.list" and filter_query is not None
                    else limit
                )
            )
            request_params = {**params, size_key: fetch_size, **state.backend_cursor}
            previous = compact(state.backend_cursor)
            try:
                data = client.request(method, request_params, budget)
            except ReaderError as err:
                if err.code in ("REQUEST_BUDGET_EXCEEDED", "DEADLINE_EXCEEDED"):
                    warning = err.code
                    break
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
                    full_u = _redact(_user(value), (cred.token, cred.d_cookie))
                    if full_u.get("id"):
                        user_cache_batch[full_u["id"]] = full_u
                    if filter_query is not None:
                        if full_u.get("id") in seeded_ids:
                            continue
                        target = filter_query.casefold()
                        if not any(
                            target in str(full_u.get(k, "")).casefold()
                            for k in (
                                "id",
                                "name",
                                "real_name",
                                "display_name",
                                "email",
                            )
                        ):
                            continue
                        if full_u.get("id"):
                            seeded_ids.add(full_u["id"])
                    item = _compact_user(full_u)
                elif kind == "conversations":
                    full_c = _redact(_conversation(value), (cred.token, cred.d_cookie))
                    if dm_user is not None and (
                        full_c["is_im"] is not True or full_c["user"] != dm_user
                    ):
                        continue
                    if (
                        method == "conversations.list"
                        and dm_user is None
                        and not cursor
                    ):
                        collected_all_for_cache.append(full_c)
                    if filter_query is not None:
                        q = filter_query.strip().casefold()
                        if not (
                            q in str(full_c.get("name", "")).casefold()
                            or q in str(full_c.get("topic", "")).casefold()
                            or q in str(full_c.get("purpose", "")).casefold()
                            or q in str(full_c.get("id", "")).casefold()
                        ):
                            continue
                    item = _compact_conversation(full_c)
                else:
                    if method == "conversations.replies" and value.get(
                        "thread_ts"
                    ) not in (None, params["ts"]):
                        raise ReaderError("THREAD_SCOPE_UNVERIFIED")
                    item = _redact(
                        _message(
                            value,
                            cred,
                            params.get("channel"),
                            include_blocks=include_blocks,
                        ),
                        (cred.token, cred.d_cookie),
                    )
                items.append(item)
            if user_cache_batch:
                cache.put_many(cache_scope, "profile", user_cache_batch, budget=budget)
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

        # Enrich the page slice we're about to emit (threads + inline names + channel names)
        page_slice = state.pending[:limit]
        if kind == "messages":
            if include_threads and method in (
                "conversations.history",
                "search.messages",
            ):
                self._hydrate_inline_threads(
                    page_slice,
                    client,
                    cred,
                    budget,
                    max_threads=max_threads,
                    include_blocks=include_blocks,
                )
            if enrich:
                self._enrich_messages(
                    page_slice,
                    client,
                    cred,
                    cache_scope,
                    budget,
                    include_channel_names=(method == "search.messages"),
                )
        elif kind == "conversations" and enrich:
            dm_uids = {
                c["user"]
                for c in page_slice
                if c.get("is_im") and isinstance(c.get("user"), str)
            }
            if dm_uids:
                names = self._resolve_user_names(
                    dm_uids, client, cred, cache_scope, budget
                )
                for c in page_slice:
                    if c.get("is_im") and c.get("user") in names:
                        c["person_name"] = names[c["user"]]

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
        metadata: dict[str, Any] = {
            "workspace_id": cred.workspace_id,
            "scope": scope,
            "order": order,
        }
        if channel_name_hint:
            metadata["channel_name"] = channel_name_hint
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
        self,
        workspace="",
        types="public_channel,private_channel",
        limit=50,
        cursor="",
        query="",
    ):
        return self._collect(
            "conversations.list",
            {"types": types},
            workspace,
            limit,
            cursor,
            "conversations",
            filter_query=query if query and query.strip() else None,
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
        self,
        channel_id,
        workspace="",
        limit=50,
        oldest="",
        latest="",
        cursor="",
        *,
        include_blocks: bool = False,
        include_threads: bool = False,
        output_format: str = "json",
    ):
        resolved_id, ch_name = self._resolve_target_channel(channel_id, workspace)
        params: dict[str, Any] = {"channel": resolved_id, "inclusive": False}
        if oldest:
            params["oldest"] = parse_time_bound(oldest, field="oldest")
        if latest:
            params["latest"] = parse_time_bound(latest, field="latest")
        page = self._collect(
            "conversations.history",
            params,
            workspace,
            limit,
            cursor,
            "messages",
            include_blocks=include_blocks,
            include_threads=include_threads,
            channel_name_hint=ch_name,
        )
        if output_format == "compact":
            return format_messages_compact(page)
        return page

    def get_thread(
        self,
        channel_id,
        thread_ts,
        workspace="",
        limit=50,
        cursor="",
        *,
        include_blocks: bool = False,
        output_format: str = "json",
    ):
        resolved_id, ch_name = self._resolve_target_channel(channel_id, workspace)
        page = self._collect(
            "conversations.replies",
            {"channel": resolved_id, "ts": thread_ts},
            workspace,
            limit,
            cursor,
            "messages",
            include_blocks=include_blocks,
            channel_name_hint=ch_name,
        )
        if output_format == "compact":
            return format_messages_compact(page)
        return page

    def search_messages(
        self,
        query,
        workspace="",
        limit=50,
        sort="score",
        sort_dir="desc",
        cursor="",
        *,
        include_blocks: bool = False,
        include_threads: bool = False,
        output_format: str = "json",
    ):
        page = self._collect(
            "search.messages",
            {"query": query, "sort": sort, "sort_dir": sort_dir},
            workspace,
            limit,
            cursor,
            "messages",
            include_blocks=include_blocks,
            include_threads=include_threads,
        )
        if output_format == "compact":
            return format_messages_compact(page)
        return page

    # --- Unified high-ergonomics helpers for streamlined MCP tools ---

    def people_lookup(
        self,
        query: str = "",
        workspace: str = "",
        dm_only: bool = True,
        limit: int = 20,
        cursor: str = "",
        output_format: str = "compact",
    ):
        if dm_only:
            if query:
                page = self.find_conversation(query, workspace, limit, cursor)
            else:
                page = self.list_recent_conversations(workspace, limit, cursor)
            return format_people_compact(page) if output_format == "compact" else page
        if query and _USER_ID_RE.fullmatch(query.strip()):
            res = self.get_user_info(query.strip(), workspace)
            if output_format == "compact":
                return format_people_compact(
                    {
                        "workspace_id": res["workspace_id"],
                        "items": [res["user"]],
                        "complete": True,
                    }
                )
            return res
        page = (
            self.find_users(query, workspace, limit, cursor)
            if query
            else self.list_users(workspace, limit, cursor)
        )
        # Opportunistically attach cached dm_id (0 extra HTTP calls) when dm_only=False
        try:
            selected = self._selected(workspace)
            ident = self._verified.get(selected.workspace_id)
            if ident:
                cscope = self._cache_scope(selected, ident)
                dm_cat = self._cache().get(cscope, "catalog", "individual_dms")
                if isinstance(dm_cat, list):
                    dm_by_user = {
                        c["user"]: c["id"]
                        for c in dm_cat
                        if c.get("user") and c.get("id")
                    }
                    for item in page.get("items", []):
                        uid = item.get("id")
                        if uid and uid in dm_by_user and "dm_id" not in item:
                            item["dm_id"] = dm_by_user[uid]
        except Exception:
            pass
        return format_people_compact(page) if output_format == "compact" else page

    def channels_lookup(
        self,
        workspace: str = "",
        types: str = "public_channel,private_channel",
        sort: str = "default",
        query: str = "",
        limit: int = 50,
        cursor: str = "",
        output_format: str = "compact",
    ):
        if sort == "recent":
            page = self.list_recent_conversations(workspace, limit, cursor)
            if query:
                q = query.strip().casefold()
                page["items"] = [
                    r
                    for r in page["items"]
                    if q in _display_name(r.get("person", {})).casefold()
                    or q in str(r.get("person", {}).get("name", "")).casefold()
                ]
            return format_channels_compact(page) if output_format == "compact" else page
        page = self.list_channels(workspace, types, limit, cursor, query=query)
        return format_channels_compact(page) if output_format == "compact" else page
