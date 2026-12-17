from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_channel_id,
    prop_cursor,
    prop_limit,
    prop_optional_timestamp,
    prop_types,
    prop_user_id,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "list_channels",
        "List accessible conversations. Use types=im for individual DMs or mpim for group DMs. Continue until complete; sidebar sections are not reproduced.",
        obj_schema(
            {
                "workspace": prop_workspace(),
                "types": prop_types(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
            }
        ),
        lambda workspace="", types="public_channel,private_channel", limit=50, cursor="": reader.list_channels(
            workspace, types, limit, cursor
        ),
    )

    mcp.register_tool(
        "get_channel_info",
        "Read metadata for an existing channel or DM by exact conversation ID.",
        obj_schema(
            {"channel_id": prop_channel_id(), "workspace": prop_workspace()},
            required=["channel_id"],
        ),
        lambda channel_id, workspace="": reader.get_channel_info(channel_id, workspace),
    )

    mcp.register_tool(
        "get_channel_history",
        "Read older or recent history without opening Slack. Timestamp bounds are exclusive. Follow next_cursor for more; fetch thread replies separately.",
        obj_schema(
            {
                "channel_id": prop_channel_id(),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "oldest": prop_optional_timestamp(),
                "latest": prop_optional_timestamp(),
                "cursor": prop_cursor(),
            },
            required=["channel_id"],
        ),
        lambda channel_id, workspace="", limit=50, oldest="", latest="", cursor="": reader.get_channel_history(
            channel_id, workspace, limit, oldest, latest, cursor
        ),
    )

    mcp.register_tool(
        "resolve_existing_conversations",
        "Find existing individual DMs matching an exact user ID. Never opens/creates a DM. Group membership is not inferred from names. Partial scans return continuation.",
        obj_schema(
            {
                "user_id": prop_user_id(),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
            },
            required=["user_id"],
        ),
        lambda user_id, workspace="", limit=50, cursor="": reader.resolve_existing_conversations(
            user_id, workspace, limit, cursor
        ),
    )
