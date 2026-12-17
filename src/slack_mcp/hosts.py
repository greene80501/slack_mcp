"""Track and edit only the reader's exact entry in local host configurations (stdlib-only)."""

from __future__ import annotations

import json
import os
import re
import tempfile
import tomllib
from pathlib import Path

from slack_mcp.config import private_directory
from slack_mcp.policy import ReaderError, config_directory

NAME = "local-slack-mcp"
_TOML_SECTION_HEADER = f'[mcp_servers."{NAME}"]'
_TOML_SECTION_RE = re.compile(
    r"(?ms)^\[mcp_servers\.(?:\""
    + re.escape(NAME)
    + r"\"|"
    + re.escape(NAME)
    + r")\]\n.*?(?=^\[|\Z)"
)


def _atomic(path: Path, text: str) -> None:
    if path.is_symlink():
        raise ReaderError("UNSAFE_CONFIG_PATH")
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".slack-mcp-", suffix=".tmp")
    temp = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as f:
            f.write(text)
            f.flush()
            os.fsync(f.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def _read(path: Path, format: str):
    if path.is_symlink():
        raise ReaderError("UNSAFE_CONFIG_PATH")
    try:
        raw = path.read_text() if path.exists() else ""
        if format == "json":
            return (json.loads(raw) if raw else {}), "mcpServers", raw
        if format == "toml":
            return (tomllib.loads(raw) if raw else {}), "mcp_servers", raw
        raise ReaderError("INVALID_CONFIG_FORMAT")
    except (ValueError, OSError):
        raise ReaderError("HOST_CONFIG_INVALID") from None


def _render_toml_section(entry: dict) -> str:
    cmd = json.dumps(entry["command"])
    args = "[" + ", ".join(json.dumps(a) for a in entry["args"]) + "]"
    return f"{_TOML_SECTION_HEADER}\ncommand = {cmd}\nargs = {args}\n"


def _records(tracking: Path):
    path = tracking / "registrations.json"
    if path.is_symlink():
        raise ReaderError("UNSAFE_CONFIG_PATH")
    try:
        records = json.loads(path.read_text()) if path.exists() else []
        if not isinstance(records, list) or any(
            not isinstance(r, dict) or set(r) != {"path", "format", "entry"}
            for r in records
        ):
            raise ValueError
        return records
    except (OSError, ValueError):
        raise ReaderError("REGISTRATION_TRACKING_INVALID") from None


def register_host(
    path: Path, format: str, launcher: Path | None = None, tracking: Path | None = None
) -> dict:
    from slack_mcp.installation import locations

    tracking = tracking or config_directory()
    launcher = launcher or locations()[1]
    path = path.absolute()
    data, key, raw = _read(path, format)
    if not isinstance(data, dict):
        raise ReaderError("HOST_CONFIG_INVALID")
    servers = data.get(key, {})
    if not isinstance(servers, dict):
        raise ReaderError("HOST_CONFIG_INVALID")
    entry = {"command": str(launcher), "args": ["--stdio"]}
    if format == "json":
        entry = {"type": "stdio", **entry}
    existing = servers.get(NAME)
    if existing is not None and dict(existing) != entry:
        raise ReaderError("REGISTRATION_CONFLICT")
    records = _records(tracking)
    records = [r for r in records if r["path"] != str(path)]
    records.append({"path": str(path), "format": format, "entry": entry})
    private_directory(tracking)
    _atomic(tracking / "registrations.json", json.dumps(records, indent=2))
    if format == "json":
        if key not in data:
            data[key] = {}
        data[key][NAME] = entry
        _atomic(path, json.dumps(data, indent=2) + "\n")
    else:
        if existing is None:
            sep = "\n" if raw and not raw.endswith("\n\n") else ""
            if raw and not raw.endswith("\n"):
                sep = "\n\n"
            updated = raw + sep + _render_toml_section(entry)
            # Validate resulting TOML parses identically
            parsed = tomllib.loads(updated)
            if parsed.get("mcp_servers", {}).get(NAME) != entry:
                raise ReaderError("HOST_CONFIG_INVALID")
            _atomic(path, updated)
    return {
        "registered": True,
        "server": NAME,
        "config": str(path),
        "restart_host_required": True,
    }


def unregister_tracked(tracking: Path | None = None) -> None:
    tracking = tracking or config_directory()
    records = _records(tracking)
    for record in records:
        path = Path(record["path"])
        data, key, raw = _read(path, record["format"])
        servers = data.get(key, {})
        existing = servers.get(NAME) if isinstance(servers, dict) else None
        if existing is None:
            continue
        if dict(existing) != record["entry"]:
            raise ReaderError("REGISTRATION_CHANGED")
        if record["format"] == "json":
            del servers[NAME]
            _atomic(path, json.dumps(data, indent=2) + "\n")
        else:
            updated = _TOML_SECTION_RE.sub("", raw).rstrip() + "\n"
            if updated == "\n":
                updated = ""
            if updated:
                tomllib.loads(updated)
            _atomic(path, updated)
    (tracking / "registrations.json").unlink(missing_ok=True)
