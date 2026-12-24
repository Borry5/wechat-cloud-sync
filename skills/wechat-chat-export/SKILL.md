---
name: wechat-chat-export
description: >-
  Cross-platform (Windows, macOS, Linux) workflow to decrypt WeChat 4.x local
  databases, export chats to JSON/Markdown/HTML, decode SILK voices with
  built-in transcripts plus high-speed SenseVoice INT8 (sherpa-onnx) or Whisper
  offline ASR, serve chats via local/cloud MCP, and analyze contact or group
  trends. Use when the user wants to back up WeChat history, serve it to AI via
  MCP, or analyze chat trends.
---

# WeChat 4.x Cross-Platform Export, Fast ASR & MCP Workflow

End-to-end local workflow for **Windows**, **macOS**, and **Linux** to extract
WeChat 4.x (`<=4.0` and `4.1.x`) WCDB SQLCipher 4 keys, decrypt local databases,
decode `.silk` voice notes, recover built-in and high-speed offline
voice-to-text transcripts (`SenseVoice Small INT8` / `whisper.cpp`), optionally
sync text-only records into a **local or self-hosted read-only MCP server**
([`Borry5/wechat-cloud-sync`](https://github.com/Borry5/wechat-cloud-sync)),
and analyze relationship or topic trends.

> **Privacy & Authorization Boundary**: Only run against the user's own local
> WeChat account on their own device. Never upload keys, decrypted `.db` files,
> or exported chat logs to external services or public git repositories.

---

## Upstream Projects & Companion Repo

| Component | Upstream Repository | Role |
|---|---|---|
| Key extraction & cache | [`labazhou2024/chatlog-keeper`](https://github.com/labazhou2024/chatlog-keeper) | Windows passive scan + debugger fallback, Linux GDB hardware breakpoint, macOS key identity & verification |
| Decryption & export | [`ImUpXuu/SIWX`](https://github.com/ImUpXuu/SIWX) | Fast SQLCipher 4 page decryption, K-way shard merge, `pilk` SILK-to-WAV decoding, 8 export formats |
| Fast offline ASR (default) | [`k2-fsa/sherpa-onnx`](https://github.com/k2-fsa/sherpa-onnx) (`SenseVoice Small INT8`) | Parallel CPU multi-worker inference, auto-punctuated zh/yue/en/ja/ko, zero subtitle hallucinations (~63.8x realtime on Apple M4) |
| Offline ASR fallback | [`ggml-org/whisper.cpp`](https://github.com/ggml-org/whisper.cpp) | `whisper-cli` / `whisper-cli.exe` + `ggml-small.bin` fallback when `sherpa-onnx` is unavailable |
| Desktop Sync & MCP Server | [`Borry5/wechat-cloud-sync`](https://github.com/Borry5/wechat-cloud-sync) | Standalone macOS/Windows assistant, local & cloud read-only MCP server (`127.0.0.1:8788`), OAuth 2.1, redaction engine, text-only voice transcript sync |

### Platform Support Matrix

| OS | Default WeChat Data Path | Key Extraction Strategy | Setup / Run Scripts |
|---|---|---|---|
| **Windows 10/11** | `%USERPROFILE%\Documents\xwechat_files` (or custom WeChat path) | `chatlog-keeper extract-key --source wechat --method auto` (passive memory scan first, debugger fallback) | `scripts/setup.ps1`, `scripts/run_all.ps1` |
| **macOS (Apple Silicon, 12.0+)** | `~/Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files` | Unsandboxed private debug copy + `DYLD_INSERT_LIBRARIES` (`extract_key_macos27.py`, **SIP stays enabled**) | `scripts/setup.sh`, `scripts/run_all.sh` |
| **Linux (x86_64 `.deb`)** | `~/Documents/xwechat_files` or `~/.xwechat_files` | `chatlog-keeper extract-key --source wechat --method active` (GDB with Python support, no root required) | `scripts/setup.sh`, `scripts/run_all.sh` |

---

## Quick Start

### 1. One-Time Setup

- **macOS / Linux**:
  ```bash
  bash scripts/setup.sh /path/to/WeChatExport
  ```
- **Windows (PowerShell)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\setup.ps1 -WorkDir D:\WeChatExport
  ```

What setup installs:
1. Clones `chatlog-keeper` and `SIWX`.
2. Patches `chatlog-keeper` allowlist for WeChat `4.1.15 (270115)` on macOS and patches `SIWX` to ignore macOS exFAT `._*.db` AppleDouble metadata files.
3. Creates a Python 3.12 `.venv` (`pycryptodome`, `numpy`, `zstandard`, `flask`, `psutil`, `openpyxl`, `rich`, `pilk`, `ijson`, `jieba`, **`sherpa-onnx`**).

### 2. Extract Key, Decrypt & Export a Contact

- **macOS / Linux** (macOS Terminal needs **Full Disk Access** to read `~/Library/Containers/com.tencent.xinWeChat/Data/`):
  ```bash
  bash scripts/run_all.sh "<Contact Name>"
  ```
- **Windows (PowerShell)**:
  ```powershell
  powershell -ExecutionPolicy Bypass -File scripts\run_all.ps1 -Contact "<Contact Name>"
  ```

### 3. Reuse Already-Decrypted Databases

Once `decrypted/<account>/` exists, export any other contact or group without touching the live WeChat client or re-extracting keys:

```bash
# List sessions
.venv/bin/python scripts/bridge_export.py --use-decrypted --list-only

# Export text + decoded WAV voices + WeChat built-in transcripts (no container media access required)
.venv/bin/python scripts/bridge_export.py --use-decrypted --no-media --contact "<Contact Name>"

# Export with images/videos/avatars too
.venv/bin/python scripts/bridge_export.py --contact "<Contact Name>"
```

Outputs are written to `exports/<timestamp>_<contact>/`:
- `*.json`, `*.md`, `*.html`, `manifest.json`
- `media/*.wav` (decoded from SILK via `pilk`)
- `ai_ready/*_AI可读聊天记录.md` & `*_AI可读聊天记录.jsonl` (includes WeChat `<voicetrans>` XML **and** WeChat 4.x `packed_info_data` protobuf field `5 -> 2` transcripts)

### 4. High-Speed Offline Voice Transcription (`SenseVoice Small INT8` default, `Whisper` fallback)

For voice notes without built-in WeChat transcripts:

```bash
# Default: parallel SenseVoice Small INT8 via sherpa-onnx (auto-downloads model, ~64x realtime on M4)
.venv/bin/python scripts/transcribe_voices.py "exports/<timestamp>_<contact>"

# Optional fallback: Whisper.cpp
.venv/bin/python scripts/transcribe_voices.py "exports/<timestamp>_<contact>" --engine whisper
```

Notes:
- **Apple M4 benchmark (32 real WeChat clips)**: `SenseVoice INT8` `4 workers × 2 threads` achieved **~63.8x realtime** with clean punctuation and no subtitle hallucinations (`whisper-cli` `ggml-small.bin` ran ~0.5–0.7 clips/s and produced `(字幕製作:...)` hallucinations on silence). `coreml` EP was slower than parallel CPU on this workload.
- **Built-in WeChat voice cache**: On WeChat 4.x, `packed_info_data` protobuf field `5 -> 2` holds every client-cached voice transcript; rows without field `5 -> 2` contain only short status blobs.
- Bare punctuation (`.`, `。`) and subtitle-hallucination strings are filtered automatically. Resumable cache lives in `ai_ready/whisper_cache.jsonl`.

### 5. Local or Cloud MCP Access (via `Borry5/wechat-cloud-sync`)

Instead of exporting one contact at a time, sync all decrypted text & voice transcripts (**text-only, zero audio files uploaded**) into the companion read-only MCP server:

```bash
# Run MCP server 100% locally (127.0.0.1:8788, zero root / zero Caddy)
python3 server/server.py --local --configure-assistant --show-keys

# Sync text only (auto chunked .tar.gz archive mode)
python3 assistant/cli.py sync --mode auto

# Transcribe SILK voices in RAM via SenseVoice and push transcripts only (no audio)
python3 assistant/cli.py stt-sync --engine sensevoice --order private,group
```

See [`Borry5/wechat-cloud-sync`](https://github.com/Borry5/wechat-cloud-sync) for the standalone macOS/Windows desktop app, OAuth 2.1 setup, redaction controls, and MCP tool list (`chat_whoami`, `chat_overview`, `chat_list_sessions`, `chat_timeline`, `chat_stats`, `chat_search`, `chat_messages`, `chat_context`).

### 6. Analyze Chat Trends

1. Run quantitative aggregation:
   ```bash
   .venv/bin/python scripts/analyze_contact.py "exports/<timestamp>_<contact>/ai_ready/<name>_AI可读聊天记录.jsonl" --contact "<Name>"
   ```
2. Follow [analysis-guide.md](./references/analysis-guide.md) to combine quantitative metrics with sampled topic shifts across time phases.

---

## Troubleshooting & Notes

- **WeChat backup directories (`xwechat_backup` / `roam_device_info.dat` / `RMFH`)**: Phone-to-PC roaming backups use block-level `RMFH` encryption bound to the mobile client. Restore needed history into the active WeChat client first, then decrypt and export.
- **macOS 26/27 App Sandbox block**: Ad-hoc sandboxed copies cannot open `~/Library/Containers/com.tencent.xinWeChat/Data/`. `extract_key_macos27.py` uses an unsandboxed private copy + `DYLD_INSERT_LIBRARIES` container path bridge while keeping SIP enabled and `/Applications/WeChat.app` untouched.
- **Windows custom WeChat file path**: Pass `--data-root "D:\path\to\xwechat_files"` (or `-DataRoot`).
- **exFAT `._*.db` files**: Filtered automatically by patched `SIWX` and `bridge_export.py`.
- **`SIWX` zip deletion**: `bridge_export.py` forces `pack="none"` so exported folders are preserved for `ai_ready/` post-processing.
