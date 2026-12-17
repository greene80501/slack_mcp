"""Zero-dependency, keep-alive pooled HTTPS Slack read client."""

from __future__ import annotations

import json
import queue
import time
from typing import Any, Callable
from urllib.parse import urlencode

from slack_mcp.auth import WorkspaceCredential
from slack_mcp.policy import ReadMethod, ReaderError, RequestBudget, validate

SlackAPIError = ReaderError
_SAFE_ERRORS = frozenset(
    {
        "invalid_auth",
        "not_authed",
        "token_revoked",
        "token_expired",
        "account_inactive",
        "channel_not_found",
        "user_not_found",
        "not_in_channel",
        "missing_scope",
        "no_permission",
        "enterprise_is_restricted",
        "team_access_not_granted",
        "restricted_action",
        "ratelimited",
        "thread_not_found",
        "message_not_found",
        "request_timeout",
        "internal_error",
    }
)

_SSL_CONTEXT: Any = None
# Optional test/benchmark transport override: fn(method, params, headers, timeout) -> (status, headers_dict, body_bytes)
_TRANSPORT_OVERRIDE: (
    Callable[
        [str, dict[str, Any], dict[str, str], float],
        tuple[int, dict[str, str], bytes],
    ]
    | None
) = None


def set_transport_override(
    fn: (
        Callable[
            [str, dict[str, Any], dict[str, str], float],
            tuple[int, dict[str, str], bytes],
        ]
        | None
    ),
) -> None:
    """Test/benchmark hook to inject an offline HTTP transport without live network."""
    global _TRANSPORT_OVERRIDE
    _TRANSPORT_OVERRIDE = fn


def _get_ssl_context():
    global _SSL_CONTEXT
    if _SSL_CONTEXT is None:
        import ssl

        _SSL_CONTEXT = ssl.create_default_context()
    return _SSL_CONTEXT


class SlackClient:
    """Only validated read methods can reach the fixed slack.com HTTPS origin.

    Uses a thread-safe persistent HTTPS keep-alive pool on stdlib http.client:
    - Fixed host: slack.com:443 with verified TLS
    - Never follows HTTP redirects
    - Never inherits HTTP_PROXY / HTTPS_PROXY environment variables
    """

    def __init__(self, credential: WorkspaceCredential, pool_size: int = 8) -> None:
        self._headers = {
            "Authorization": f"Bearer {credential.token}",
            "Cookie": f"d={credential.d_cookie}",
            "Content-Type": "application/x-www-form-urlencoded",
            "Connection": "keep-alive",
        }
        self._pool: queue.LifoQueue[Any] = queue.LifoQueue(maxsize=pool_size)

    def __enter__(self) -> SlackClient:
        return self

    def __exit__(self, *args: object) -> None:
        self.close()

    def close(self) -> None:
        while True:
            try:
                conn = self._pool.get_nowait()
            except queue.Empty:
                break
            try:
                conn.close()
            except Exception:
                pass

    def _acquire_conn(self, timeout: float):
        try:
            conn = self._pool.get_nowait()
            conn.timeout = timeout
            if conn.sock is not None:
                conn.sock.settimeout(timeout)
            return conn
        except queue.Empty:
            import http.client

            return http.client.HTTPSConnection(
                "slack.com", 443, timeout=timeout, context=_get_ssl_context()
            )

    def _release_conn(self, conn: Any) -> None:
        try:
            self._pool.put_nowait(conn)
        except queue.Full:
            try:
                conn.close()
            except Exception:
                pass

    def _send_once(
        self,
        selected: ReadMethod,
        params: dict[str, Any],
        timeout: float,
        budget: RequestBudget,
    ) -> tuple[int, dict[str, str], bytes]:
        if _TRANSPORT_OVERRIDE is not None:
            return _TRANSPORT_OVERRIDE(selected.value, params, self._headers, timeout)

        import http.client

        encoded_body = urlencode(
            {
                k: ("true" if v is True else "false" if v is False else str(v))
                for k, v in params.items()
            }
        ).encode("utf-8")

        last_exc: Exception | None = None
        for retry_conn in range(2):
            conn = self._acquire_conn(timeout)
            reused = conn.sock is not None
            try:
                conn.request(
                    "POST",
                    "/api/" + selected.value,
                    body=encoded_body,
                    headers=self._headers,
                )
                resp = conn.getresponse()
                status = resp.status
                headers = {k.lower(): v for k, v in resp.getheaders()}
                body = bytearray()
                while True:
                    budget.check_active()
                    chunk = resp.read(65536)
                    if not chunk:
                        break
                    body.extend(chunk)
                    if len(body) > 8 * 1024 * 1024:
                        conn.close()
                        raise ReaderError("RESPONSE_TOO_LARGE")
                if resp.will_close:
                    conn.close()
                else:
                    self._release_conn(conn)
                return status, headers, bytes(body)
            except ReaderError:
                raise
            except (
                http.client.RemoteDisconnected,
                http.client.CannotSendRequest,
                BrokenPipeError,
                ConnectionResetError,
            ) as exc:
                conn.close()
                last_exc = exc
                if reused and retry_conn == 0:
                    continue
                raise ReaderError("NETWORK_ERROR") from None
            except (http.client.HTTPException, OSError):
                conn.close()
                raise ReaderError("NETWORK_ERROR") from None
        raise ReaderError("NETWORK_ERROR") from last_exc

    def request(
        self, method: ReadMethod | str, params: dict, budget: RequestBudget
    ) -> dict:
        selected = validate(method, params)
        for attempt in range(2):
            budget.dispatch()
            timeout = max(0.001, min(30.0, budget.deadline - time.monotonic()))
            status, headers, raw_body = self._send_once(
                selected, params, timeout, budget
            )
            if status == 429:
                try:
                    delay = int(headers.get("retry-after", "1"))
                except ValueError:
                    delay = 1
                if attempt or delay < 0 or delay >= budget.deadline - time.monotonic():
                    raise ReaderError("RATE_LIMITED", max(0, delay))
                budget.wait(delay)
                continue
            if not 200 <= status < 300:
                raise ReaderError("HTTP_ERROR")
            if len(raw_body) > 8 * 1024 * 1024:
                raise ReaderError("RESPONSE_TOO_LARGE")
            try:
                data = json.loads(raw_body)
            except (ValueError, UnicodeError):
                raise ReaderError("INVALID_RESPONSE") from None
            if not isinstance(data, dict):
                raise ReaderError("INVALID_RESPONSE")
            if data.get("ok") is not True:
                code = data.get("error")
                safe_code = (
                    code
                    if isinstance(code, str) and code in _SAFE_ERRORS
                    else "SLACK_API_ERROR"
                )
                hint = (
                    "Slack session expired or invalid. Run `~/.local/bin/local-slack-mcp refresh --quit-slack --reopen` in a terminal to refresh credentials."
                    if safe_code
                    in {
                        "invalid_auth",
                        "not_authed",
                        "token_revoked",
                        "token_expired",
                        "account_inactive",
                    }
                    else None
                )
                raise ReaderError(safe_code, hint=hint)
            return data
        raise ReaderError("RATE_LIMITED")

    def get(self, method: str, **params: object) -> dict:
        return self.request(method, params, RequestBudget())

    def get_paginated(
        self, method: str, key: str, limit: int, **params: object
    ) -> list[dict]:
        if type(limit) is not int or not 1 <= limit <= 10000:
            raise ReaderError("INVALID_ARGUMENT")
        results: list[dict] = []
        cursor = None
        seen = set()
        budget = RequestBudget()
        while len(results) < limit:
            request_params = {**params, "limit": min(limit - len(results), 100)}
            if cursor:
                request_params["cursor"] = cursor
            data = self.request(method, request_params, budget)
            results.extend(data.get(key, []))
            cursor = data.get("response_metadata", {}).get("next_cursor") or None
            if not cursor:
                break
            if cursor in seen:
                raise ReaderError("REPEATED_CURSOR")
            seen.add(cursor)
        return results[:limit]
