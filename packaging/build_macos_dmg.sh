#!/usr/bin/env bash
set -euo pipefail

# Build WeChatCloudSync.app (ad-hoc signed, zero personal data bundled) and optional DMG installer (defaults to temp dir, no Desktop output or .sha256 file).
# Usage:
#   bash packaging/build_macos_dmg.sh [--version 1.0.0] [--out-dir DIR] [--install-app] [--no-dmg]

ROOT_DIR="$(cd "$(dirname "${BASH_SOURCE[0]}")/.." && pwd)"
VERSION="1.8.2"
DEFAULT_OUT_DIR="${TMPDIR:-/tmp}/WeChatCloudSync-dist"
OUT_DIR="$DEFAULT_OUT_DIR"
INSTALL_APP=0
MAKE_DMG=1

while [[ $# -gt 0 ]]; do
  case "$1" in
    --version) VERSION="${2:-1.0.0}"; shift 2 ;;
    --out-dir) OUT_DIR="${2:-$DEFAULT_OUT_DIR}"; shift 2 ;;
    --install-app) INSTALL_APP=1; shift ;;
    --no-dmg) MAKE_DMG=0; shift ;;
    -h|--help) echo "Usage: $0 [--version VER] [--out-dir DIR] [--install-app] [--no-dmg]"; exit 0 ;;
    *) echo "Unknown arg: $1" >&2; exit 2 ;;
  esac
done

APP_NAME="WeChatCloudSync"
DISPLAY_NAME="微信云同步助手"
BUILD_DIR="$(mktemp -d -t wxsync_build_XXXXXX)"
trap 'rm -rf "$BUILD_DIR"' EXIT

APP_DIR="$BUILD_DIR/${APP_NAME}.app"
CONTENTS="$APP_DIR/Contents"
MACOS_DIR="$CONTENTS/MacOS"
RES_DIR="$CONTENTS/Resources"

mkdir -p "$MACOS_DIR" "$RES_DIR/assistant" "$RES_DIR/scripts"

echo "==> [1/5] Generating macOS app icon (.icns)..."
BASE_PNG="$BUILD_DIR/icon_512.png"
ICONSET="$BUILD_DIR/AppIcon.iconset"
mkdir -p "$ICONSET"
python3 "$ROOT_DIR/packaging/make_icon.py" "$BASE_PNG" 512 >/dev/null
for sz in 16 32 128 256 512; do
  sips -z "$sz" "$sz" "$BASE_PNG" --out "$ICONSET/icon_${sz}x${sz}.png" >/dev/null
  s2=$((sz * 2))
  sips -z "$s2" "$s2" "$BASE_PNG" --out "$ICONSET/icon_${sz}x${sz}@2x.png" >/dev/null
done
iconutil -c icns "$ICONSET" -o "$RES_DIR/AppIcon.icns"

echo "==> [2/5] Copying clean assistant resources (no secrets / no DB / no pycache)..."
cp -R "$ROOT_DIR/assistant/"*.py "$RES_DIR/assistant/"
cp -R "$ROOT_DIR/scripts/"* "$RES_DIR/scripts/"
cp "$ROOT_DIR/README.md" "$RES_DIR/README.md"
# Also bundle server/redaction.py guarantee (already mirrored in assistant/redaction.py)
find "$RES_DIR" -name '._*' -delete
find "$RES_DIR" -name '__pycache__' -exec rm -rf {} + 2>/dev/null || true

cat > "$CONTENTS/Info.plist" <<EOF
<?xml version="1.0" encoding="UTF-8"?>
<!DOCTYPE plist PUBLIC "-//Apple//DTD PLIST 1.0//EN" "http://www.apple.com/DTDs/PropertyList-1.0.dtd">
<plist version="1.0">
<dict>
  <key>CFBundleName</key>
  <string>${APP_NAME}</string>
  <key>CFBundleDisplayName</key>
  <string>${DISPLAY_NAME}</string>
  <key>CFBundleIdentifier</key>
  <string>com.borry.wechat-cloud-sync</string>
  <key>CFBundleVersion</key>
  <string>${VERSION}</string>
  <key>CFBundleShortVersionString</key>
  <string>${VERSION}</string>
  <key>CFBundleExecutable</key>
  <string>${APP_NAME}</string>
  <key>CFBundleIconFile</key>
  <string>AppIcon</string>
  <key>CFBundlePackageType</key>
  <string>APPL</string>
  <key>LSMinimumSystemVersion</key>
  <string>12.0</string>
  <key>NSHighResolutionCapable</key>
  <true/>
  <key>NSAppTransportSecurity</key>
  <dict>
    <key>NSAllowsLocalNetworking</key>
    <true/>
  </dict>
</dict>
</plist>
EOF

SWIFT_SHELL="$ROOT_DIR/packaging/macos/WeChatCloudSyncShell.swift"
if command -v swiftc >/dev/null 2>&1 && [[ -f "$SWIFT_SHELL" ]]; then
  echo "==> [2.5/5] Compiling native macOS WKWebView desktop shell (macOS 12.0+ Universal if supported)..."
  mkdir -p "$BUILD_DIR/modcache"
  BIN_ARM64="$BUILD_DIR/${APP_NAME}-arm64"
  BIN_X64="$BUILD_DIR/${APP_NAME}-x86_64"
  swiftc -O -swift-version 5 -target arm64-apple-macosx12.0 -module-cache-path "$BUILD_DIR/modcache" \
    -framework AppKit -framework WebKit -o "$BIN_ARM64" "$SWIFT_SHELL"
  if swiftc -O -swift-version 5 -target x86_64-apple-macosx12.0 -module-cache-path "$BUILD_DIR/modcache" \
    -framework AppKit -framework WebKit -o "$BIN_X64" "$SWIFT_SHELL" 2>/dev/null; then
    lipo -create "$BIN_ARM64" "$BIN_X64" -output "$MACOS_DIR/${APP_NAME}"
    echo "    Built Universal binary (arm64 + x86_64, minos 12.0)"
  else
    cp "$BIN_ARM64" "$MACOS_DIR/${APP_NAME}"
    echo "    Built arm64 binary (minos 12.0)"
  fi
  chmod +x "$MACOS_DIR/${APP_NAME}"
  otool -l "$MACOS_DIR/${APP_NAME}" | grep -E "architecture|minos" | head -n 8 || true
else
  echo "==> [2.5/5] swiftc unavailable; falling back to standalone app-window launcher..."
  cat > "$MACOS_DIR/${APP_NAME}" <<'LAUNCHER_EOF'
#!/usr/bin/env bash
set -uo pipefail
export PATH="/opt/homebrew/bin:/usr/local/bin:/usr/bin:/bin:/usr/sbin:/sbin:${PATH:-}"
RES_DIR="$(cd "$(dirname "$0")/../Resources" && pwd)"
HOME_DATA="${HOME}/.wechat-cloud-sync"
LOG_FILE="${HOME_DATA}/app.log"
mkdir -p "$HOME_DATA"
PY=""
shopt -s nullglob
VOL_PY=(/Volumes/*/02-微信工具与数据/WeChatExport/.venv/bin/python /Volumes/*/WeChatExport/.venv/bin/python)
shopt -u nullglob
for cand in \
  "${WECHAT_EXPORT_HOME:-}/.venv/bin/python" \
  "$HOME/.local/share/wechat-cloud-sync/.venv/bin/python" \
  "${VOL_PY[@]}" \
  "$HOME/WeChatExport/.venv/bin/python" \
  "$(command -v python3 || true)"; do
  if [[ -n "$cand" && -x "$cand" ]]; then PY="$cand"; break; fi
done
if [[ -z "$PY" ]]; then
  osascript -e 'display alert "未找到 Python 3" message "请先安装 Python 3.10+ 后再打开微信云同步助手。"' >/dev/null 2>&1 || true
  exit 1
fi
echo "=== Launch $(date) py=${PY} ===" >> "$LOG_FILE"
nohup "$PY" "$RES_DIR/assistant/cli.py" ui --mode app --port 8799 >> "$LOG_FILE" 2>&1 &
exit 0
LAUNCHER_EOF
  chmod +x "$MACOS_DIR/${APP_NAME}"
fi

echo "==> [3/5] Ad-hoc signing ${APP_NAME}.app..."
codesign --force --deep --sign - "$APP_DIR"
codesign --verify --deep --strict "$APP_DIR"

if [[ "$INSTALL_APP" -eq 1 ]]; then
  echo "==> [3.5/5] Installing into /Applications/${APP_NAME}.app..."
  rm -rf "/Applications/${APP_NAME}.app"
  ditto "$APP_DIR" "/Applications/${APP_NAME}.app"
fi

if [[ "$MAKE_DMG" -eq 1 ]]; then
  echo "==> [4/5] Packaging DMG..."
  STAGE_DMG="$BUILD_DIR/dmg_root"
  mkdir -p "$STAGE_DMG" "$OUT_DIR"
  ditto "$APP_DIR" "$STAGE_DMG/${APP_NAME}.app"
  ln -s /Applications "$STAGE_DMG/Applications"
  cat > "$STAGE_DMG/安装说明.txt" <<TXT
微信云同步助手 (WeChatCloudSync) v${VERSION}
========================================

1. 将 WeChatCloudSync.app 拖入右侧 Applications（应用程序）文件夹。
2. 首次打开若 macOS 提示“无法验证开发者”，请在终端执行：
   xattr -cr /Applications/WeChatCloudSync.app
   或前往「系统设置 -> 隐私与安全性」点击「仍要打开」。
3. 双击打开后将弹出独立原生桌面窗口（无需浏览器标签页，内置实时进度条、步骤状态、速率/ETA 与执行日志）。
   所有配置与密钥仅保存于本机 ~/.wechat-cloud-sync/config.json（权限 0600）。
4. 如需更高性能中文分词与 zstd 解压，推荐通过一键安装脚本安装 .venv：
   gh api repos/Borry5/wechat-cloud-sync/contents/install.sh -H "Accept: application/vnd.github.raw" | bash
TXT
  DMG_PATH="$OUT_DIR/${APP_NAME}-${VERSION}.dmg"
  rm -f "$DMG_PATH"
  hdiutil create -volname "${APP_NAME} ${VERSION}" -srcfolder "$STAGE_DMG" -ov -format UDZO "$DMG_PATH" >/dev/null
  echo "==> [5/5] Done!"
  echo "DMG: $DMG_PATH"
  shasum -a 256 "$DMG_PATH"
else
  echo "==> [5/5] App built (no DMG requested)."
fi
