from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_channel_target,
    prop_cursor,
    prop_format,
    prop_limit,
    prop_query,
    prop_types,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "slack_channels",
        "List channels/DMs (with partner names). Use sort='recent' for DMs by latest message.",
        obj_schema(
            {
                "types": prop_types(),
                "sort": {
                    "type": "string",
                    "enum": ["default", "recent"],
                    "description": "default or recent (DMs by latest).",
                },
                "query": prop_query(False, "Filter by name/topic."),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
                "format": prop_format(),
            }
        ),
        lambda types="public_channel,private_channel", sort="default", query="", workspace="", limit=50, cursor="", format="compact": reader.channels_lookup(
            workspace=workspace,
            types=types,
            sort=sort,
            query=query,
            limit=limit,
            cursor=cursor,
            output_format=format,
        ),
    )

    mcp.register_tool(
        "slack_channel_info",
        "Read metadata for a channel or DM by ID, #channel, or @person.",
        obj_schema(
            {"channel": prop_channel_target(), "workspace": prop_workspace()},
            required=["channel"],
        ),
        lambda channel, workspace="": reader.get_channel_info(channel, workspace),
    )
