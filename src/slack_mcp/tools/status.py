from __future__ import annotations

from slack_mcp.tools.common import obj_schema


def register(mcp, reader):
    mcp.register_tool(
        "reader_status",
        "Report configuration, selected workspace IDs, pause state and process-local identity checks without decrypting credentials or contacting Slack.",
        obj_schema({}),
        lambda: reader.status(),
    )
