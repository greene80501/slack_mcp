from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_channel_id,
    prop_cursor,
    prop_limit,
    prop_timestamp,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "get_thread",
        "Read the requested thread parent and replies. Follow continuation to read all available replies; never claims a limited page is the entire thread.",
        obj_schema(
            {
                "channel_id": prop_channel_id(),
                "thread_ts": prop_timestamp(),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
            },
            required=["channel_id", "thread_ts"],
        ),
        lambda channel_id, thread_ts, workspace="", limit=50, cursor="": reader.get_thread(
            channel_id, thread_ts, workspace, limit, cursor
        ),
    )
