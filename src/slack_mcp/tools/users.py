from __future__ import annotations
from slack_mcp.tools.common import read_tool, Workspace, Limit, Cursor, UserId, Query


def register(mcp, reader):
    @read_tool(mcp)
    def list_workspaces() -> dict:
        """List selected workspace IDs and the configured default. Does not decrypt credentials. Select an explicit workspace if no default is configured."""
        return reader.list_workspaces()

    @read_tool(mcp)
    def list_users(
        workspace: Workspace = "", limit: Limit = 50, cursor: Cursor = ""
    ) -> dict:
        """Read a bounded directory page. Follow continuation; a partial list does not establish that someone is absent."""
        return reader.list_users(workspace, limit, cursor)

    @read_tool(mcp)
    def get_user_info(user_id: UserId, workspace: Workspace = "") -> dict:
        """Read a user profile by exact ID. Resolve ambiguous names before choosing a conversation."""
        return reader.get_user_info(user_id, workspace)

    @read_tool(mcp)
    def find_users(
        query: Query, workspace: Workspace = "", limit: Limit = 50, cursor: Cursor = ""
    ) -> dict:
        """Find directory candidates by name or ID using a bounded scan. Return all matching candidates; never choose between duplicate names automatically. Continue incomplete scans."""
        return reader.find_users(query, workspace, limit, cursor)
