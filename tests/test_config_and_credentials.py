from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from slack_mcp.auth import WorkspaceCredential
from slack_mcp.config import (
    Config,
    WorkspaceSelection,
    load_config,
    save_config,
    select_workspace,
)
from slack_mcp.credential_store import CredentialStore
from slack_mcp.policy import ReaderError
from slack_mcp.setup import persist_selection
from tests.conftest import MemoryKeyring, TEST_COOKIE, TEST_TOKEN


class TestConfig:
    def test_save_load_and_permissions(self, tmp_path: Path) -> None:
        path = tmp_path / "cfg" / "config.json"
        ref = "T12345-" + "a" * 32
        cfg = Config(
            workspaces=[
                WorkspaceSelection("T12345", "Acme", "https://acme.slack.com/", ref)
            ],
            default_workspace_id="T12345",
        )
        save_config(cfg, path)
        assert stat.S_IMODE(path.stat().st_mode) == 0o600
        assert stat.S_IMODE(path.parent.stat().st_mode) == 0o700
        loaded = load_config(path)
        assert loaded == cfg

    def test_rejects_non_slack_url_or_symlink(self, tmp_path: Path) -> None:
        path = tmp_path / "config.json"
        ref = "T12345-" + "a" * 32
        bad = Config(
            workspaces=[
                WorkspaceSelection("T12345", "Acme", "https://evil.example.com/", ref)
            ],
            default_workspace_id="T12345",
        )
        with pytest.raises(ReaderError) as exc:
            save_config(bad, path)
        assert exc.value.code == "INVALID_CONFIG"

        target = tmp_path / "real.json"
        target.write_text("{}")
        link = tmp_path / "link.json"
        os.symlink(target, link)
        with pytest.raises(ReaderError) as exc2:
            load_config(link)
        assert exc2.value.code == "UNSAFE_CONFIG_PATH"

    def test_select_workspace_resolution(self) -> None:
        ref1 = "T111-" + "a" * 32
        ref2 = "T222-" + "b" * 32
        cfg = Config(
            workspaces=[
                WorkspaceSelection("T111", "Shared", "https://one.slack.com/", ref1),
                WorkspaceSelection("T222", "Shared", "https://two.slack.com/", ref2),
            ],
            default_workspace_id=None,
        )
        with pytest.raises(ReaderError) as exc:
            select_workspace(cfg, "")
        assert exc.value.code == "WORKSPACE_REQUIRED"

        assert select_workspace(cfg, "T111").workspace_id == "T111"
        with pytest.raises(ReaderError) as exc2:
            select_workspace(cfg, "Shared")
        assert exc2.value.code == "WORKSPACE_AMBIGUOUS"

        with pytest.raises(ReaderError) as exc3:
            select_workspace(cfg, "T999")
        assert exc3.value.code == "WORKSPACE_NOT_FOUND"


class TestCredentialStoreAndRotation:
    def test_save_load_delete_and_validation(self) -> None:
        backend = MemoryKeyring()
        store = CredentialStore(backend=backend)
        cred = WorkspaceCredential(
            "Acme", "https://acme.slack.com/", TEST_TOKEN, TEST_COOKIE, "T12345"
        )
        ref = store.save(cred)
        ws = WorkspaceSelection("T12345", "Acme", "https://acme.slack.com/", ref)
        loaded = store.load(ws)
        assert loaded.token == TEST_TOKEN
        assert loaded.d_cookie == TEST_COOKIE

        store.delete(ref)
        with pytest.raises(ReaderError) as exc:
            store.load(ws)
        assert exc.value.code == "SESSION_MISSING"

        bad = WorkspaceCredential(
            "Acme", "https://acme.slack.com/", "xoxb-not-allowed", TEST_COOKIE, "T12345"
        )
        with pytest.raises(ReaderError) as exc2:
            store.save(bad)
        assert exc2.value.code == "INVALID_SESSION"

    def test_persist_selection_atomic_rotation_and_retired_cleanup(
        self, tmp_path: Path
    ) -> None:
        path = tmp_path / "config.json"
        backend = MemoryKeyring()
        store = CredentialStore(backend=backend)
        s1 = [
            WorkspaceCredential(
                "Acme", "https://acme.slack.com/", TEST_TOKEN, TEST_COOKIE, "T12345"
            )
        ]
        cfg1 = persist_selection(s1, ["T12345"], "T12345", path, store)
        old_ref = cfg1.workspaces[0].credential_ref
        assert backend.get_password("local-slack-mcp", old_ref) is not None

        # Rotate credentials while delete fails -> old_ref tracked in retired_refs
        backend.fail_on.add("delete")
        s2 = [
            WorkspaceCredential(
                "Acme",
                "https://acme.slack.com/",
                "xoxc-new-token",
                "xoxd-new-cookie",
                "T12345",
            )
        ]
        cfg2 = persist_selection(s2, ["T12345"], "T12345", path, store)
        assert cfg2.workspaces[0].credential_ref != old_ref
        assert old_ref in cfg2.retired_refs

        # Next rotation succeeds cleanup
        backend.fail_on.clear()
        cfg3 = persist_selection(s2, ["T12345"], "T12345", path, store)
        assert cfg3.retired_refs == []
        assert backend.get_password("local-slack-mcp", old_ref) is None
