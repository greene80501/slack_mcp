from slack_mcp.tools.common import read_tool


def register(mcp, reader):
    @read_tool(mcp)
    def reader_status() -> dict:
        """Report configuration, selected workspace IDs, pause state and process-local identity checks without decrypting credentials or contacting Slack."""
        return reader.status()
