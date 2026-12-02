#!/usr/bin/env bash
# Start the 书院数字工房 HTTP service (foreground).
set -euo pipefail
cd "$(dirname "$0")"
export TYPEWORKSHOP_HOST="${TYPEWORKSHOP_HOST:-0.0.0.0}"
export TYPEWORKSHOP_PORT="${TYPEWORKSHOP_PORT:-${PORT:-8000}}"
export TYPEWORKSHOP_DB="${TYPEWORKSHOP_DB:-/workspace/state/workshop.db}"
mkdir -p "$(dirname "$TYPEWORKSHOP_DB")"
exec python3 -I server.py --host "$TYPEWORKSHOP_HOST" --port "$TYPEWORKSHOP_PORT" \
  --db "$TYPEWORKSHOP_DB" "$@"
