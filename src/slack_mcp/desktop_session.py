"""Setup-only read-only extraction from a private snapshot (zero external deps)."""

from __future__ import annotations

import ctypes
from ctypes import byref, c_size_t, c_uint32, c_void_p
import fcntl
import hashlib
import json
import os
import re
import shutil
import sqlite3
import struct
import subprocess
import sys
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


def _clean_locked(root: Path) -> None:
    for p in root.iterdir():
        if (
            re.fullmatch(r"session-[a-f0-9]{32}", p.name)
            and p.lstat().st_uid == os.getuid()
        ):
            if p.is_symlink():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p)


def clean_stale_snapshots(root: Path) -> None:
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


# --- Native macOS CommonCrypto AES-128-CBC decryption (zero cryptography dep) ---


def _aes128_cbc_decrypt_macos(ciphertext: bytes, key: bytes, iv: bytes) -> bytes:
    """Decrypt AES-128-CBC (raw, no PKCS7 strip) using macOS libSystem CommonCrypto."""
    if sys.platform != "darwin":
        raise ReaderError("UNSUPPORTED_PLATFORM")
    lib = ctypes.CDLL("/usr/lib/libSystem.B.dylib")
    cccrypt = lib.CCCrypt
    cccrypt.argtypes = (
        c_uint32,  # op (1 = kCCDecrypt)
        c_uint32,  # alg (0 = kCCAlgorithmAES)
        c_uint32,  # options (0 = raw CBC, manual PKCS7 unpad)
        c_void_p,  # key
        c_size_t,  # keyLength
        c_void_p,  # iv
        c_void_p,  # dataIn
        c_size_t,  # dataInLength
        c_void_p,  # dataOut
        c_size_t,  # dataOutAvailable
        ctypes.POINTER(c_size_t),  # dataOutMoved
    )
    cccrypt.restype = c_uint32
    out_buf = ctypes.create_string_buffer(len(ciphertext) + 16)
    moved = c_size_t(0)
    status = cccrypt(
        1,
        0,
        0,
        key,
        len(key),
        iv,
        ciphertext,
        len(ciphertext),
        out_buf,
        len(out_buf),
        byref(moved),
    )
    if status != 0:
        raise ReaderError("UNSUPPORTED_COOKIE_FORMAT")
    return out_buf.raw[: moved.value]


def _chrome_decrypt(encrypted: bytes, key: bytes, version: int) -> str:
    body = encrypted[3:]
    decrypted = _aes128_cbc_decrypt_macos(body, key, b" " * 16)
    if not decrypted:
        raise ReaderError("UNSUPPORTED_COOKIE_FORMAT")
    pad = decrypted[-1]
    if not 1 <= pad <= 16 or pad > len(decrypted):
        raise ReaderError("UNSUPPORTED_COOKIE_FORMAT")
    unpadded = decrypted[:-pad]
    if version >= 24:
        unpadded = unpadded[32:]
    return unpadded.decode("utf-8")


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
                raw = (
                    material.encode("utf-8") if isinstance(material, str) else material
                )
                key = hashlib.pbkdf2_hmac("sha1", raw, b"saltysalt", 1003, dklen=16)
                cookie = _chrome_decrypt(bytes(encrypted), key, version)
                if cookie.startswith("xoxd-"):
                    return cookie
        raise ReaderError("UNSUPPORTED_COOKIE_FORMAT")
    except ReaderError:
        raise
    except Exception:
        raise ReaderError("UNSUPPORTED_STORAGE") from None


# --- Pure-Python strictly read-only LevelDB (.ldb/.sst & .log) + Snappy reader ---


def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
    shift = 0
    result = 0
    while pos < len(buf):
        b = buf[pos]
        pos += 1
        result |= (b & 0x7F) << shift
        if not (b & 0x80):
            return result, pos
        shift += 7
    raise ValueError("truncated varint")


def _snappy_decompress(data: bytes) -> bytes:
    """Pure-Python Snappy block decompressor for read-only LevelDB SSTable blocks."""
    uncompressed_len, pos = _read_varint(data, 0)
    out = bytearray()
    n = len(data)
    while pos < n:
        tag = data[pos]
        pos += 1
        tag_type = tag & 0x03
        if tag_type == 0:  # Literal
            length = (tag >> 2) + 1
            if length > 60:
                extra_bytes = length - 60
                length = int.from_bytes(data[pos : pos + extra_bytes], "little") + 1
                pos += extra_bytes
            out.extend(data[pos : pos + length])
            pos += length
        else:
            if tag_type == 1:
                length = ((tag >> 2) & 0x07) + 4
                offset = ((tag & 0xE0) << 3) | data[pos]
                pos += 1
            elif tag_type == 2:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[pos : pos + 2], "little")
                pos += 2
            else:
                length = (tag >> 2) + 1
                offset = int.from_bytes(data[pos : pos + 4], "little")
                pos += 4
            if offset <= 0 or offset > len(out):
                raise ValueError("invalid snappy offset")
            start = len(out) - offset
            if offset >= length:
                out.extend(out[start : start + length])
            else:
                for i in range(length):
                    out.append(out[start + (i % offset)])
    if len(out) != uncompressed_len:
        raise ValueError("snappy length mismatch")
    return bytes(out)


def _decode_sstable_block(raw_block: bytes) -> list[tuple[bytes, bytes]]:
    if len(raw_block) < 4:
        return []
    num_restarts = struct.unpack_from("<I", raw_block, len(raw_block) - 4)[0]
    limit = len(raw_block) - 4 - num_restarts * 4
    if limit < 0:
        return []
    pos = 0
    prev_key = b""
    entries: list[tuple[bytes, bytes]] = []
    while pos < limit:
        shared, pos = _read_varint(raw_block, pos)
        unshared, pos = _read_varint(raw_block, pos)
        val_len, pos = _read_varint(raw_block, pos)
        key = prev_key[:shared] + raw_block[pos : pos + unshared]
        pos += unshared
        val = raw_block[pos : pos + val_len]
        pos += val_len
        prev_key = key
        entries.append((key, val))
    return entries


def _read_sstable(path: Path) -> list[tuple[int, int, bytes, bytes]]:
    """Return (seq, kind, user_key, value) tuples from a LevelDB .ldb/.sst file."""
    data = path.read_bytes()
    if len(data) < 48 or data[-8:] != b"\x57\xfb\x80\x8b\x24\x75\x47\xdb":
        return []
    footer = data[-48:-8]
    # Metaindex handle then Index handle
    _, p = _read_varint(footer, 0)
    _, p = _read_varint(footer, p)
    idx_off, p = _read_varint(footer, p)
    idx_size, _ = _read_varint(footer, p)

    def _load_block(off: int, size: int) -> bytes:
        block = data[off : off + size]
        ctype = data[off + size]
        if ctype == 1:
            return _snappy_decompress(block)
        return block

    index_entries = _decode_sstable_block(_load_block(idx_off, idx_size))
    results: list[tuple[int, int, bytes, bytes]] = []
    for _, handle_bytes in index_entries:
        b_off, hp = _read_varint(handle_bytes, 0)
        b_size, _ = _read_varint(handle_bytes, hp)
        for internal_key, val in _decode_sstable_block(_load_block(b_off, b_size)):
            if len(internal_key) < 8:
                continue
            tag = struct.unpack_from("<Q", internal_key, len(internal_key) - 8)[0]
            kind = tag & 0xFF
            seq = tag >> 8
            results.append((seq, kind, internal_key[:-8], val))
    return results


def _read_wal_log(path: Path) -> list[tuple[int, int, bytes, bytes]]:
    """Return (seq, kind, user_key, value) tuples from a LevelDB .log file."""
    data = path.read_bytes()
    block_size = 32768
    pos = 0
    frag = bytearray()
    batches: list[bytes] = []
    while pos + 7 <= len(data):
        rem = block_size - (pos % block_size)
        if rem < 7:
            pos += rem
            continue
        _, length, rtype = struct.unpack_from("<IHB", data, pos)
        pos += 7
        chunk = data[pos : pos + length]
        pos += length
        if rtype == 1:  # FULL
            batches.append(chunk)
        elif rtype == 2:  # FIRST
            frag = bytearray(chunk)
        elif rtype == 3:  # MIDDLE
            frag.extend(chunk)
        elif rtype == 4:  # LAST
            frag.extend(chunk)
            batches.append(bytes(frag))
            frag.clear()

    results: list[tuple[int, int, bytes, bytes]] = []
    for batch in batches:
        if len(batch) < 12:
            continue
        seq, count = struct.unpack_from("<QI", batch, 0)
        p = 12
        for i in range(count):
            if p >= len(batch):
                break
            kind = batch[p]
            p += 1
            klen, p = _read_varint(batch, p)
            key = batch[p : p + klen]
            p += klen
            if kind == 1:  # Put
                vlen, p = _read_varint(batch, p)
                val = batch[p : p + vlen]
                p += vlen
            else:
                val = b""
            results.append((seq + i, kind, key, val))
    return results


def _parse_local_config(raw: bytes) -> dict:
    if not raw:
        raise ValueError("localConfig is empty")
    data = raw[1:] if raw[:1] in (b"\x00", b"\x01", b"\x02") else raw
    encodings = (
        ("utf-16-le", "utf-8")
        if data.count(0) > len(data) // 4
        else ("utf-8", "utf-16-le")
    )
    last_err: Exception | None = None
    for enc in encodings:
        try:
            text = data.decode(enc)
        except UnicodeDecodeError as exc:
            last_err = exc
            continue
        for strict in (True, False):
            try:
                return json.loads(text, strict=strict)
            except json.JSONDecodeError as exc:
                last_err = exc
        start, end = text.find("{"), text.rfind("}")
        if start != -1 and end > start:
            snippet = text[start : end + 1]
            for strict in (True, False):
                try:
                    return json.loads(snippet, strict=strict)
                except json.JSONDecodeError as exc:
                    last_err = exc
    raise last_err or ValueError("localConfig not parseable")


def _find_latest_local_config(leveldb_dir: Path) -> dict:
    best_seq = -1
    best_val: bytes | None = None
    for path in sorted(leveldb_dir.iterdir()):
        if not path.is_file():
            continue
        if path.suffix in (".ldb", ".sst"):
            records = _read_sstable(path)
        elif path.suffix == ".log":
            records = _read_wal_log(path)
        else:
            continue
        for seq, kind, key, val in records:
            if b"localConfig_v2" in key and seq >= best_seq:
                best_seq = seq
                best_val = val if kind == 1 else None
    if best_val is None:
        raise ReaderError("NO_WORKSPACE_SESSIONS")
    return _parse_local_config(best_val)


def extract_sessions(snapshot: Snapshot) -> list[WorkspaceCredential]:
    try:
        data = _find_latest_local_config(snapshot.leveldb)
        cookie = _read_cookie(snapshot.cookies)
        sessions = []
        for workspace_id, team in data["teams"].items():
            if not re.fullmatch(r"T[A-Z0-9]{1,32}", workspace_id):
                continue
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
