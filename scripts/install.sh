#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
if command -v python3 >/dev/null 2>&1; then
  exec env PYTHONPATH="$ROOT/src" python3 -m slack_mcp.cli install
fi
exec uv run --python ">=3.11" --project "$ROOT" python -m slack_mcp.cli install
