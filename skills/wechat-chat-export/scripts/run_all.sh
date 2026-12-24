#!/usr/bin/env bash
set -euo pipefail

BASE_DIR="${WECHAT_EXPORT_HOME:-$(cd "$(dirname "$0")" && pwd)}"
[[ -d "${BASE_DIR}/chatlog-keeper" ]] || BASE_DIR="$(cd "$(dirname "$0")/.." && pwd)"
export WECHAT_EXPORT_HOME="${BASE_DIR}"

VENV_PY="${BASE_DIR}/.venv/bin/python"
CK_DIR="${BASE_DIR}/chatlog-keeper"
OS_NAME="$(uname -s)"
CONTACT="${1:-}"
ACCOUNT="${2:-}"

if [[ -z "${CONTACT}" ]]; then
  echo "Usage: bash $0 \"<Contact Display Name>\" [account_dir]"
  exit 1
fi

if [[ "${OS_NAME}" == "Darwin" ]]; then
  DATA_ROOT="${HOME}/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
else
  DATA_ROOT=""
  for cand in "${HOME}/Documents/xwechat_files" "${HOME}/.xwechat_files" "${HOME}/.local/share/xwechat_files"; do
    if [[ -d "${cand}" ]]; then DATA_ROOT="${cand}"; break; fi
  done
  [[ -n "${DATA_ROOT}" ]] || { echo "xwechat_files directory not found."; exit 1; }
fi

mkdir -p "${BASE_DIR}/models"

echo "==> [1/4] Checking WeChat data directory access (${DATA_ROOT})..."
if ! ls "${DATA_ROOT}" >/dev/null 2>&1; then
  echo "Permission denied for ${DATA_ROOT}."
  if [[ "${OS_NAME}" == "Darwin" ]]; then
    echo "Grant Full Disk Access to your Terminal app in System Settings -> Privacy & Security, restart Terminal, and retry."
  fi
  exit 1
fi

if [[ -z "${ACCOUNT}" ]]; then
  for d in "${DATA_ROOT}"/*/; do
    if [[ -d "${d}db_storage" ]]; then
      ACCOUNT="$(basename "$d")"
      break
    fi
  done
fi
echo "    Account: ${ACCOUNT}"

echo "==> [2/4] Capturing database key..."
NEED_EXTRACT=1
if PYTHONPATH="${CK_DIR}" "${VENV_PY}" -m chatlog_keeper.cli probe 2>/dev/null | "${VENV_PY}" -c '
import json, sys
d = json.load(sys.stdin).get("wechat", {})
sys.exit(0 if d.get("available") and d.get("needs_key") is False else 1)
' 2>/dev/null; then
  echo "    Cached key found, skipping capture."
  NEED_EXTRACT=0
fi

if [[ "${NEED_EXTRACT}" -eq 1 ]]; then
  if [[ "${OS_NAME}" == "Darwin" ]]; then
    if pgrep -x WeChat >/dev/null 2>&1; then
      osascript -e 'tell application "WeChat" to quit' >/dev/null 2>&1 || true
      for _ in $(seq 1 5); do pgrep -x WeChat >/dev/null 2>&1 || break; sleep 1; done
      if pgrep -x WeChat >/dev/null 2>&1; then
        echo "    Please quit WeChat manually (Command+Q); waiting up to 60s..."
        for _ in $(seq 1 60); do pgrep -x WeChat >/dev/null 2>&1 || break; sleep 1; done
      fi
      pgrep -x WeChat >/dev/null 2>&1 && { echo "Timed out waiting for WeChat to exit."; exit 1; }
    fi
    "${VENV_PY}" "${BASE_DIR}/extract_key_macos27.py" --account "${ACCOUNT}" --timeout 60
  else
    # Linux: chatlog-keeper GDB startup capture (no root required)
    PYTHONPATH="${CK_DIR}" "${VENV_PY}" -m chatlog_keeper.cli extract-key \
      --source wechat --method active --data-root "${DATA_ROOT}"
  fi
fi

echo "==> [3/4] Decrypting & exporting '${CONTACT}'..."
"${VENV_PY}" "${BASE_DIR}/bridge_export.py" --data-root "${DATA_ROOT}" --account "${ACCOUNT}" --contact "${CONTACT}"

echo "==> [4/4] Generating trend report for '${CONTACT}'..."
LATEST_JSONL=$("${VENV_PY}" -c '
from pathlib import Path
files = sorted(Path("'"${BASE_DIR}/exports"'").rglob("*_AI可读聊天记录.jsonl"), key=lambda p: p.stat().st_mtime, reverse=True)
print(files[0] if files else "")
')
if [[ -n "${LATEST_JSONL}" ]]; then
  "${VENV_PY}" "${BASE_DIR}/analyze_contact.py" "${LATEST_JSONL}" --contact "${CONTACT}"
fi
echo "✅ Done! Check ${BASE_DIR}/exports"
