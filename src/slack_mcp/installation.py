"""Install/remove only this reader's managed runtime; never authenticate implicitly."""

from __future__ import annotations
import json
import os
import shlex
import shutil
import subprocess
import uuid
from pathlib import Path
from slack_mcp.config import private_directory, load_config
from slack_mcp.credential_store import CredentialStore
from slack_mcp.policy import ReaderError, config_directory

MARKER = "# local-slack-mcp managed launcher"


def locations():
    return (
        Path.home() / "Library/Application Support/Local Slack MCP",
        Path.home() / ".local/bin/local-slack-mcp",
    )


def _managed(path: Path) -> bool:
    try:
        return (
            json.loads((path / "INSTALL-INFO.json").read_text()).get("application")
            == "local-slack-mcp"
        )
    except (OSError, ValueError, AttributeError):
        return False


def install(support: Path | None = None, launcher: Path | None = None) -> dict:
    default_support, default_launcher = locations()
    support = support or default_support
    launcher = launcher or default_launcher
    runtime = support / "runtime"
    if (
        launcher.is_symlink()
        or (launcher.exists() and MARKER not in launcher.read_text())
        or (runtime.exists() and not _managed(runtime))
    ):
        raise ReaderError("INSTALL_CONFLICT")
    private_directory(support)
    if runtime.is_symlink():
        raise ReaderError("INSTALL_CONFLICT")
    uv = shutil.which("uv")
    if not uv:
        raise ReaderError("UV_REQUIRED")
    source = Path(__file__).resolve().parents[2]
    if not all(
        (source / f).is_file() for f in ("pyproject.toml", "uv.lock", "LICENSE.md")
    ):
        raise ReaderError("SOURCE_CHECKOUT_REQUIRED")
    stage = support / ("install-" + uuid.uuid4().hex)
    backup = support / ("previous-" + uuid.uuid4().hex)
    stage.mkdir(mode=0o700)
    replaced = False
    try:
        for file in ("pyproject.toml", "uv.lock", "LICENSE.md", "README.md"):
            shutil.copy2(source / file, stage / file)
        shutil.copytree(
            source / "src",
            stage / "src",
            ignore=shutil.ignore_patterns("__pycache__", "*.pyc"),
        )
        result = subprocess.run(
            [
                uv,
                "sync",
                "--frozen",
                "--extra",
                "setup",
                "--no-editable",
                "--managed-python",
                "--python",
                "3.11",
                "--project",
                str(stage),
            ],
            capture_output=True,
            text=True,
            timeout=300,
        )
        if result.returncode:
            raise ReaderError("DEPENDENCY_INSTALL_FAILED")
        (stage / "INSTALL-INFO.json").write_text(
            json.dumps(
                {
                    "application": "local-slack-mcp",
                    "version": "0.2.0",
                    "upstream": "46004b877b3d8b109451fa52590fd10b8735e3b1",
                }
            )
        )
        if runtime.exists():
            runtime.rename(backup)
            replaced = True
        stage.rename(runtime)
        launcher.parent.mkdir(parents=True, exist_ok=True)
        temporary = launcher.parent / (".local-slack-mcp-" + uuid.uuid4().hex)
        try:
            temporary.write_text(
                "#!/bin/sh\n"
                + MARKER
                + "\nexec "
                + shlex.quote(str(runtime / ".venv/bin/python"))
                + ' -m slack_mcp.cli "$@"\n'
            )
            temporary.chmod(0o755)
            temporary.replace(launcher)
        except Exception:
            temporary.unlink(missing_ok=True)
            shutil.rmtree(runtime)
            if replaced:
                backup.rename(runtime)
                replaced = False
            raise
        if replaced:
            shutil.rmtree(backup)
        return {
            "installed": True,
            "launcher": str(launcher),
            "configured": False,
            "next": "Run setup explicitly; no credentials were read during installation.",
        }
    except ReaderError:
        raise
    except Exception:
        raise ReaderError("INSTALL_FAILED") from None
    finally:
        if stage.exists():
            shutil.rmtree(stage)


def uninstall(
    support: Path | None = None,
    launcher: Path | None = None,
    config_path: Path | None = None,
    store: CredentialStore | None = None,
) -> dict:
    default_support, default_launcher = locations()
    support = support or default_support
    launcher = launcher or default_launcher
    config_path = config_path or config_directory() / "config.json"
    runtime = support / "runtime"
    if runtime.is_symlink() or (runtime.exists() and not _managed(runtime)):
        raise ReaderError("INSTALL_CONFLICT")
    if launcher.is_symlink() or (
        launcher.exists() and MARKER not in launcher.read_text()
    ):
        raise ReaderError("INSTALL_CONFLICT")
    cfg = load_config(config_path)
    from slack_mcp.metadata import MetadataCache

    MetadataCache(config_path.parent / "metadata.sqlite3").clear()
    if cfg.workspaces or cfg.retired_refs:
        credential_store = store or CredentialStore()
        for ref in [w.credential_ref for w in cfg.workspaces] + cfg.retired_refs:
            credential_store.delete(ref)
    # Registration cleanup is handled through the specific tracked host entries, never broad config deletion.
    from slack_mcp.hosts import unregister_tracked

    unregister_tracked(config_path.parent)
    config_path.unlink(missing_ok=True)
    (config_path.parent / "paused").unlink(missing_ok=True)
    snapshots = config_path.parent / "setup-snapshots"
    if snapshots.is_dir() and not snapshots.is_symlink():
        from slack_mcp.desktop_session import clean_stale_snapshots

        clean_stale_snapshots(snapshots)
    launcher.unlink(missing_ok=True)
    if runtime.exists():
        shutil.rmtree(runtime)
    return {"uninstalled": True, "slack_app_data_unchanged": True}
