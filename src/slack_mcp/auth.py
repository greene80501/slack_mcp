from __future__ import annotations
from dataclasses import dataclass, field
from datetime import datetime, timezone
from typing import Any
import re
from slack_mcp.policy import ReaderError, RequestBudget


@dataclass
class WorkspaceCredential:
    name: str
    url: str
    token: str = field(repr=False)
    d_cookie: str = field(repr=False)
    workspace_id: str = ""


@dataclass
class Credentials:
    workspaces: dict[str, WorkspaceCredential]
    extracted_at: datetime
    default_workspace_id: str | None = None


def load_credentials() -> Credentials:
    from slack_mcp.config import load_config
    from slack_mcp.credential_store import CredentialStore

    config = load_config()
    if not config.workspaces:
        raise ReaderError("NOT_CONFIGURED")
    store = CredentialStore()
    return Credentials(
        {w.workspace_id: store.load(w) for w in config.workspaces},
        datetime.now(timezone.utc),
        config.default_workspace_id,
    )


def get_workspace(creds: Credentials, name: str | None) -> WorkspaceCredential:
    selected = name or creds.default_workspace_id
    if not selected:
        raise ReaderError("WORKSPACE_REQUIRED")
    if selected in creds.workspaces:
        return creds.workspaces[selected]
    matches = [w for w in creds.workspaces.values() if w.name == selected]
    if len(matches) > 1:
        raise ReaderError("WORKSPACE_AMBIGUOUS")
    if not matches:
        raise ReaderError("WORKSPACE_NOT_FOUND")
    return matches[0]


def verify_identity(
    client: Any, workspace: WorkspaceCredential, budget: RequestBudget | None = None
) -> dict:
    data = client.request("auth.test", {}, budget or RequestBudget())
    if not workspace.workspace_id or data.get("team_id") != workspace.workspace_id:
        raise ReaderError("WORKSPACE_IDENTITY_MISMATCH")
    user_id = data.get("user_id")
    if (
        not isinstance(user_id, str)
        or re.fullmatch(r"[UW][A-Z0-9]{1,32}", user_id) is None
    ):
        raise ReaderError("IDENTITY_UNVERIFIED")
    return {"workspace_id": workspace.workspace_id, "user_id": user_id}
