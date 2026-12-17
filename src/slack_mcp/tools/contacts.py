from __future__ import annotations

from slack_mcp.tools.common import (
    obj_schema,
    prop_cursor,
    prop_limit,
    prop_query,
    prop_workspace,
)


def register(mcp, reader):
    mcp.register_tool(
        "find_conversation",
        "Preferred person-to-DM lookup. Reuses a private shared contact index; accepts name, email or exact user ID. Existing individual DMs only. Follow continuation until complete before selecting; ambiguous candidates require clarification. No message bodies are read. Page limit 1–100.",
        obj_schema(
            {
                "person_query": prop_query(),
                "workspace": prop_workspace(),
                "limit": prop_limit(20),
                "cursor": prop_cursor(),
            },
            required=["person_query"],
        ),
        lambda person_query, workspace="", limit=20, cursor="": reader.find_conversation(
            person_query, workspace, limit, cursor
        ),
    )

    mcp.register_tool(
        "list_recent_conversations",
        "List existing individual DMs by latest message time, with names and available unread metadata. Activity is cached for 60 seconds; contacts are shared between agent sessions. Follow continuation until scanning/sorting completes. History fallback measures top-level messages and can miss old-thread replies. No preview text, sidebar/view order, background polling or read-state changes. Page limit 1–100.",
        obj_schema(
            {
                "workspace": prop_workspace(),
                "limit": prop_limit(20),
                "cursor": prop_cursor(),
            }
        ),
        lambda workspace="", limit=20, cursor="": reader.list_recent_conversations(
            workspace, limit, cursor
        ),
    )
