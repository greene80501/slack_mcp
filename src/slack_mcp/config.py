"""Non-secret workspace configuration. Credentials are never serialized here."""

from __future__ import annotations
import json
import os
import re
import tempfile
from dataclasses import asdict, dataclass, field
from pathlib import Path
from urllib.parse import urlparse
from slack_mcp.policy import ReaderError, config_directory


@dataclass(frozen=True)
class WorkspaceSelection:
    workspace_id: str
    name: str
    url: str
    credential_ref: str


@dataclass
class Config:
    workspaces: list[WorkspaceSelection]
    default_workspace_id: str | None = None
    retired_refs: list[str] = field(default_factory=list)


def valid_ref(value: str) -> bool:
    return (
        isinstance(value, str)
        and re.fullmatch(r"T[A-Z0-9]{1,32}-[a-f0-9]{32}", value) is not None
    )


def _validate(config: Config) -> None:
    ids = set()
    for ws in config.workspaces:
        parsed = urlparse(ws.url)
        if (
            not re.fullmatch(r"T[A-Z0-9]{1,32}", ws.workspace_id)
            or ws.workspace_id in ids
            or not isinstance(ws.name, str)
            or not 1 <= len(ws.name) <= 200
            or parsed.scheme != "https"
            or not parsed.hostname
            or not parsed.hostname.endswith(".slack.com")
            or parsed.username
            or parsed.password
            or parsed.port
            or parsed.query
            or parsed.fragment
            or not valid_ref(ws.credential_ref)
            or not ws.credential_ref.startswith(ws.workspace_id + "-")
        ):
            raise ReaderError("INVALID_CONFIG")
        ids.add(ws.workspace_id)
    if (
        config.default_workspace_id is not None
        and config.default_workspace_id not in ids
    ):
        raise ReaderError("INVALID_CONFIG")
    if any(not valid_ref(ref) for ref in config.retired_refs):
        raise ReaderError("INVALID_CONFIG")


def private_directory(path: Path) -> None:
    if path.is_symlink():
        raise ReaderError("UNSAFE_CONFIG_PATH")
    path.mkdir(parents=True, exist_ok=True, mode=0o700)
    if path.stat().st_uid != os.getuid():
        raise ReaderError("UNSAFE_CONFIG_PATH")
    path.chmod(0o700)


def load_config(path: Path | None = None) -> Config:
    path = path or config_directory() / "config.json"
    if path.is_symlink():
        raise ReaderError("UNSAFE_CONFIG_PATH")
    if not path.exists():
        return Config([])
    try:
        data = json.loads(path.read_text())
        if not isinstance(data, dict) or set(data) - {
            "workspaces",
            "default_workspace_id",
            "retired_refs",
        }:
            raise ValueError
        cfg = Config(
            [WorkspaceSelection(**w) for w in data["workspaces"]],
            data.get("default_workspace_id"),
            data.get("retired_refs", []),
        )
        _validate(cfg)
        return cfg
    except (ValueError, TypeError, KeyError, AttributeError, OSError):
        raise ReaderError("INVALID_CONFIG") from None


def save_config(config: Config, path: Path | None = None) -> None:
    path = path or config_directory() / "config.json"
    _validate(config)
    private_directory(path.parent)
    if path.is_symlink():
        raise ReaderError("UNSAFE_CONFIG_PATH")
    fd, name = tempfile.mkstemp(dir=path.parent, prefix=".config-", suffix=".tmp")
    temp = Path(name)
    try:
        os.fchmod(fd, 0o600)
        with os.fdopen(fd, "w") as out:
            json.dump(asdict(config), out, indent=2)
            out.flush()
            os.fsync(out.fileno())
        temp.replace(path)
    finally:
        temp.unlink(missing_ok=True)


def select_workspace(config: Config, workspace_id: str | None) -> WorkspaceSelection:
    selected = workspace_id or config.default_workspace_id
    if not selected:
        raise ReaderError("WORKSPACE_REQUIRED")
    exact = [w for w in config.workspaces if w.workspace_id == selected]
    candidates = exact or [w for w in config.workspaces if w.name == selected]
    if len(candidates) > 1:
        raise ReaderError("WORKSPACE_AMBIGUOUS")
    if not candidates:
        raise ReaderError("WORKSPACE_NOT_FOUND")
    return candidates[0]
