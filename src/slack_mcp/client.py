from __future__ import annotations
import json
import time
import httpx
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


class SlackClient:
    """Only validated read methods can reach the fixed Slack HTTPS origin."""

    def __init__(self, credential: WorkspaceCredential) -> None:
        self._headers = {
            "Authorization": f"Bearer {credential.token}",
            "Cookie": f"d={credential.d_cookie}",
        }
        self._http = httpx.Client(timeout=30, follow_redirects=False, trust_env=False)

    def __enter__(self) -> SlackClient:
        return self

    def __exit__(self, *args: object) -> None:
        self._http.close()

    def request(
        self, method: ReadMethod | str, params: dict, budget: RequestBudget
    ) -> dict:
        selected = validate(method, params)
        for attempt in range(2):
            budget.dispatch()
            try:
                with self._http.stream(
                    "POST",
                    "https://slack.com/api/" + selected.value,
                    data=params,
                    headers=self._headers,
                    timeout=max(0.001, min(30, budget.deadline - time.monotonic())),
                ) as response:
                    if response.status_code == 429:
                        try:
                            delay = int(response.headers.get("Retry-After", "1"))
                        except ValueError:
                            delay = 1
                        if (
                            attempt
                            or delay < 0
                            or delay >= budget.deadline - time.monotonic()
                        ):
                            raise ReaderError("RATE_LIMITED", max(0, delay))
                        budget.wait(delay)
                        continue
                    if not 200 <= response.status_code < 300:
                        raise ReaderError("HTTP_ERROR")
                    body = bytearray()
                    for chunk in response.iter_bytes():
                        budget.check_active()
                        body.extend(chunk)
                        if len(body) > 8 * 1024 * 1024:
                            raise ReaderError("RESPONSE_TOO_LARGE")
                    try:
                        data = json.loads(body)
                    except (ValueError, UnicodeError):
                        raise ReaderError("INVALID_RESPONSE") from None
            except httpx.HTTPError:
                raise ReaderError("NETWORK_ERROR") from None
            if not isinstance(data, dict):
                raise ReaderError("INVALID_RESPONSE")
            if data.get("ok") is not True:
                code = data.get("error")
                raise ReaderError(
                    code
                    if isinstance(code, str) and code in _SAFE_ERRORS
                    else "SLACK_API_ERROR"
                )
            return data
        raise ReaderError("RATE_LIMITED")

    def get(self, method: str, **params: object) -> dict:
        return self.request(method, params, RequestBudget())

    def get_paginated(
        self, method: str, key: str, limit: int, **params: object
    ) -> list[dict]:
        # Compatibility for tool helpers; the public service adds scoped continuations.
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
