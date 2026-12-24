#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
TIME="${1:-21:30}"
python3 assistant/cli.py schedule-install --time "$TIME"
