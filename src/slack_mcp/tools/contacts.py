from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_bool,
    prop_cursor,
    prop_format,
    prop_limit,
    prop_query,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "slack_people",
        "Find/list people and DM IDs from shared cache. Clarify ambiguous matches.",
        obj_schema(
            {
                "query": prop_query(False, "Name, email, or U-ID."),
                "dm_only": prop_bool("Only existing DMs (default true)."),
                "workspace": prop_workspace(),
                "limit": prop_limit(20),
                "cursor": prop_cursor(),
                "format": prop_format(),
            }
        ),
        lambda query="", dm_only=True, workspace="", limit=20, cursor="", format="compact": reader.people_lookup(
            query=query,
            workspace=workspace,
            dm_only=dm_only,
            limit=limit,
            cursor=cursor,
            output_format=format,
        ),
    )
