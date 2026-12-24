# wechat-chat-export

Cross-platform (**Windows**, **macOS**, **Linux**) Agent Skill & local toolkit for decrypting and exporting **WeChat 4.x** chat history, decoding `.silk` voice notes, extracting built-in & high-speed offline **SenseVoice Small INT8 (`sherpa-onnx`)** / **Whisper** transcripts, serving chats via **local or self-hosted MCP**, and analyzing contact or group trends.

## Upstream Projects & Companion Repo

- [`labazhou2024/chatlog-keeper`](https://github.com/labazhou2024/chatlog-keeper) — Cross-platform key extraction, verification & cache
- [`ImUpXuu/SIWX`](https://github.com/ImUpXuu/SIWX) — SQLCipher 4 decryption, `pilk` SILK-to-WAV decoding, and multi-format export
- [`k2-fsa/sherpa-onnx`](https://github.com/k2-fsa/sherpa-onnx) — Default fast offline ASR (`SenseVoice Small INT8`, parallel multi-worker, ~64x realtime on Apple M4, punctuated)
- [`ggml-org/whisper.cpp`](https://github.com/ggml-org/whisper.cpp) — Optional offline ASR fallback (`whisper-cli` / `whisper-cli.exe`)
- [`Borry5/wechat-cloud-sync`](https://github.com/Borry5/wechat-cloud-sync) — Standalone macOS/Windows sync assistant + local/cloud read-only MCP server + OAuth 2.1

## Platform Matrix

| Platform | Key Extraction | Voice Decoding & Built-in Transcripts | Offline ASR |
|---|---|---|---|
| **Windows 10/11** | `chatlog-keeper --method auto` (passive memory scan + debugger fallback) | `pilk` WAV + `<voicetrans>` & `packed_info_data` protobuf | `sherpa-onnx` SenseVoice INT8 (fallback: `whisper-cli.exe`) |
| **macOS (Apple Silicon, SIP on)** | Unsandboxed private copy + `DYLD_INSERT_LIBRARIES` (`extract_key_macos27.py`) | `pilk` WAV + `<voicetrans>` & `packed_info_data` protobuf | `sherpa-onnx` SenseVoice INT8 4×2 CPU parallel (fallback: `whisper-cli`) |
| **Linux (x86_64 `.deb`)** | `chatlog-keeper --method active` (GDB hardware breakpoint, no root) | `pilk` WAV + `<voicetrans>` & `packed_info_data` protobuf | `sherpa-onnx` SenseVoice INT8 (fallback: `whisper-cli`) |

## Install as an Agent Skill

```bash
git clone https://github.com/Borry5/wechat-chat-export-skill.git ~/.gemini/config/skills/wechat-chat-export
```

*(Also bundled directly inside [`Borry5/wechat-cloud-sync`](https://github.com/Borry5/wechat-cloud-sync/tree/main/skills/wechat-chat-export).)*

See [`SKILL.md`](./SKILL.md) for full setup, fast ASR, local MCP, and trend analysis instructions.

## Disclaimer

Intended strictly for backing up and analyzing **your own** locally stored WeChat data. Never commit keys, decrypted databases, or chat exports to version control.
