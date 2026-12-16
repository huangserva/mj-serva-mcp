#!/bin/sh
set -eu
cd "$(dirname "$0")"
export UV_PROJECT_ENVIRONMENT="${UV_PROJECT_ENVIRONMENT:-$PWD/.venv}"
export PYTHONDONTWRITEBYTECODE=1
if [ ! -x "$UV_PROJECT_ENVIRONMENT/bin/python" ]; then
    UV_CMD="${UV_BIN:-$(command -v uv || true)}"
    if [ -z "$UV_CMD" ] && [ -x "$HOME/.local/bin/uv" ]; then
        UV_CMD="$HOME/.local/bin/uv"
    fi
    if [ -z "$UV_CMD" ]; then
        echo "Error: uv not found. Install uv first: https://docs.astral.sh/uv/" >&2
        exit 1
    fi
    "$UV_CMD" sync --frozen --quiet
fi
exec "$UV_PROJECT_ENVIRONMENT/bin/python" "$PWD/server.py"
