from __future__ import annotations
from slack_mcp.tools.common import (
    read_tool,
    Workspace,
    Limit,
    Cursor,
    ChannelId,
    OptionalTimestamp,
    Types,
    UserId,
)


def register(mcp, reader):
    @read_tool(mcp)
    def list_channels(
        workspace: Workspace = "",
        types: Types = "public_channel,private_channel",
        limit: Limit = 50,
        cursor: Cursor = "",
    ) -> dict:
        """List accessible conversations. Use types=im for individual DMs or mpim for group DMs. Continue until complete; sidebar sections are not reproduced."""
        return reader.list_channels(workspace, types, limit, cursor)

    @read_tool(mcp)
    def get_channel_info(channel_id: ChannelId, workspace: Workspace = "") -> dict:
        """Read metadata for an existing channel or DM by exact conversation ID."""
        return reader.get_channel_info(channel_id, workspace)

    @read_tool(mcp)
    def get_channel_history(
        channel_id: ChannelId,
        workspace: Workspace = "",
        limit: Limit = 50,
        oldest: OptionalTimestamp = "",
        latest: OptionalTimestamp = "",
        cursor: Cursor = "",
    ) -> dict:
        """Read older or recent history without opening Slack. Timestamp bounds are exclusive. Follow next_cursor for more; fetch thread replies separately."""
        return reader.get_channel_history(
            channel_id, workspace, limit, oldest, latest, cursor
        )

    @read_tool(mcp)
    def resolve_existing_conversations(
        user_id: UserId,
        workspace: Workspace = "",
        limit: Limit = 50,
        cursor: Cursor = "",
    ) -> dict:
        """Find existing individual DMs matching an exact user ID. Never opens/creates a DM. Group membership is not inferred from names. Partial scans return continuation."""
        return reader.resolve_existing_conversations(user_id, workspace, limit, cursor)
