from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_cursor,
    prop_direction,
    prop_limit,
    prop_query,
    prop_sort,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "search_messages",
        "Search Slack words/phrases with channel, person and date filters. Examples: in:orion, from:username, after:2026-01-01. Follow next_cursor and cite returned permalinks.",
        obj_schema(
            {
                "query": prop_query(),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "sort": prop_sort(),
                "sort_dir": prop_direction(),
                "cursor": prop_cursor(),
            },
            required=["query"],
        ),
        lambda query, workspace="", limit=50, sort="score", sort_dir="desc", cursor="": reader.search_messages(
            query, workspace, limit, sort, sort_dir, cursor
        ),
    )
