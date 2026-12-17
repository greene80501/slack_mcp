from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_bool,
    prop_channel_target,
    prop_cursor,
    prop_format,
    prop_limit,
    prop_time_bound,
    prop_timestamp,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "slack_read",
        "Read channel/DM messages with inline authors, @mentions, and ISO dates.",
        obj_schema(
            {
                "channel": prop_channel_target(),
                "oldest": prop_time_bound("Oldest"),
                "latest": prop_time_bound("Latest"),
                "include_threads": prop_bool("Expand top threads inline."),
                "include_blocks": prop_bool("Include raw Block Kit JSON."),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
                "format": prop_format(),
            },
            required=["channel"],
        ),
        lambda channel, oldest="", latest="", include_threads=False, include_blocks=False, workspace="", limit=50, cursor="", format="compact": reader.get_channel_history(
            channel,
            workspace,
            limit,
            oldest,
            latest,
            cursor,
            include_blocks=include_blocks,
            include_threads=include_threads,
            output_format=format,
        ),
    )

    mcp.register_tool(
        "slack_thread",
        "Read full thread (parent + replies) with inline authors and ISO dates.",
        obj_schema(
            {
                "channel": prop_channel_target(),
                "thread_ts": prop_timestamp(),
                "include_blocks": prop_bool("Include raw Block Kit JSON."),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
                "format": prop_format(),
            },
            required=["channel", "thread_ts"],
        ),
        lambda channel, thread_ts, include_blocks=False, workspace="", limit=50, cursor="", format="compact": reader.get_thread(
            channel,
            thread_ts,
            workspace,
            limit,
            cursor,
            include_blocks=include_blocks,
            output_format=format,
        ),
    )
