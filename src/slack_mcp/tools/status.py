from __future__ import annotations

from slack_mcp.tools.common import obj_schema


def register(mcp, reader):
    mcp.register_tool(
        "slack_status",
        "List workspaces, default workspace, pause state, and cache stats (offline).",
        obj_schema({}),
        lambda: reader.status(),
    )
