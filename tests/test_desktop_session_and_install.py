from __future__ import annotations

import json
import struct
import subprocess
import sys
from pathlib import Path

import pytest

from slack_mcp.desktop_session import (
    _chrome_decrypt,
    _find_latest_local_config,
    _snappy_decompress,
)
from slack_mcp.installation import install, uninstall


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while n >= 0x80:
        out.append((n & 0x7F) | 0x80)
        n >>= 7
    out.append(n)
    return bytes(out)


def _snappy_compress_literal(data: bytes) -> bytes:
    """Minimal valid Snappy stream (uncompressed length + literal chunks)."""
    out = bytearray(_encode_varint(len(data)))
    # Emit in <= 60-byte literal chunks + one copy-backref test if desired
    pos = 0
    while pos < len(data):
        chunk = data[pos : pos + 60]
        out.append((len(chunk) - 1) << 2)
        out.extend(chunk)
        pos += len(chunk)
    return bytes(out)


def _build_wal_log(entries: list[tuple[int, int, bytes, bytes]]) -> bytes:
    """Build a valid LevelDB .log file with a single FULL WriteBatch record."""
    first_seq = entries[0][0]
    batch = bytearray(struct.pack("<QI", first_seq, len(entries)))
    for _, kind, key, val in entries:
        batch.append(kind)
        batch.extend(_encode_varint(len(key)))
        batch.extend(key)
        if kind == 1:
            batch.extend(_encode_varint(len(val)))
            batch.extend(val)
    header = struct.pack("<IHB", 0, len(batch), 1)  # crc=0, len, FULL=1
    return header + bytes(batch)


def _build_sstable(
    entries: list[tuple[int, int, bytes, bytes]], compress: bool = False
) -> bytes:
    """Build a valid LevelDB .ldb file with 1 data block + 1 index block + footer."""
    data_block = bytearray()
    for seq, kind, key, val in entries:
        ikey = key + struct.pack("<Q", (seq << 8) | kind)
        data_block.extend(_encode_varint(0))
        data_block.extend(_encode_varint(len(ikey)))
        data_block.extend(_encode_varint(len(val)))
        data_block.extend(ikey)
        data_block.extend(val)
    data_block.extend(struct.pack("<II", 0, 1))  # 1 restart point at 0

    raw_data = (
        _snappy_compress_literal(bytes(data_block)) if compress else bytes(data_block)
    )
    ctype = b"\x01" if compress else b"\x00"
    data_off = 0
    data_size = len(raw_data)

    # Index block points to data block
    handle = _encode_varint(data_off) + _encode_varint(data_size)
    idx_block = bytearray()
    idx_key = b"z"
    idx_block.extend(_encode_varint(0))
    idx_block.extend(_encode_varint(len(idx_key)))
    idx_block.extend(_encode_varint(len(handle)))
    idx_block.extend(idx_key)
    idx_block.extend(handle)
    idx_block.extend(struct.pack("<II", 0, 1))

    idx_off = data_size + 5
    idx_size = len(idx_block)

    # Footer: metaindex handle (0,0) + index handle + padding to 40 bytes + magic 8 bytes
    footer_handles = (
        _encode_varint(0)
        + _encode_varint(0)
        + _encode_varint(idx_off)
        + _encode_varint(idx_size)
    )
    footer = footer_handles.ljust(40, b"\x00") + b"\x57\xfb\x80\x8b\x24\x75\x47\xdb"

    return (
        raw_data
        + ctype
        + b"\x00\x00\x00\x00"
        + bytes(idx_block)
        + b"\x00\x00\x00\x00\x00"
        + footer
    )


class TestPurePythonDesktopExtraction:
    def test_snappy_literal_and_copy(self) -> None:
        # Uncompressed len 10: literal "abcd" (tag=(4-1)<<2=12), copy-1 len=6 offset=4
        # copy-1 tag: type=1, len-4=2 -> (2<<2)|1 = 9, offset=4
        stream = bytes([10, 12]) + b"abcd" + bytes([9, 4])
        assert _snappy_decompress(stream) == b"abcdabcdab"

    def test_leveldb_sstable_snappy_and_wal_latest_seq_wins(
        self, tmp_path: Path
    ) -> None:
        old_cfg = {
            "teams": {
                "T1": {
                    "name": "Old",
                    "url": "https://old.slack.com/",
                    "token": "xoxc-old",
                }
            }
        }
        new_cfg = {
            "teams": {
                "T1": {
                    "name": "New",
                    "url": "https://new.slack.com/",
                    "token": "xoxc-new",
                }
            }
        }
        ldb_bytes = _build_sstable(
            [
                (
                    10,
                    1,
                    b"_https://app.slack.com\x00\x01localConfig_v2",
                    b"\x01" + json.dumps(old_cfg).encode(),
                )
            ],
            compress=True,
        )
        wal_bytes = _build_wal_log(
            [
                (
                    25,
                    1,
                    b"_https://app.slack.com\x00\x01localConfig_v2",
                    b"\x01" + json.dumps(new_cfg).encode(),
                )
            ]
        )
        (tmp_path / "000005.ldb").write_bytes(ldb_bytes)
        (tmp_path / "000006.log").write_bytes(wal_bytes)

        parsed = _find_latest_local_config(tmp_path)
        assert parsed["teams"]["T1"]["name"] == "New"
        assert parsed["teams"]["T1"]["token"] == "xoxc-new"

    @pytest.mark.skipif(sys.platform != "darwin", reason="macOS CommonCrypto test")
    def test_commoncrypto_aes128_cbc_decrypt(self) -> None:
        # Encrypt a known xoxd cookie with macOS /usr/bin/openssl to verify _chrome_decrypt
        key = b"0123456789abcdef"
        iv = b" " * 16
        domain_hash = b"H" * 32
        cookie = b"xoxd-commoncrypto-verified-cookie"
        plaintext = domain_hash + cookie
        enc = subprocess.check_output(
            [
                "/usr/bin/openssl",
                "enc",
                "-aes-128-cbc",
                "-K",
                key.hex(),
                "-iv",
                iv.hex(),
            ],
            input=plaintext,
        )
        decrypted = _chrome_decrypt(b"v10" + enc, key, version=24)
        assert decrypted == cookie.decode("utf-8")


class TestZeroDepInstall:
    def test_install_size_under_500kb_and_launcher_works(self, tmp_path: Path) -> None:
        support = tmp_path / "support"
        launcher = tmp_path / "bin" / "local-slack-mcp"
        res = install(support=support, launcher=launcher)
        assert res["installed"] is True
        assert res["zero_dep_runtime"] is True
        assert launcher.is_file()

        total_bytes = sum(
            p.stat().st_size for p in (support / "runtime").rglob("*") if p.is_file()
        )
        assert (
            total_bytes < 500 * 1024
        ), f"Runtime unexpectedly large: {total_bytes} bytes"

        out = subprocess.check_output([str(launcher), "status"], text=True)
        parsed = json.loads(out)
        assert parsed["read_only"] is True

        un = uninstall(
            support=support,
            launcher=launcher,
            config_path=tmp_path / "cfg" / "config.json",
        )
        assert un["uninstalled"] is True
        assert not launcher.exists()
        assert not (support / "runtime").exists()
