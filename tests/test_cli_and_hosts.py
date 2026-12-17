from __future__ import annotations

import json
from pathlib import Path

import pytest

from slack_mcp.cli import main as cli_main
from slack_mcp.hosts import register_host, unregister_tracked
from slack_mcp.policy import ReaderError
from tests.conftest import TestEnvironment


class TestHostsRegistration:
    def test_json_and_toml_register_and_unregister(self, tmp_path: Path) -> None:
        tracking = tmp_path / "tracking"
        launcher = tmp_path / "bin" / "local-slack-mcp"

        # JSON preserves unrelated servers
        json_cfg = tmp_path / "claude.json"
        json_cfg.write_text(
            json.dumps({"other": 1, "mcpServers": {"existing": {"command": "echo"}}})
        )
        res = register_host(json_cfg, "json", launcher=launcher, tracking=tracking)
        assert res["registered"] is True
        data = json.loads(json_cfg.read_text())
        assert data["other"] == 1
        assert "existing" in data["mcpServers"]
        assert data["mcpServers"]["local-slack-mcp"] == {
            "type": "stdio",
            "command": str(launcher),
            "args": ["--stdio"],
        }

        # TOML preserves unrelated sections
        toml_cfg = tmp_path / "codex.toml"
        toml_cfg.write_text("[other]\nflag = true\n")
        res2 = register_host(toml_cfg, "toml", launcher=launcher, tracking=tracking)
        assert res2["registered"] is True
        assert "local-slack-mcp" in toml_cfg.read_text()

        # Conflict fails closed
        json_cfg.write_text(
            json.dumps({"mcpServers": {"local-slack-mcp": {"command": "/other"}}})
        )
        with pytest.raises(ReaderError) as exc:
            register_host(json_cfg, "json", launcher=launcher, tracking=tracking)
        assert exc.value.code == "REGISTRATION_CONFLICT"

        # Unregister detects user modification
        with pytest.raises(ReaderError) as exc2:
            unregister_tracked(tracking=tracking)
        assert exc2.value.code == "REGISTRATION_CHANGED"

        # Restore expected entry and unregister cleanly
        json_cfg.write_text(
            json.dumps(
                {
                    "mcpServers": {
                        "existing": {"command": "echo"},
                        "local-slack-mcp": {
                            "type": "stdio",
                            "command": str(launcher),
                            "args": ["--stdio"],
                        },
                    }
                }
            )
        )
        unregister_tracked(tracking=tracking)
        after = json.loads(json_cfg.read_text())
        assert "local-slack-mcp" not in after["mcpServers"]
        assert "existing" in after["mcpServers"]
        assert "local-slack-mcp" not in toml_cfg.read_text()


class TestCLI:
    def test_status_pause_resume_clear_cache(
        self, isolated_env: TestEnvironment, capsys: pytest.CaptureFixture[str]
    ) -> None:
        assert cli_main(["status"]) == 0
        out = json.loads(capsys.readouterr().out)
        assert out["configured"] is True
        assert out["paused"] is False

        assert cli_main(["pause"]) == 0
        assert json.loads(capsys.readouterr().out)["paused"] is True
        assert (isolated_env.config_dir / "paused").exists()

        assert cli_main(["resume"]) == 0
        assert json.loads(capsys.readouterr().out)["paused"] is False
        assert not (isolated_env.config_dir / "paused").exists()

        isolated_env.cache.put("s", "profile", "U1", {"id": "U1", "name": "a"})
        assert (isolated_env.config_dir / "metadata.sqlite3").exists()
        assert cli_main(["clear-cache"]) == 0
        assert json.loads(capsys.readouterr().out)["cache_cleared"] is True
        assert not (isolated_env.config_dir / "metadata.sqlite3").exists()
