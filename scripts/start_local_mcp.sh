#!/usr/bin/env bash
set -euo pipefail

# Start wechat-mcp locally on http://127.0.0.1:8788 (zero root, zero Caddy required).
# Keys and SQLite DB live in ~/.wechat-cloud-sync/mcp-local/ (0600).
ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
exec python3 "$ROOT_DIR/server/server.py" --local "$@"
