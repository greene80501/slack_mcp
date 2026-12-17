#!/bin/sh
set -eu
ROOT=$(CDPATH= cd -- "$(dirname -- "$0")/.." && pwd)
exec uv run --frozen --extra setup --managed-python --python 3.11 --project "$ROOT" python -m slack_mcp.cli install
