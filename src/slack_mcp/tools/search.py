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
        "slack_search",
        "Search Slack (in:, from:, after:YYYY-MM-DD) with inline channel/author names.",
        obj_schema(
            {
                "query": prop_query(True, "Slack search query."),
                "sort": {
                    "type": "string",
                    "enum": ["score", "timestamp"],
                    "description": "score (default) or timestamp.",
                },
                "sort_dir": {
                    "type": "string",
                    "enum": ["asc", "desc"],
                    "description": "desc (default) or asc.",
                },
                "include_threads": prop_bool("Expand top threads inline."),
                "include_blocks": prop_bool("Include raw Block Kit JSON."),
                "workspace": prop_workspace(),
                "limit": prop_limit(50),
                "cursor": prop_cursor(),
                "format": prop_format(),
            },
            required=["query"],
        ),
        lambda query, sort="score", sort_dir="desc", include_threads=False, include_blocks=False, workspace="", limit=50, cursor="", format="compact": reader.search_messages(
            query,
            workspace,
            limit,
            sort,
            sort_dir,
            cursor,
            include_blocks=include_blocks,
            include_threads=include_threads,
            output_format=format,
        ),
    )
