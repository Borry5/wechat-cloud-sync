# WeChat Cloud Sync & MCP

[![License: MIT](https://img.shields.io/badge/License-MIT-green.svg)](./LICENSE)

Open-source, privacy-first **WeChat 4.x & QQ NT** local/cloud sync assistant, **read-only MCP server** (pure Python stdlib — runs **locally on `127.0.0.1:8788`** or self-hosted behind HTTPS), high-speed offline **SenseVoice Small INT8** ASR pipeline, and bundled **`wechat-chat-export` Agent Skill**.

## Features

- **`server/` — Independent Read-Only MCP Server (Pure Python 3.10+ stdlib)**:
  - Runs **100% locally** (`python3 server/server.py --local`) or self-hosted behind Caddy/Nginx HTTPS.
  - `POST /mcp` — Read-only Streamable HTTP JSON-RPC MCP (`chat_whoami`, `chat_overview`, `chat_list_sessions`, `chat_timeline`, `chat_day_log`, `chat_stats`, `chat_search`, `chat_messages`, `chat_context`).
    - Same read-only Key accesses **both WeChat & QQ (`qq:` prefix)** with `source` metadata and optional `source: "wechat" | "qq"` filtering.
    - Supports `format: "md" | "json"` (Markdown saves 40–60% tokens), fuzzy `resolve_session()` (returning candidate lists on 404), cross-session `chat_day_log(from, to)`, and persisted `sensitivity_tags` filtering.
  - **OAuth 2.1 + API Key Auth** — RFC 9728 / RFC 8414 / RFC 7591 DCR + PKCE S256 + 6-digit pairing codes + SHA-256 hashed API Keys (`sk-wx-r-...`).
  - `POST /ingest/batch` & `POST /ingest/archive` — Idempotent incremental sync and chunked `.tar.gz` archive upload (with path-traversal and zip-bomb guards).
  - `POST /ingest/media` — Optional media storage (disabled by default).
  - `GET/POST /control/*` & `/admin/*` — Remote delete, retroactive redaction policy toggle & re-run, key management, PBKDF2-SHA256 `600k` admin login, RFC 6238 TOTP 2FA, and optional `X-Comm-Key` (`wx_comm_...`).
- **`assistant/` — Cross-Platform Desktop Assistant (macOS 12.0+ / Windows 10+ / Linux)**:
  - **OS-standard application data directory**: macOS `~/Library/Application Support/WeChatCloudSync` (logs: `~/Library/Logs/WeChatCloudSync`), Windows `%LOCALAPPDATA%\WeChatCloudSync`, Linux `${XDG_DATA_HOME:-~/.local/share}/wechat-cloud-sync` (override with `WX_SYNC_HOME`; automatic non-destructive migration from legacy paths).
  - **Backup inspector & restorer (`backup-scan` / `backup-restore`)**:
    - `.xb` SQLite NAS/migration backups (`duyufansh2008/wx-backup-decrypt` algorithm): **automatic known-plaintext XOR key recovery** (+ IMEI/UIN & single-byte fallback) restoring text messages & voice entries to JSONL.
    - WeChat 4.x `xwechat_backup/` (`RMFH`/`RMFT` AES-GCM): full offline incremental package scanner + optional key-supplied AES-GCM decryption & `.tar.enc` media extraction (`--rmfh-key-hex`; honestly reports `key_required` when no session key is provided, never hooks live WeChat).
  - Standalone native macOS Universal (`arm64` + `x86_64`) `WKWebView` app (`WeChatCloudSync.app`), Windows/Linux `pywebview` or Edge/Chrome `--app=` window.
  - Clean 5-tab, two-stage UI: **`同步 / 解密 / 服务器 / AI 接入 / 范围与脱敏`**.
    - **Stage 1 — Local Decrypt & Optional Media Archive (`解密`)**: Full or incremental decryption into OS-standard `<AppData>/decrypted/<source>/<account>/` (`wechat` / `qq`), plus optional local media extraction (`images`, `video`, `audio`, `documents`, `archives`, `other_files`) with `(size, mtime)` skip, per-file size cap, and `2 GB` free-disk floor (`cli.py media-extract`).
    - **Stage 2 — Flexible Server Sync (`服务器` / `同步`)**: Connect to any compatible MCP server either by **manual fields + saved profile switcher** or by **importing/exporting a `wechat-cloud-sync.server-profile.v1` JSON profile** (`cli.py server-import` / `server-export`, secrets stripped by default unless `--include-secrets`), then sync `--source {wechat,qq,all}`.
  - **QQ NT 9.x compatibility (`qq-probe` / `qq-decrypt` / `qq-import`)**: Reuses `chatlog-keeper` for Windows/Linux QQ NT decryption; on macOS (where `QQ.app` keeps Hardened Runtime), imports JSON/JSONL exports from `qqnt-export-macos` / `chatlog-keeper` / `qq-chat-exporter` into `<AppData>/decrypted/qq/<account>/` and merges into MCP under the `qq:` session namespace.
  - **High-speed offline ASR**: Default **`SenseVoice Small INT8` via `sherpa-onnx`** (parallel multi-worker CPU, pure-RAM SILK→PCM→float32 decoding, zero temp WAV files, auto-punctuated, zero subtitle hallucinations, **~63.8x realtime on Apple M4** vs `0.5–0.7 clips/s` with `whisper-cli`), auto-download & Whisper fallback.
  - **Text-only voice sync**: Transcribes local `media_*.db` voices and uploads **only transcript text** (zero audio files uploaded).
  - **Anti-ban offline-first reader**: Copies decrypted DBs read-only before scanning; never injects, hooks, or patches the running WeChat process.
  - **Fast regex + context sensitive-info engine (`sensitive scan` / `policy`)**: Single-pass prefilters + 3-message sliding context window (`~28.8 ms` / 5,000 msgs), automatic tag annotation (`credential`, `otp`, `id_card`, `bank_card`, `phone`, `address`, `context_secret`, etc.), and **separate local vs cloud switches** (`local_storage_mode: raw|redact|drop`, `cloud_sync_mode: allow|redact|drop`).
  - **Agent-friendly CLI (`wechat-sync`) & structured rotating logs**: Ready for Codex / WorkBuddy / Antigravity (`capabilities`, `diag`, `logs`, `config`, `server`, `app`, `sensitive`, `export-text`, `sync --text-only --profile`), with secret-scrubbing rotating `events.jsonl` (`5 MB × 3`, `0600`).
- **`skills/wechat-chat-export/` — Bundled Cross-Platform Agent Skill**:
  - Updated mirror of [`Borry5/wechat-chat-export-skill`](https://github.com/Borry5/wechat-chat-export-skill) (Windows / macOS / Linux decrypt, export, SenseVoice/Whisper ASR, trend analysis, and MCP integration).

---

## One-Line Desktop App Install

### macOS / Linux (Terminal)

```bash
curl -fsSL https://raw.githubusercontent.com/Borry5/wechat-cloud-sync/main/install.sh | bash
```

### Windows (PowerShell)

```powershell
irm https://raw.githubusercontent.com/Borry5/wechat-cloud-sync/main/install.ps1 | iex
```

*(Or download the macOS Universal `.dmg` from [GitHub Releases](https://github.com/Borry5/wechat-cloud-sync/releases).)*

---

## Run the MCP Server Locally (Zero Cloud Server Needed)

No root, no Caddy, no Docker required — pure Python 3.10+ stdlib:

```bash
# macOS / Linux
bash scripts/start_local_mcp.sh --configure-assistant --show-keys
# (Equivalent: python3 server/server.py --local --configure-assistant --show-keys)
# (Or via CLI: python3 assistant/cli.py mcp-local --configure-assistant --show-keys)

# Windows PowerShell
powershell -ExecutionPolicy Bypass -File scripts\start_local_mcp.ps1 --configure-assistant --show-keys
```

What `--local` does:
1. Stores SQLite DB (`chat.db`) and keys (`keys.json`, `0600`) in `~/.wechat-cloud-sync/mcp-local/` (Windows: `%APPDATA%\WeChatCloudSync\mcp-local\`).
2. Auto-generates `admin_key` (`sk-wx-a-...`) and read-only `read_key` (`sk-wx-r-...`) on first run.
3. Sets OAuth 2.1 discovery URLs to `http://127.0.0.1:8788`.
4. With `--configure-assistant`, writes `base_url` and `admin_key` straight into your desktop assistant's `config.json`.
5. Prints a ready-to-paste `mcp.json` snippet for **Cursor / Claude Desktop / Windsurf / any Streamable HTTP MCP client**:

```json
{
  "mcpServers": {
    "wechat-local": {
      "type": "http",
      "url": "http://127.0.0.1:8788/mcp",
      "headers": {
        "Authorization": "Bearer sk-wx-r-YOUR_LOCAL_READ_KEY"
      }
    }
  }
}
```

Then run the desktop assistant (`wechat-sync ui` or `/Applications/WeChatCloudSync.app`) or CLI to sync chats & voice transcripts locally:

```bash
# Sync chat text (auto-selects chunked .tar.gz archive or streaming; source: wechat | qq | all)
python3 assistant/cli.py sync --mode auto --source all

# Transcribe voices offline with SenseVoice INT8 and push transcripts only (no audio)
python3 assistant/cli.py stt-sync --engine sensevoice --order private,group

# Export / import server connection profiles (JSON, secrets omitted unless --include-secrets)
python3 assistant/cli.py server-export --name my-server --out server-profile.json
python3 assistant/cli.py server-import server-profile.json --test

# Probe, decrypt (Windows/Linux), or import (macOS/cross-platform) QQ NT exports
python3 assistant/cli.py qq-probe
python3 assistant/cli.py qq-import ./qq_export.json --account default
# python3 assistant/cli.py qq-decrypt [--full]

# Incrementally archive selected local media categories into AppData/decrypted/
python3 assistant/cli.py media-extract /path/to/source_media --dest /path/to/AppData/decrypted/wechat/acc/media --types images,video,audio,documents,archives

# Agent control, diagnostics, logs & context-aware sensitive policy
wechat-sync capabilities
wechat-sync diag
wechat-sync logs --tail 30 --level error
wechat-sync server test
wechat-sync app status
wechat-sync sensitive scan --source all --limit 10000
wechat-sync sensitive policy --local raw --cloud redact --context on --auto-tag on
wechat-sync sync --source all --text-only --mode auto --profile
wechat-sync export-text --source all
```

### Enable Privacy Pre-Commit Guard (Recommended for Forks)

```bash
git config core.hooksPath .githooks
cp .privcheck-words.example .privcheck-words  # optional, gitignored
```

---

## Self-Hosted Cloud Deployment (Optional)

1. Copy [`server/.deploy.env.example`](./server/.deploy.env.example) to `server/.deploy.env` (gitignored) and fill in your SSH host, domain, and optional Caddy settings.
2. On your server, configure `/etc/wechat-mcp.env` with `WX_MCP_PUBLIC_URL`, `WX_MCP_DOCS_URL`, and `WX_MCP_TOTP_ISSUER`.
3. Deploy with backup-first rolling update:

```bash
bash server/deploy.sh [--update-caddy]
# Rollback if needed:
bash server/deploy.sh --rollback latest
```

---

## Build macOS Universal DMG

```bash
bash packaging/build_macos_dmg.sh --version 1.8.1 --install-app
```

*(Outputs to `${TMPDIR:-/tmp}/WeChatCloudSync-dist/` by default and prints SHA-256 to stdout without saving a `.sha256` file.)*

---

## Run Tests

```bash
python3 -m unittest discover -s server/tests -v
python3 -m unittest discover -s assistant/tests -v
```

---

## Security & Privacy Disclaimer

- Intended strictly for backing up, indexing, and analyzing **your own** locally stored WeChat data on devices you own or administer.
- API keys and communication keys are stored **strictly as SHA-256 hashes** on the server; local secrets live in `~/.wechat-cloud-sync/` (`0600`).
- Raw WeChat databases and encryption keys never leave your local device.
- Licensed under the [MIT License](./LICENSE).
