#!/usr/bin/env bash
set -euo pipefail

# One-line installer for Borry5/wechat-cloud-sync (macOS / Linux).
# Private repo usage (requires GitHub CLI `gh` logged in, OR pre-configured SSH key):
#   gh api repos/Borry5/wechat-cloud-sync/contents/install.sh -H "Accept: application/vnd.github.raw" | bash

REPO_SLUG="${WX_SYNC_REPO:-Borry5/wechat-cloud-sync}"
INSTALL_DIR="${WX_SYNC_INSTALL_DIR:-$HOME/.local/share/wechat-cloud-sync}"
BIN_DIR="$HOME/.local/bin"

echo "==> [1/4] Checking prerequisites..."
command -v python3 >/dev/null 2>&1 || { echo "Error: python3 (3.10+) is required." >&2; exit 1; }
command -v git >/dev/null 2>&1 || { echo "Error: git is required." >&2; exit 1; }

echo "==> [2/4] Downloading/updating ${REPO_SLUG} -> ${INSTALL_DIR}..."
mkdir -p "$(dirname "$INSTALL_DIR")"
if [[ -d "$INSTALL_DIR/.git" ]]; then
  git -C "$INSTALL_DIR" pull --ff-only
else
  if command -v gh >/dev/null 2>&1 && gh auth status >/dev/null 2>&1; then
    gh repo clone "$REPO_SLUG" "$INSTALL_DIR"
  else
    git clone "git@github.com:${REPO_SLUG}.git" "$INSTALL_DIR"
  fi
fi

echo "==> [3/4] Setting up Python virtual environment (zstandard + jieba + pilk + sherpa-onnx)..."
if [[ ! -d "$INSTALL_DIR/.venv" ]]; then
  python3 -m venv "$INSTALL_DIR/.venv"
fi
"$INSTALL_DIR/.venv/bin/python" -m pip install --upgrade pip >/dev/null 2>&1 || true
"$INSTALL_DIR/.venv/bin/python" -m pip install zstandard jieba pilk sherpa-onnx || echo "Warn: optional deps failed; assistant will auto-retry when needed."

echo "==> [4/4] Installing launcher..."
mkdir -p "$BIN_DIR"
cat > "$BIN_DIR/wechat-sync" <<EOF
#!/usr/bin/env bash
exec "${INSTALL_DIR}/.venv/bin/python" "${INSTALL_DIR}/assistant/cli.py" "\$@"
EOF
chmod +x "$BIN_DIR/wechat-sync"

if [[ "$(uname -s)" == "Darwin" && -f "$INSTALL_DIR/packaging/build_macos_dmg.sh" ]]; then
  echo "==> Building /Applications/WeChatCloudSync.app..."
  bash "$INSTALL_DIR/packaging/build_macos_dmg.sh" --install-app --no-dmg
  echo "Installed macOS app: /Applications/WeChatCloudSync.app"
fi

echo ""
echo "✅ Install complete!"
echo "   Launch Web Console (CLI): ${BIN_DIR}/wechat-sync ui"
if [[ "$(uname -s)" == "Darwin" ]]; then
  echo "   Launch macOS App:         open /Applications/WeChatCloudSync.app"
fi
echo "   Enable daily prompt:      ${BIN_DIR}/wechat-sync schedule-install --time 21:30"
