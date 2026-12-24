# WeChat Cloud Sync & MCP

Independent, privacy-first WeChat 4.x cloud sync & read-only MCP service plus a cross-platform (macOS / Windows / Linux) local sync assistant.

## Components

- `server/`: Pure-stdlib Python 3.10+ HTTP service (`127.0.0.1:8788`) behind Caddy HTTPS:
  - `POST /mcp` — Read-only Streamable HTTP JSON-RPC MCP (`read` scope, modeled after `cashflow-mcp`, optional `Mcp-Session-Id`, SSE + JSON).
  - `POST /ingest/batch` — Idempotent incremental message & session upsert (`ingest` scope).
  - `POST /ingest/media` — Optional media upload (disabled by default, guarded by file size, quota, and free-disk threshold).
  - `GET/POST /control/*` — Remote control API for the local assistant (`admin` scope): server stats, delete session/date-range/media/all, retroactive redaction policy toggle & re-run, MCP read key management (SHA-256 hash-only).
  - `GET /health` — Unauthenticated liveness probe (counts/version omitted).
- `assistant/`: Cross-platform local sync assistant (standalone native desktop window + real-time progress console on `127.0.0.1:8799` + full CLI):
  - **macOS native window**: Compiled Swift AppKit + `WKWebView` app (`WeChatCloudSync.app`) with dark titlebar, native menus/dialogs, zero browser tabs or address bar.
  - **Windows / Linux standalone window**: Automatically uses `pywebview` if installed, else Edge/Chrome/Chromium `--app=` frameless standalone window.
  - **Real-time progress**: Background job engine with 6-step visual stepper, dual progress bars, throughput (`msg/s`), ETA, redaction chips, top-session chart, sample before/after preview, live logs, and graceful cancel (`⏹ 安全停止`).
  - Anti-ban offline-first reader (never injects/hooks/patches live WeChat or calls Tencent APIs).
  - Optional key extraction integration referencing the `wechat-chat-export` skill (`chatlog-keeper` + `SIWX` + macOS unsandboxed copy).
  - Voice built-in transcript (`packed_info_data` protobuf `5 -> 2`) + optional offline Whisper STT.
  - Configurable sync scope (all private / groups / whitelist / blacklist / date floor / optional media default OFF).
  - Granular local + server redaction toggles (`none` / `credentials_only` / `high_risk` / `strict_with_pseudonyms`) with dry-run preview.
  - Advanced server settings (URL/IP, keys, batch size, TLS, paths, Whisper).
  - Daily user-prompt scheduler (`launchd` + native macOS dialog, Windows Task Scheduler + Toast/MessageBox).

## One-Line Install from Private GitHub Repo

Requires [GitHub CLI (`gh`)](https://cli.github.com/) signed in (`gh auth login`) or SSH access to `Borry5/wechat-cloud-sync`:

### macOS / Linux (Terminal)

```bash
gh api repos/Borry5/wechat-cloud-sync/contents/install.sh -H "Accept: application/vnd.github.raw" | bash
```

### Windows (PowerShell)

```powershell
gh api repos/Borry5/wechat-cloud-sync/contents/install.ps1 -H "Accept: application/vnd.github.raw" | Invoke-Expression
```

*(Fallback without `gh`: `git clone git@github.com:Borry5/wechat-cloud-sync.git` then run `bash install.sh` or `powershell -ExecutionPolicy Bypass -File install.ps1`.)*

## Build macOS DMG

```bash
bash packaging/build_macos_dmg.sh --version 1.1.0 --out-dir ~/Desktop
```

## Quick Start

```bash
# Start local sync assistant Web UI (macOS / Linux)
python3 assistant/cli.py ui

# Or double-click:
#   macOS:   /Applications/WeChatCloudSync.app (or scripts/start_assistant.command)
#   Windows: Desktop\WeChatCloudSync.lnk (or scripts\start_assistant.bat)
```

## Security Notes

- API keys are stored **strictly as SHA-256 hashes** on the server.
- Local secrets live in `~/.wechat-cloud-sync/config.json` (`0600`). Never commit keys, decrypted DBs, or chat exports.
- Raw WeChat databases and encryption keys never leave your local device.
