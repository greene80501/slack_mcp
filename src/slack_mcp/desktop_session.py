"""Setup-only extraction from a private snapshot, never a writable live Slack database."""

from __future__ import annotations
import fcntl
import os
import re
import shutil
import sqlite3
import subprocess
import uuid
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from slack_mcp.auth import WorkspaceCredential
from slack_mcp.config import private_directory
from slack_mcp.policy import ReaderError, config_directory


@dataclass(frozen=True)
class Snapshot:
    leveldb: Path
    cookies: Path


def slack_running() -> bool:
    result = subprocess.run(["/usr/bin/pgrep", "-x", "Slack"], capture_output=True)
    if result.returncode not in (0, 1):
        raise ReaderError("PROCESS_CHECK_FAILED")
    return result.returncode == 0


def _fingerprint(base: Path) -> dict:
    result = {}
    for p in base.rglob("*"):
        if p.is_symlink():
            raise ReaderError("UNSAFE_STORAGE_PATH")
        if p.is_file():
            st = p.stat()
            result[str(p.relative_to(base))] = (st.st_size, st.st_mtime_ns)
    return result


def _clean_locked(root: Path):
    for p in root.iterdir():
        if (
            re.fullmatch(r"session-[a-f0-9]{32}", p.name)
            and p.lstat().st_uid == os.getuid()
        ):
            if p.is_symlink():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p)


def clean_stale_snapshots(root: Path):
    private_directory(root)
    fd = os.open(root / ".lock", os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReaderError("SETUP_IN_PROGRESS") from None
        _clean_locked(root)
    finally:
        os.close(fd)


@contextmanager
def desktop_snapshot(home: Path | None = None, root: Path | None = None):
    home = home or Path.home()
    root = root or config_directory() / "setup-snapshots"
    if slack_running():
        raise ReaderError("SLACK_RUNNING")
    bases = [
        home / "Library/Application Support/Slack",
        home
        / "Library/Containers/com.tinyspeck.slackmacgap/Data/Library/Application Support/Slack",
    ]
    found = [b for b in bases if (b / "Local Storage/leveldb").is_dir()]
    if not found:
        raise ReaderError("SLACK_STORAGE_NOT_FOUND")
    if len(found) != 1:
        raise ReaderError("AMBIGUOUS_SLACK_INSTALLATION")
    base = found[0]
    cookie = next(
        (p for p in [base / "Cookies", base / "Network/Cookies"] if p.is_file()), None
    )
    if cookie is None:
        raise ReaderError("SLACK_COOKIE_NOT_FOUND")
    private_directory(root)
    lock_path = root / ".lock"
    if lock_path.is_symlink():
        raise ReaderError("UNSAFE_STORAGE_PATH")
    fd = os.open(lock_path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
    folder = None
    try:
        try:
            fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise ReaderError("SETUP_IN_PROGRESS") from None
        _clean_locked(root)
        before = _fingerprint(base / "Local Storage/leveldb")
        folder = root / ("session-" + uuid.uuid4().hex)
        folder.mkdir(mode=0o700)
        shutil.copytree(base / "Local Storage/leveldb", folder / "leveldb")
        if cookie.is_symlink():
            raise ReaderError("UNSAFE_STORAGE_PATH")
        cookie_before = (cookie.stat().st_size, cookie.stat().st_mtime_ns)
        shutil.copy2(cookie, folder / "Cookies")
        for suffix in ["-wal", "-shm"]:
            side = Path(str(cookie) + suffix)
            if side.is_symlink():
                raise ReaderError("UNSAFE_STORAGE_PATH")
            if side.is_file():
                shutil.copy2(side, folder / ("Cookies" + suffix))
        if slack_running():
            raise ReaderError("SLACK_RESTARTED")
        if before != _fingerprint(base / "Local Storage/leveldb") or cookie_before != (
            cookie.stat().st_size,
            cookie.stat().st_mtime_ns,
        ):
            raise ReaderError("STORAGE_CHANGED")
        yield Snapshot(folder / "leveldb", folder / "Cookies")
    finally:
        if folder is not None:
            shutil.rmtree(folder, ignore_errors=True)
        os.close(fd)


def _read_cookie(path: Path) -> str:
    try:
        with sqlite3.connect(path.resolve().as_uri() + "?mode=ro", uri=True) as db:
            version_row = db.execute(
                "SELECT value FROM meta WHERE key='version'"
            ).fetchone()
            version = int(version_row[0]) if version_row else 0
            rows = db.execute(
                "SELECT value,encrypted_value FROM cookies WHERE name='d' AND host_key IN ('slack.com','.slack.com')"
            ).fetchall()
        if not rows:
            raise ReaderError("SLACK_COOKIE_NOT_FOUND")
        for plaintext, encrypted in rows:
            if isinstance(plaintext, str) and plaintext.startswith("xoxd-"):
                return plaintext
            if encrypted and bytes(encrypted)[:3] in (b"v10", b"v11"):
                from slack_mcp.credential_store import macos_keychain

                backend = macos_keychain()
                material = None
                for account in ["Slack Key", "Slack App Store Key"]:
                    try:
                        material = backend.get_password("Slack Safe Storage", account)
                    except Exception:
                        raise ReaderError("KEYCHAIN_DENIED") from None
                    if material:
                        break
                if not material:
                    raise ReaderError("SLACK_KEYCHAIN_ITEM_MISSING")
                from cryptography.hazmat.primitives.kdf.pbkdf2 import PBKDF2HMAC
                from cryptography.hazmat.primitives.hashes import SHA1
                from pycookiecheat.chrome import chrome_decrypt

                raw = material.encode() if isinstance(material, str) else material
                key = PBKDF2HMAC(
                    algorithm=SHA1(), length=16, salt=b"saltysalt", iterations=1003
                ).derive(raw)
                cookie = chrome_decrypt(bytes(encrypted), key, b" " * 16, version)
                if cookie.startswith("xoxd-"):
                    return cookie
        raise ReaderError("UNSUPPORTED_COOKIE_FORMAT")
    except ReaderError:
        raise
    except Exception:
        raise ReaderError("UNSUPPORTED_STORAGE") from None


def extract_sessions(snapshot: Snapshot) -> list[WorkspaceCredential]:
    try:
        import leveldb
        from slacktokens import _parse_local_config

        db = leveldb.LevelDB(str(snapshot.leveldb), create_if_missing=False)
        try:
            raw = next(
                value for key, value in db.RangeIter() if b"localConfig_v2" in key
            )
            data = _parse_local_config(raw)
        finally:
            del db
        cookie = _read_cookie(snapshot.cookies)
        sessions = []
        for workspace_id, team in data["teams"].items():
            if not re.fullmatch(r"T[A-Z0-9]{1,32}", workspace_id):
                continue
            # Enterprise organization entries are not substituted for workspace identities.
            token = team.get("token", "")
            if isinstance(token, str) and token.startswith("xoxc-"):
                sessions.append(
                    WorkspaceCredential(
                        team["name"], team["url"], token, cookie, workspace_id
                    )
                )
        if not sessions:
            raise ReaderError("NO_WORKSPACE_SESSIONS")
        return sessions
    except ReaderError:
        raise
    except Exception:
        raise ReaderError("UNSUPPORTED_STORAGE") from None
