"""Explicit setup lifecycle; never available through MCP."""

from __future__ import annotations
from pathlib import Path
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.config import Config, WorkspaceSelection, load_config, save_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.policy import ReaderError


def persist_selection(
    sessions: list[WorkspaceCredential],
    selected_ids: list[str],
    default_id: str,
    path: Path,
    store: CredentialStore,
) -> Config:
    available = {w.workspace_id: w for w in sessions}
    if (
        not selected_ids
        or len(set(selected_ids)) != len(selected_ids)
        or any(w not in available for w in selected_ids)
        or default_id not in selected_ids
    ):
        raise ReaderError("INVALID_WORKSPACE_SELECTION")
    old = load_config(path)
    staged = []
    try:
        selected = []
        for workspace_id in selected_ids:
            ws = available[workspace_id]
            ref = store.save(ws)
            staged.append(ref)
            selected.append(WorkspaceSelection(ws.workspace_id, ws.name, ws.url, ref))
        retired = old.retired_refs + [w.credential_ref for w in old.workspaces]
        cfg = Config(selected, default_id, retired)
        save_config(cfg, path)
    except Exception as error:
        for ref in staged:
            try:
                store.delete(ref)
            except ReaderError:
                pass
        if isinstance(error, ReaderError):
            raise
        raise ReaderError("CONFIG_SAVE_FAILED") from None
    pending = []
    for ref in cfg.retired_refs:
        try:
            store.delete(ref)
        except ReaderError:
            pending.append(ref)
    cfg.retired_refs = pending
    try:
        save_config(cfg, path)
    except OSError:
        pass  # Previous atomic config still tracks retired refs safely.
    return cfg


def main() -> None:
    from slack_mcp.cli import main as run

    run(["setup"])


if __name__ == "__main__":
    main()
