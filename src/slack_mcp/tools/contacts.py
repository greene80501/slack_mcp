from slack_mcp.tools.common import read_tool, Workspace, Limit, Cursor, Query


def register(mcp, reader):
    @read_tool(mcp)
    def find_conversation(
        person_query: Query,
        workspace: Workspace = "",
        limit: Limit = 20,
        cursor: Cursor = "",
    ) -> dict:
        """Preferred person-to-DM lookup. Reuses a private shared contact index; accepts name, email or exact user ID. Existing individual DMs only. Follow continuation until complete before selecting; ambiguous candidates require clarification. No message bodies are read. Page limit 1–100."""
        return reader.find_conversation(person_query, workspace, limit, cursor)

    @read_tool(mcp)
    def list_recent_conversations(
        workspace: Workspace = "", limit: Limit = 20, cursor: Cursor = ""
    ) -> dict:
        """List existing individual DMs by latest message time, with names and available unread metadata. Activity is cached for 60 seconds; contacts are shared between agent sessions. Follow continuation until scanning/sorting completes. History fallback measures top-level messages and can miss old-thread replies. No preview text, sidebar/view order, background polling or read-state changes. Page limit 1–100."""
        return reader.list_recent_conversations(workspace, limit, cursor)
