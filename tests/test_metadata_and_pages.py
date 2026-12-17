from __future__ import annotations

import os
import stat
from pathlib import Path

import pytest

from slack_mcp.metadata import MetadataCache
from slack_mcp.pages import ContinuationStore, PageState, emit_page, wire_size
from slack_mcp.policy import ReaderError


class TestMetadataCache:
    def test_put_get_ttl_and_clear(self, tmp_path: Path) -> None:
        now = [1000.0]
        cache = MetadataCache(path=tmp_path / "metadata.sqlite3", clock=lambda: now[0])
        profile = {
            "id": "U1",
            "name": "alice",
            "real_name": "Alice Smith",
            "display_name": "Alice",
        }
        cache.put("scope1", "profile", "U1", profile)
        assert stat.S_IMODE((tmp_path / "metadata.sqlite3").stat().st_mode) == 0o600
        assert cache.get("scope1", "profile", "U1") == profile
        assert cache.get("scope2", "profile", "U1") is None

        # Activity expires after 60s
        cache.put(
            "scope1",
            "activity",
            "D1",
            {"latest_ts": "1700000000.000100", "unread_count": 2},
        )
        assert cache.get("scope1", "activity", "D1")["unread_count"] == 2
        now[0] += 61.0
        assert cache.get("scope1", "activity", "D1") is None
        # Profile still valid (TTL 86400s)
        assert cache.get("scope1", "profile", "U1") == profile

        # Profile expires after 24h
        now[0] += 86400.0
        assert cache.get("scope1", "profile", "U1") is None

        cache.put(
            "scope1",
            "catalog",
            "individual_dms",
            [{"id": "D1", "user": "U1", "is_im": True}],
        )
        cache.clear()
        assert not (tmp_path / "metadata.sqlite3").exists()

    def test_rejects_disallowed_fields_and_symlinks(self, tmp_path: Path) -> None:
        cache = MetadataCache(path=tmp_path / "metadata.sqlite3")
        with pytest.raises(ReaderError) as exc:
            cache.put("scope1", "profile", "U1", {"id": "U1", "token": "xoxc-leak"})
        assert exc.value.code == "INVALID_METADATA"
        with pytest.raises(ReaderError) as exc2:
            cache.put("scope1", "messages", "M1", {"text": "secret"})
        assert exc2.value.code == "INVALID_METADATA"

        real = tmp_path / "real.sqlite3"
        real.touch()
        link = tmp_path / "link.sqlite3"
        os.symlink(real, link)
        link_cache = MetadataCache(path=link)
        with pytest.raises(ReaderError) as exc3:
            link_cache.get("scope1", "profile", "U1")
        assert exc3.value.code == "UNSAFE_CONFIG_PATH"


class TestContinuationAndEmitPage:
    def test_continuation_scope_and_expiry(self) -> None:
        now = [10.0]
        store = ContinuationStore(clock=lambda: now[0])
        handle = store.issue("scope-a", {"cursor": "c1"}, [{"id": "1"}])
        with pytest.raises(ReaderError) as exc:
            store.consume(handle, "scope-b")
        assert exc.value.code == "CURSOR_SCOPE_MISMATCH"

        state = store.consume(handle, "scope-a")
        assert state.pending == [{"id": "1"}]

        now[0] += 901.0
        with pytest.raises(ReaderError) as exc2:
            store.consume(handle, "scope-a")
        assert exc2.value.code == "CURSOR_EXPIRED_OR_RESTARTED"

    def test_oversized_item_is_excerpted_within_wire_budget(self) -> None:
        store = ContinuationStore()
        huge_text = "A" * 50000
        state = PageState(
            scope="s",
            pending=[
                {
                    "ts": "1700000000.000100",
                    "user": "U1",
                    "channel_id": "C1",
                    "permalink": "https://acme.slack.com/archives/C1/p1700000000000100",
                    "text": huge_text,
                    "blocks": [
                        {
                            "type": "section",
                            "text": {"type": "mrkdwn", "text": huge_text},
                        }
                    ],
                }
            ],
            done=True,
        )
        byte_limit = 4096
        page = emit_page(
            store,
            state,
            limit=10,
            byte_limit=byte_limit,
            metadata={"workspace_id": "T1"},
        )
        assert wire_size(page) <= byte_limit
        assert page["complete"] is True
        assert page["truncated"] is True
        item = page["items"][0]
        assert item["content_truncated"] is True
        assert item["original_bytes"] > byte_limit
        assert len(item["text"]) < len(huge_text)
        assert "blocks" in item["omitted_fields"]

    def test_memory_cap_enforced(self) -> None:
        store = ContinuationStore(max_bytes=500)
        with pytest.raises(ReaderError) as exc:
            store.issue("scope", {}, [{"text": "x" * 600}])
        assert exc.value.code == "CONTINUATION_MEMORY_FULL"
