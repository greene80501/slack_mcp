"""Owner-private, account-scoped metadata. No message or credential storage."""

from __future__ import annotations

from contextlib import contextmanager, closing
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import time

from slack_mcp.config import private_directory
from slack_mcp import policy
from slack_mcp.policy import ReaderError

TTL = {"catalog": 600, "profile": 86400, "activity": 60}
FIELDS = {
    "catalog": {
        "id",
        "user",
        "is_im",
        "is_open",
        "latest_ts",
        "last_read",
        "unread_count",
    },
    "profile": {
        "id",
        "name",
        "real_name",
        "display_name",
        "email",
        "title",
        "is_bot",
        "deleted",
        "tz",
    },
    "activity": {"latest_ts", "last_read", "unread_count", "is_open"},
}


def _validate(kind, value):
    if kind not in FIELDS:
        raise ReaderError("INVALID_METADATA")
    rows = value if kind == "catalog" else [value]
    if not isinstance(rows, list) or len(rows) > 5000:
        raise ReaderError("INVALID_METADATA")
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) - FIELDS[kind]
            or any(type(v) not in (str, int, bool, type(None)) for v in row.values())
        ):
            raise ReaderError("INVALID_METADATA")


class MetadataCache:
    def __init__(self, path: Path | None = None, clock=time.time):
        self.path = path or policy.config_directory() / "metadata.sqlite3"
        self.clock = clock

    @contextmanager
    def _locked(self, budget=None):
        private_directory(self.path.parent)
        lock = self.path.with_suffix(self.path.suffix + ".lock")
        fd = None
        try:
            fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            info = os.fstat(fd)
            if info.st_uid != os.getuid() or info.st_nlink != 1:
                raise ReaderError("UNSAFE_CONFIG_PATH")
            os.fchmod(fd, 0o600)
            until = time.monotonic() + 2
            while True:
                if budget is not None:
                    budget.check_active()
                try:
                    fcntl.flock(fd, fcntl.LOCK_EX | fcntl.LOCK_NB)
                    break
                except BlockingIOError:
                    if time.monotonic() >= until:
                        raise ReaderError("METADATA_CACHE_BUSY") from None
                    time.sleep(0.01)
            for candidate in (
                self.path,
                Path(str(self.path) + "-journal"),
                Path(str(self.path) + "-wal"),
                Path(str(self.path) + "-shm"),
            ):
                if candidate.is_symlink() or (
                    candidate.exists()
                    and (
                        candidate.stat().st_uid != os.getuid()
                        or candidate.stat().st_nlink != 1
                    )
                ):
                    raise ReaderError("UNSAFE_CONFIG_PATH")
            yield
        except OSError:
            raise ReaderError("UNSAFE_CONFIG_PATH") from None
        finally:
            if fd is not None:
                os.close(fd)

    @contextmanager
    def _db(self, budget=None):
        with self._locked(budget):
            try:
                fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                os.fchmod(fd, 0o600)
                os.close(fd)
                with closing(sqlite3.connect(self.path, timeout=2)) as db, db:
                    db.execute("PRAGMA auto_vacuum=FULL")
                    db.execute("PRAGMA secure_delete=ON")
                    db.execute(
                        "CREATE TABLE IF NOT EXISTS metadata (scope TEXT, kind TEXT, key TEXT, value TEXT, saved REAL, PRIMARY KEY(scope, kind, key))"
                    )
                    # Remove all expired entries, including those nobody requests again.
                    for kind, ttl in TTL.items():
                        db.execute(
                            "DELETE FROM metadata WHERE kind=? AND (saved<=? OR saved>?)",
                            (kind, self.clock() - ttl, self.clock()),
                        )
                    yield db
            except (sqlite3.Error, ValueError, OSError):
                raise ReaderError("METADATA_CACHE_UNAVAILABLE") from None

    def get(self, scope, kind, key, budget=None):
        if kind not in TTL:
            raise ReaderError("INVALID_METADATA")
        with self._db(budget) as db:
            row = db.execute(
                "SELECT value FROM metadata WHERE scope=? AND kind=? AND key=?",
                (scope, kind, key),
            ).fetchone()
            if row is None:
                return None
            value = json.loads(row[0])
            _validate(kind, value)
            return value

    def put(self, scope, kind, key, value, budget=None):
        _validate(kind, value)
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode()) > 2 * 1024 * 1024:
            raise ReaderError("METADATA_TOO_LARGE")
        with self._db(budget) as db:
            db.execute(
                "INSERT OR REPLACE INTO metadata VALUES (?, ?, ?, ?, ?)",
                (scope, kind, key, encoded, self.clock()),
            )
            db.execute(
                "DELETE FROM metadata WHERE rowid IN (SELECT rowid FROM metadata ORDER BY saved DESC, rowid DESC LIMIT -1 OFFSET 5000)"
            )
            while (
                db.execute(
                    "SELECT coalesce(sum(length(cast(value AS BLOB))),0) FROM metadata"
                ).fetchone()[0]
                > 16 * 1024 * 1024
            ):
                db.execute(
                    "DELETE FROM metadata WHERE rowid=(SELECT rowid FROM metadata ORDER BY saved, rowid LIMIT 1)"
                )

    def clear(self):
        with self._locked():
            for suffix in ("", "-journal", "-wal", "-shm"):
                Path(str(self.path) + suffix).unlink(missing_ok=True)
