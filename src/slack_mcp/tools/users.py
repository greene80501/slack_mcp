from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_cursor,
    prop_limit,
    prop_query,
    prop_user_id,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "list_workspaces",
        "List selected workspace IDs and the configured default. Does not decrypt credentials. Select an explicit workspace if no default is configured.",
        obj_schema({}),
        lambda: reader.list_workspaces(),
    )

    mcp.register_tool(
        "list_users",
        "Read a bounded directory page. Follow continuation; a partial list does not establish that someone is absent.",
        obj_schema(
            {
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
            }
        ),
        lambda workspace="", limit=50, cursor="": reader.list_users(
            workspace, limit, cursor
        ),
    )

    mcp.register_tool(
        "get_user_info",
        "Read a user profile by exact ID. Resolve ambiguous names before choosing a conversation.",
        obj_schema(
            {"user_id": prop_user_id(), "workspace": prop_workspace()},
            required=["user_id"],
        ),
        lambda user_id, workspace="": reader.get_user_info(user_id, workspace),
    )

    mcp.register_tool(
        "find_users",
        "Find directory candidates by name or ID using a bounded scan. Return all matching candidates; never choose between duplicate names automatically. Continue incomplete scans.",
        obj_schema(
            {
                "query": prop_query(),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
            },
            required=["query"],
        ),
        lambda query, workspace="", limit=50, cursor="": reader.find_users(
            query, workspace, limit, cursor
        ),
    )
