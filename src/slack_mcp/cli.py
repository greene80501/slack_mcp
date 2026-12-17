"""Local lifecycle commands are deliberately separate from the MCP read tools."""

from __future__ import annotations
import json
import sys
from slack_mcp.policy import ReaderError, config_directory


def _setup(args):
    import subprocess
    import time
    from slack_mcp.config import load_config
    from slack_mcp.desktop_session import (
        slack_running,
        desktop_snapshot,
        extract_sessions,
    )
    from slack_mcp.credential_store import CredentialStore
    from slack_mcp.auth import verify_identity
    from slack_mcp.client import SlackClient
    from slack_mcp.setup import persist_selection

    was_running = slack_running()
    did_quit = False
    try:
        if was_running:
            if not args.quit_slack:
                raise ReaderError("SLACK_RUNNING_USE_EXPLICIT_QUIT_FLAG")
            result = subprocess.run(
                ["/usr/bin/osascript", "-e", 'tell application "Slack" to quit'],
                capture_output=True,
                timeout=20,
            )
            if result.returncode:
                raise ReaderError("SLACK_QUIT_FAILED")
            did_quit = True
            deadline = time.monotonic() + 10
            while slack_running() and time.monotonic() < deadline:
                time.sleep(0.1)
            if slack_running():
                raise ReaderError("SLACK_QUIT_FAILED")
        with desktop_snapshot() as snapshot:
            if did_quit and args.reopen:
                result = subprocess.run(
                    ["/usr/bin/open", "-g", "-a", "Slack"],
                    capture_output=True,
                    timeout=20,
                )
                if result.returncode:
                    raise ReaderError("SLACK_REOPEN_FAILED")
                did_quit = False
            sessions = extract_sessions(snapshot)
        available = [
            {"workspace_id": w.workspace_id, "name": w.name, "url": w.url}
            for w in sessions
        ]
        if args.list:
            print(json.dumps({"available_workspaces": available}))
            return
        selectors = args.workspace or []
        default = args.default
        if args.command == "refresh" and not selectors:
            old = load_config()
            selectors = [w.workspace_id for w in old.workspaces]
            default = default or old.default_workspace_id
        if not selectors:
            print(json.dumps({"available_workspaces": available}), flush=True)
            if not sys.stdin.isatty():
                raise ReaderError("WORKSPACE_SELECTION_REQUIRED")
            selectors = (
                input("Workspace IDs to enable (comma separated): ").strip().split(",")
            )
        selected = []
        for selector in selectors:
            candidates = [
                w for w in sessions if w.workspace_id == selector or w.name == selector
            ]
            if len(candidates) != 1:
                raise ReaderError(
                    "WORKSPACE_AMBIGUOUS" if candidates else "WORKSPACE_NOT_FOUND"
                )
            if candidates[0].workspace_id not in selected:
                selected.append(candidates[0].workspace_id)
        if not default:
            if len(selected) == 1:
                default = selected[0]
            elif sys.stdin.isatty():
                default = input("Default workspace ID: ").strip()
            else:
                raise ReaderError("DEFAULT_WORKSPACE_REQUIRED")
        matches = [
            w.workspace_id
            for w in sessions
            if w.workspace_id in selected
            and (w.workspace_id == default or w.name == default)
        ]
        if len(matches) != 1:
            raise ReaderError("INVALID_WORKSPACE_SELECTION")
        for ws in sessions:
            if ws.workspace_id in selected:
                with SlackClient(ws) as client:
                    verify_identity(client, ws)
        cfg = persist_selection(
            sessions,
            selected,
            matches[0],
            config_directory() / "config.json",
            CredentialStore(),
        )
        print(
            json.dumps(
                {
                    "configured": True,
                    "workspaces": [
                        {"workspace_id": w.workspace_id, "name": w.name}
                        for w in cfg.workspaces
                    ],
                    "default_workspace_id": cfg.default_workspace_id,
                    "cleanup_pending": bool(cfg.retired_refs),
                }
            )
        )
    finally:
        if did_quit and args.reopen:
            subprocess.run(
                ["/usr/bin/open", "-g", "-a", "Slack"], capture_output=True, timeout=20
            )


def main(argv: list[str] | None = None) -> int:
    # Fast-path --stdio before importing argparse/config/subprocess for instant MCP spin-up
    effective = sys.argv[1:] if argv is None else argv
    if effective == ["--stdio"]:
        from slack_mcp.server import main as serve

        serve()
        return 0

    import argparse
    import os
    import subprocess
    import time
    from pathlib import Path
    from slack_mcp.config import private_directory

    parser = argparse.ArgumentParser(
        description="Local read-only Slack MCP. Setup and local controls are never exposed as agent tools."
    )
    parser.add_argument("--stdio", action="store_true")
    commands = parser.add_subparsers(dest="command")
    for name in ("status", "pause", "resume", "install", "uninstall", "clear-cache"):
        commands.add_parser(name)
    for name in ("setup", "refresh"):
        p = commands.add_parser(name)
        p.add_argument("--workspace", action="append")
        p.add_argument("--default")
        p.add_argument("--quit-slack", action="store_true")
        p.add_argument("--reopen", action="store_true")
        p.add_argument("--list", action="store_true")
    registration = commands.add_parser("register")
    registration.add_argument("--config", type=Path, required=True)
    registration.add_argument("--format", choices=("json", "toml"), required=True)
    args = parser.parse_args(argv)
    try:
        if args.stdio:
            if args.command:
                raise ReaderError("INVALID_ARGUMENT")
            from slack_mcp.server import main as serve

            serve()
            return 0
        if args.command == "status":
            from slack_mcp.reader import ReaderService

            print(json.dumps(ReaderService().status()))
        elif args.command in ("pause", "resume"):
            directory = config_directory()
            private_directory(directory)
            marker = directory / "paused"
            if marker.is_symlink():
                raise ReaderError("UNSAFE_CONFIG_PATH")
            if args.command == "pause":
                fd = os.open(marker, os.O_CREAT | os.O_WRONLY | os.O_NOFOLLOW, 0o600)
                os.close(fd)
            else:
                marker.unlink(missing_ok=True)
            print(
                json.dumps(
                    {
                        "paused": args.command == "pause",
                        "in_flight_requests": "cannot_be_retracted",
                    }
                )
            )
        elif args.command == "clear-cache":
            from slack_mcp.metadata import MetadataCache

            MetadataCache().clear()
            print(json.dumps({"cache_cleared": True}))
        elif args.command == "install":
            from slack_mcp.installation import install

            print(json.dumps(install()))
        elif args.command == "uninstall":
            from slack_mcp.installation import uninstall

            print(json.dumps(uninstall()))
        elif args.command == "register":
            from slack_mcp.hosts import register_host

            print(json.dumps(register_host(args.config, args.format)))
        elif args.command in ("setup", "refresh"):
            _setup(args)
        else:
            parser.print_help()
            return 2
        return 0
    except ReaderError as error:
        print(
            json.dumps({"error": error.code, "retry_after": error.retry_after}),
            file=sys.stderr,
        )
        return 1
    except KeyboardInterrupt:
        print('{"error":"CANCELLED"}', file=sys.stderr)
        return 130
    except Exception:
        print('{"error":"LOCAL_OPERATION_FAILED"}', file=sys.stderr)
        return 1


if __name__ == "__main__":
    raise SystemExit(main())
