#!/bin/bash
set -euo pipefail
cd "$(dirname "$0")"
# Use PORTAL_PYTHON to point at a specific interpreter, otherwise ./.venv, otherwise python3.
if [[ -n "${PORTAL_PYTHON:-}" ]]; then
  PYTHON="$PORTAL_PYTHON"
elif [[ -x ".venv/bin/python" ]]; then
  PYTHON=".venv/bin/python"
else
  PYTHON="python3"
fi
exec "$PYTHON" -m uvicorn main:app --reload --host 127.0.0.1 --port "${PORT:-8001}"
