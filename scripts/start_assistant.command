#!/usr/bin/env bash
set -euo pipefail
cd "$(dirname "$0")/.."
PY=""
shopt -s nullglob
VOL_PY=(/Volumes/*/02-微信工具与数据/WeChatExport/.venv/bin/python /Volumes/*/WeChatExport/.venv/bin/python)
shopt -u nullglob
for cand in \
  "${WECHAT_EXPORT_HOME:-}/".venv/bin/python \
  "$(pwd)/.venv/bin/python" \
  "$HOME/.local/share/wechat-cloud-sync/.venv/bin/python" \
  "${VOL_PY[@]}" \
  "$HOME/WeChatExport/.venv/bin/python" \
  "$(command -v python3 || true)"; do
  if [[ -n "$cand" && -x "$cand" ]]; then
    PY="$cand"
    break
  fi
done
if [[ -z "$PY" ]]; then
  echo "未找到 python3，请先安装 Python 3.10+"
  exit 1
fi
exec "$PY" assistant/cli.py ui --mode app
