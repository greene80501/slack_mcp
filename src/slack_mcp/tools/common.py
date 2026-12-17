from __future__ import annotations
from functools import wraps
import threading
import anyio
from typing import Annotated
from pydantic import Field
from mcp.types import CallToolResult, TextContent, ToolAnnotations
from slack_mcp.pages import compact, wire_size
from slack_mcp.policy import ReaderError, CANCELLATION

_READ_LOCK = threading.RLock()

Limit = Annotated[int, Field(strict=True, ge=1, le=100)]
Workspace = Annotated[str, Field(strict=True, max_length=200)]
Cursor = Annotated[str, Field(strict=True, max_length=128)]
Query = Annotated[str, Field(strict=True, min_length=1, max_length=2000)]
UserId = Annotated[str, Field(strict=True, pattern=r"^[UW][A-Z0-9]{1,32}$")]
ChannelId = Annotated[str, Field(strict=True, pattern=r"^[CDG][A-Z0-9]{1,32}$")]
Timestamp = Annotated[
    str, Field(strict=True, pattern=r"^[0-9]{1,20}(?:\.[0-9]{1,6})?$")
]
OptionalTimestamp = Annotated[str, Field(strict=True, max_length=27)]
Types = Annotated[str, Field(strict=True, max_length=100)]
Sort = Annotated[str, Field(strict=True, pattern=r"^(score|timestamp)$")]
Direction = Annotated[str, Field(strict=True, pattern=r"^(asc|desc)$")]


def read_tool(mcp):
    def register(fn):
        @wraps(fn)
        async def guarded(*args, **kwargs):
            cancellation = threading.Event()
            token = CANCELLATION.set(cancellation)

            def invoke():
                with _READ_LOCK:
                    if cancellation.is_set():
                        raise ReaderError("CANCELLED")
                    return invoke_guarded(*args, **kwargs)

            try:
                return await anyio.to_thread.run_sync(invoke, abandon_on_cancel=True)
            finally:
                cancellation.set()
                CANCELLATION.reset(token)

        def invoke_guarded(*args, **kwargs):
            try:
                value = fn(*args, **kwargs)
                if wire_size(value) > 200 * 1024:
                    raise ReaderError("RESPONSE_TOO_LARGE")
                return CallToolResult(
                    content=[TextContent(type="text", text=compact(value))],
                    isError=False,
                )
            except ReaderError as error:
                value = {"error": error.code}
                if error.retry_after is not None:
                    value["retry_after"] = error.retry_after
                return CallToolResult(
                    content=[TextContent(type="text", text=compact(value))],
                    isError=True,
                )
            except Exception:
                return CallToolResult(
                    content=[
                        TextContent(type="text", text='{"error":"INTERNAL_ERROR"}')
                    ],
                    isError=True,
                )

        return mcp.tool(
            annotations=ToolAnnotations(
                readOnlyHint=True,
                destructiveHint=False,
                idempotentHint=True,
                openWorldHint=True,
            ),
            structured_output=False,
        )(guarded)

    return register
