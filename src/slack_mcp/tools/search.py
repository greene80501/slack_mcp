from __future__ import annotations
from slack_mcp.tools.common import (
    read_tool,
    Workspace,
    Limit,
    Cursor,
    Query,
    Sort,
    Direction,
)


def register(mcp, reader):
    @read_tool(mcp)
    def search_messages(
        query: Query,
        workspace: Workspace = "",
        limit: Limit = 50,
        sort: Sort = "score",
        sort_dir: Direction = "desc",
        cursor: Cursor = "",
    ) -> dict:
        """Search Slack words/phrases with channel, person and date filters. Examples: in:orion, from:username, after:2026-01-01. Follow next_cursor and cite returned permalinks."""
        return reader.search_messages(query, workspace, limit, sort, sort_dir, cursor)
