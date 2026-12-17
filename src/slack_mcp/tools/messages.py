from __future__ import annotations
from slack_mcp.tools.common import (
    read_tool,
    Workspace,
    Limit,
    Cursor,
    ChannelId,
    Timestamp,
)


def register(mcp, reader):
    @read_tool(mcp)
    def get_thread(
        channel_id: ChannelId,
        thread_ts: Timestamp,
        workspace: Workspace = "",
        limit: Limit = 50,
        cursor: Cursor = "",
    ) -> dict:
        """Read the requested thread parent and replies. Follow continuation to read all available replies; never claims a limited page is the entire thread."""
        return reader.get_thread(channel_id, thread_ts, workspace, limit, cursor)
