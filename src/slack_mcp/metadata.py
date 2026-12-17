"""Owner-private, account-scoped L1+L2 WAL SQLite metadata cache. No messages or secrets."""

from __future__ import annotations

from collections import OrderedDict
import fcntl
import json
import os
from pathlib import Path
import sqlite3
import threading
import time
from typing import Any

from slack_mcp.config import private_directory
from slack_mcp import policy
from slack_mcp.policy import ReaderError

TTL = {
    "catalog": 600,
    "channels": 600,
    "users_dir": 86400,
    "profile": 86400,
    "activity": 60,
}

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
    "channels": {
        "id",
        "name",
        "user",
        "is_im",
        "is_mpim",
        "is_private",
        "is_archived",
        "num_members",
        "created",
        "topic",
        "purpose",
    },
    "users_dir": {"complete", "count"},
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


def _validate(kind: str, value: Any) -> None:
    if kind not in FIELDS:
        raise ReaderError("INVALID_METADATA")
    rows = value if kind in ("catalog", "channels") else [value]
    if not isinstance(rows, list) or len(rows) > 5000:
        raise ReaderError("INVALID_METADATA")
    allowed = FIELDS[kind]
    for row in rows:
        if (
            not isinstance(row, dict)
            or set(row) - allowed
            or any(type(v) not in (str, int, bool, type(None)) for v in row.values())
        ):
            raise ReaderError("INVALID_METADATA")


class MetadataCache:
    """Fast L1 in-memory + L2 persistent WAL SQLite cache with batched get_many/put_many."""

    def __init__(self, path: Path | None = None, clock=time.time):
        self.path = path or policy.config_directory() / "metadata.sqlite3"
        self.clock = clock
        self._thread_lock = threading.RLock()
        self._conn: sqlite3.Connection | None = None
        self._last_sweep: float = 0.0
        # Process-local L1 mirror: (scope, kind, key) -> (saved_ts, value)
        self._mem: OrderedDict[tuple[str, str, str], tuple[float, Any]] = OrderedDict()
        self._hits = 0
        self._misses = 0

    def stats(self) -> dict[str, int]:
        with self._thread_lock:
            return {
                "l1_entries": len(self._mem),
                "hits": self._hits,
                "misses": self._misses,
            }

    def close(self) -> None:
        with self._thread_lock:
            if self._conn is not None:
                try:
                    self._conn.close()
                except Exception:
                    pass
                self._conn = None

    def _check_paths_safe(self) -> None:
        private_directory(self.path.parent)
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

    def _ensure_conn_locked(self, budget=None) -> sqlite3.Connection:
        if budget is not None:
            budget.check_active()
        # Re-open if file was cleared/deleted externally
        if self._conn is not None and not self.path.exists():
            self.close()
            self._mem.clear()
        if self._conn is not None:
            return self._conn
        self._check_paths_safe()
        try:
            fd = os.open(self.path, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
            os.fchmod(fd, 0o600)
            os.close(fd)
            conn = sqlite3.connect(self.path, timeout=2, check_same_thread=False)
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute("PRAGMA synchronous=NORMAL")
            conn.execute("PRAGMA auto_vacuum=FULL")
            conn.execute("PRAGMA secure_delete=ON")
            conn.execute(
                "CREATE TABLE IF NOT EXISTS metadata "
                "(scope TEXT, kind TEXT, key TEXT, value TEXT, saved REAL, PRIMARY KEY(scope, kind, key))"
            )
            conn.commit()
            self._conn = conn
            self._last_sweep = 0.0
            return conn
        except ReaderError:
            raise
        except (sqlite3.Error, ValueError, OSError):
            raise ReaderError("METADATA_CACHE_UNAVAILABLE") from None

    def _maybe_sweep_locked(self, conn: sqlite3.Connection, now: float) -> None:
        if now - self._last_sweep < 60.0 and self._last_sweep > 0.0:
            return
        for kind, ttl in TTL.items():
            conn.execute(
                "DELETE FROM metadata WHERE kind=? AND (saved<=? OR saved>?)",
                (kind, now - ttl, now),
            )
        conn.commit()
        self._last_sweep = now

    def _mem_get_locked(self, scope: str, kind: str, key: str, now: float):
        entry = self._mem.get((scope, kind, key))
        if entry is None:
            return None
        saved, val = entry
        ttl = TTL[kind]
        if saved <= now - ttl or saved > now:
            self._mem.pop((scope, kind, key), None)
            return None
        self._mem.move_to_end((scope, kind, key))
        return val

    def _mem_put_locked(
        self, scope: str, kind: str, key: str, saved: float, value: Any
    ) -> None:
        self._mem[(scope, kind, key)] = (saved, value)
        self._mem.move_to_end((scope, kind, key))
        while len(self._mem) > 5000:
            self._mem.popitem(last=False)

    def get(self, scope: str, kind: str, key: str, budget=None):
        if kind not in TTL:
            raise ReaderError("INVALID_METADATA")
        now = self.clock()
        with self._thread_lock:
            if budget is not None:
                budget.check_active()
            if self._conn is not None and not self.path.exists():
                self.close()
                self._mem.clear()
            cached = self._mem_get_locked(scope, kind, key, now)
            if cached is not None:
                self._hits += 1
                return cached
            conn = self._ensure_conn_locked(budget)
            try:
                self._maybe_sweep_locked(conn, now)
                ttl = TTL[kind]
                row = conn.execute(
                    "SELECT value, saved FROM metadata WHERE scope=? AND kind=? AND key=? AND saved>? AND saved<=?",
                    (scope, kind, key, now - ttl, now),
                ).fetchone()
                if row is None:
                    self._misses += 1
                    return None
                value = json.loads(row[0])
                _validate(kind, value)
                self._mem_put_locked(scope, kind, key, row[1], value)
                self._hits += 1
                return value
            except ReaderError:
                raise
            except (sqlite3.Error, ValueError, OSError):
                raise ReaderError("METADATA_CACHE_UNAVAILABLE") from None

    def get_many(
        self, scope: str, kind: str, keys: list[str], budget=None
    ) -> dict[str, Any]:
        if kind not in TTL:
            raise ReaderError("INVALID_METADATA")
        if not keys:
            return {}
        now = self.clock()
        ttl = TTL[kind]
        results: dict[str, Any] = {}
        missing: list[str] = []
        with self._thread_lock:
            if budget is not None:
                budget.check_active()
            if self._conn is not None and not self.path.exists():
                self.close()
                self._mem.clear()
            for k in keys:
                val = self._mem_get_locked(scope, kind, k, now)
                if val is not None:
                    results[k] = val
                    self._hits += 1
                else:
                    missing.append(k)
            if not missing:
                return results
            conn = self._ensure_conn_locked(budget)
            try:
                self._maybe_sweep_locked(conn, now)
                # Chunk SQLite IN clauses to stay well below SQLITE_MAX_VARIABLE_NUMBER
                for start in range(0, len(missing), 400):
                    chunk = missing[start : start + 400]
                    placeholders = ",".join("?" * len(chunk))
                    rows = conn.execute(
                        f"SELECT key, value, saved FROM metadata "
                        f"WHERE scope=? AND kind=? AND key IN ({placeholders}) AND saved>? AND saved<=?",
                        (scope, kind, *chunk, now - ttl, now),
                    ).fetchall()
                    for k, raw, saved in rows:
                        val = json.loads(raw)
                        _validate(kind, val)
                        results[k] = val
                        self._mem_put_locked(scope, kind, k, saved, val)
                        self._hits += 1
                self._misses += len(missing) - (
                    len(results) - (len(keys) - len(missing))
                )
                return results
            except ReaderError:
                raise
            except (sqlite3.Error, ValueError, OSError):
                raise ReaderError("METADATA_CACHE_UNAVAILABLE") from None

    def get_all_kind(self, scope: str, kind: str, budget=None) -> dict[str, Any]:
        if kind not in TTL:
            raise ReaderError("INVALID_METADATA")
        now = self.clock()
        ttl = TTL[kind]
        with self._thread_lock:
            conn = self._ensure_conn_locked(budget)
            try:
                self._maybe_sweep_locked(conn, now)
                rows = conn.execute(
                    "SELECT key, value, saved FROM metadata WHERE scope=? AND kind=? AND saved>? AND saved<=?",
                    (scope, kind, now - ttl, now),
                ).fetchall()
                results: dict[str, Any] = {}
                for k, raw, saved in rows:
                    val = json.loads(raw)
                    _validate(kind, val)
                    results[k] = val
                    self._mem_put_locked(scope, kind, k, saved, val)
                return results
            except ReaderError:
                raise
            except (sqlite3.Error, ValueError, OSError):
                raise ReaderError("METADATA_CACHE_UNAVAILABLE") from None

    def _enforce_limits_locked(self, conn: sqlite3.Connection) -> None:
        conn.execute(
            "DELETE FROM metadata WHERE rowid IN "
            "(SELECT rowid FROM metadata ORDER BY saved DESC, rowid DESC LIMIT -1 OFFSET 5000)"
        )
        total_bytes = conn.execute(
            "SELECT coalesce(sum(length(cast(value AS BLOB))),0) FROM metadata"
        ).fetchone()[0]
        while total_bytes > 16 * 1024 * 1024:
            conn.execute(
                "DELETE FROM metadata WHERE rowid=(SELECT rowid FROM metadata ORDER BY saved, rowid LIMIT 1)"
            )
            total_bytes = conn.execute(
                "SELECT coalesce(sum(length(cast(value AS BLOB))),0) FROM metadata"
            ).fetchone()[0]

    def put(self, scope: str, kind: str, key: str, value: Any, budget=None) -> None:
        _validate(kind, value)
        encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
        if len(encoded.encode("utf-8")) > 2 * 1024 * 1024:
            raise ReaderError("METADATA_TOO_LARGE")
        now = self.clock()
        with self._thread_lock:
            conn = self._ensure_conn_locked(budget)
            try:
                with conn:
                    conn.execute(
                        "INSERT OR REPLACE INTO metadata VALUES (?, ?, ?, ?, ?)",
                        (scope, kind, key, encoded, now),
                    )
                    self._enforce_limits_locked(conn)
                self._mem_put_locked(scope, kind, key, now, value)
            except ReaderError:
                raise
            except (sqlite3.Error, ValueError, OSError):
                raise ReaderError("METADATA_CACHE_UNAVAILABLE") from None

    def put_many(
        self, scope: str, kind: str, mapping: dict[str, Any], budget=None
    ) -> None:
        if not mapping:
            return
        rows_to_write: list[tuple[str, str, str, str, float]] = []
        now = self.clock()
        for key, value in mapping.items():
            _validate(kind, value)
            encoded = json.dumps(value, ensure_ascii=False, separators=(",", ":"))
            if len(encoded.encode("utf-8")) > 2 * 1024 * 1024:
                raise ReaderError("METADATA_TOO_LARGE")
            rows_to_write.append((scope, kind, key, encoded, now))
        with self._thread_lock:
            conn = self._ensure_conn_locked(budget)
            try:
                with conn:
                    conn.executemany(
                        "INSERT OR REPLACE INTO metadata VALUES (?, ?, ?, ?, ?)",
                        rows_to_write,
                    )
                    self._enforce_limits_locked(conn)
                for key, value in mapping.items():
                    self._mem_put_locked(scope, kind, key, now, value)
            except ReaderError:
                raise
            except (sqlite3.Error, ValueError, OSError):
                raise ReaderError("METADATA_CACHE_UNAVAILABLE") from None

    def clear(self) -> None:
        with self._thread_lock:
            self.close()
            self._mem.clear()
            private_directory(self.path.parent)
            lock = self.path.with_suffix(self.path.suffix + ".lock")
            fd = None
            try:
                fd = os.open(lock, os.O_CREAT | os.O_RDWR | os.O_NOFOLLOW, 0o600)
                fcntl.flock(fd, fcntl.LOCK_EX)
                self._check_paths_safe()
                for suffix in ("", "-journal", "-wal", "-shm"):
                    Path(str(self.path) + suffix).unlink(missing_ok=True)
            except ReaderError:
                raise
            except OSError:
                raise ReaderError("UNSAFE_CONFIG_PATH") from None
            finally:
                if fd is not None:
                    os.close(fd)
