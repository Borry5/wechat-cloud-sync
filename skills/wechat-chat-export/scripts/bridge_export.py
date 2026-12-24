#!/usr/bin/env python3
"""Cross-platform bridge: chatlog-keeper master key -> SIWX decryption + AI/voice export."""
from __future__ import annotations

import argparse
import hashlib
import html as html_lib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
from datetime import datetime
from pathlib import Path

BASE_DIR = Path(os.environ.get("WECHAT_EXPORT_HOME", Path(__file__).resolve().parent.parent))
if not (BASE_DIR / "SIWX").is_dir() and (Path(__file__).resolve().parent / "SIWX").is_dir():
    BASE_DIR = Path(__file__).resolve().parent
SIWX_DIR = BASE_DIR / "SIWX"

os.environ.setdefault("SIWX_ROOT", str(BASE_DIR / "siwx_work"))
os.environ.setdefault("SIWX_DATA_DIR", str(BASE_DIR / "siwx_data"))
if sys.platform == "darwin":
    os.environ.setdefault("SIWX_KEYCHAIN_DISABLE", "1")
(BASE_DIR / "siwx_work").mkdir(parents=True, exist_ok=True)
(BASE_DIR / "siwx_data").mkdir(parents=True, exist_ok=True)

sys.path.insert(0, str(SIWX_DIR))

from siwx import discover, extract, keystore, sqlcipher  # noqa: E402
from siwx.api_chat import _contact_names  # noqa: E402
from siwx.exporter import run_export  # noqa: E402

PBKDF2_ITERS = 256000


def _default_data_root() -> Path:
    if sys.platform == "darwin":
        return Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files"
    if os.name == "nt":
        for cand in (
            Path.home() / "Documents/xwechat_files",
            Path.home() / "xwechat_files",
        ):
            if cand.is_dir():
                return cand
        return Path.home() / "Documents/xwechat_files"
    for cand in (
        Path.home() / "Documents/xwechat_files",
        Path.home() / ".xwechat_files",
        Path.home() / ".local/share/xwechat_files",
    ):
        if cand.is_dir():
            return cand
    return Path.home() / "Documents/xwechat_files"


def _find_accounts(data_root: Path | None) -> list[tuple[str, Path]]:
    accounts: list[tuple[str, Path]] = []
    if data_root and data_root.is_dir():
        for child in sorted(data_root.iterdir()):
            db_dir = child / "db_storage"
            if child.is_dir() and db_dir.is_dir():
                accounts.append((child.name, db_dir))
    if not accounts:
        # Fallback to SIWX cross-platform auto-discovery (handles Windows custom drives)
        try:
            for wxid, db_dir in discover.find_wechat_data_dirs():
                accounts.append((wxid, Path(db_dir)))
        except Exception:
            pass
    return accounts


def _chatlog_keeper_secret_dirs() -> list[Path]:
    dirs = [BASE_DIR / "ck_data" / "secrets"]
    if os.name == "nt":
        local_app = os.environ.get("LOCALAPPDATA") or str(Path.home() / "AppData/Local")
        dirs.append(Path(local_app) / "chatlog-keeper/data/secrets")
    elif sys.platform == "darwin":
        dirs.append(Path.home() / "Library/Application Support/chatlog-keeper/secrets")
    else:
        xdg = os.environ.get("XDG_DATA_HOME") or str(Path.home() / ".local/share")
        dirs.append(Path(xdg) / "chatlog-keeper/secrets")
    return dirs


def _load_master_key(key_hex: str | None, key_file: Path | None) -> bytes:
    if key_hex:
        return bytes.fromhex(key_hex.strip())
    if key_file and key_file.is_file():
        content = key_file.read_text(encoding="utf-8", errors="ignore").strip()
        if content.startswith("{"):
            data = json.loads(content)
            for k in ("key_hex", "key", "master_key", "passphrase_hex"):
                if k in data:
                    content = str(data[k]).strip()
                    break
        m = re.search(r"\b([0-9a-fA-F]{64})\b", content)
        if m:
            return bytes.fromhex(m.group(1))
    candidates: list[Path] = []
    for d in _chatlog_keeper_secret_dirs():
        if d.is_dir():
            candidates.extend(d.rglob("*.key"))
    for p in sorted(candidates, key=lambda x: x.stat().st_mtime, reverse=True):
        txt = p.read_text(encoding="utf-8", errors="ignore").strip()
        m = re.search(r"\b([0-9a-fA-F]{64})\b", txt)
        if m:
            print(f"[key] Discovered cached key: {p}")
            return bytes.fromhex(m.group(1))
    raise FileNotFoundError("No 64-hex master key found. Run key extraction first or pass --key-hex.")


def _register_keys(db_dir: Path, master_key: bytes) -> tuple[int, int]:
    entries = sqlcipher.collect_db_files(str(db_dir))
    store = keystore.load()
    verified = 0
    for entry in entries:
        salt_bytes = bytes.fromhex(entry.salt_hex)
        dk = hashlib.pbkdf2_hmac("sha512", master_key, salt_bytes, PBKDF2_ITERS, dklen=32)
        if sqlcipher.verify_enc_key(dk, entry.page1):
            keystore.insert(store, entry.salt_hex, dk.hex(), "chatlog_keeper_bridge")
            verified += 1
        elif sqlcipher.verify_enc_key(master_key, entry.page1):
            keystore.insert(store, entry.salt_hex, master_key.hex(), "chatlog_keeper_raw")
            verified += 1
    keystore.save(store)
    return verified, len(entries)


def _list_sessions(acc_out_dir: Path) -> list[dict]:
    names = _contact_names(acc_out_dir)
    sessions_db = acc_out_dir / "session" / "session.db"
    items: dict[str, dict] = {}
    if sessions_db.is_file():
        conn = sqlite3.connect(sessions_db)
        try:
            for row in conn.execute(
                "SELECT username, summary, last_timestamp FROM SessionTable ORDER BY last_timestamp DESC"
            ):
                un = (row[0] or "").strip()
                if un:
                    items[un] = {
                        "username": un,
                        "display": names.get(un, un),
                        "last_time": row[2] or 0,
                        "summary": row[1] or "",
                    }
        except sqlite3.Error:
            pass
        finally:
            conn.close()
    for un, disp in names.items():
        if un not in items:
            items[un] = {"username": un, "display": disp, "last_time": 0, "summary": ""}
    return sorted(items.values(), key=lambda x: x["last_time"], reverse=True)


def _parse_packed_voicetrans(blob: bytes | None) -> str:
    """Parse WeChat 4.x packed_info_data protobuf field 5 -> subfield 2 (UTF-8 voice transcript)."""
    if not blob or len(blob) < 6:
        return ""

    def _read_varint(buf: bytes, pos: int) -> tuple[int, int]:
        val = 0
        shift = 0
        while pos < len(buf):
            b = buf[pos]
            pos += 1
            val |= (b & 0x7F) << shift
            if not (b & 0x80):
                return val, pos
            shift += 7
        raise ValueError("truncated varint")

    def _iter_fields(buf: bytes):
        pos = 0
        while pos < len(buf):
            tag, pos = _read_varint(buf, pos)
            fno, wtype = tag >> 3, tag & 0x07
            if wtype == 0:
                val, pos = _read_varint(buf, pos)
                yield fno, wtype, val
            elif wtype == 2:
                ln, pos = _read_varint(buf, pos)
                if pos + ln > len(buf):
                    break
                yield fno, wtype, buf[pos : pos + ln]
                pos += ln
            elif wtype == 1:
                pos += 8
            elif wtype == 5:
                pos += 4
            else:
                break

    try:
        for fno, wtype, val in _iter_fields(blob):
            if fno == 5 and wtype == 2 and isinstance(val, bytes):
                for sfno, swtype, sval in _iter_fields(val):
                    if sfno == 2 and swtype == 2 and isinstance(sval, bytes):
                        txt = sval.decode("utf-8", "ignore").strip()
                        if txt:
                            return txt
    except Exception:
        pass
    return ""


def _load_packed_voicetrans_map(dec_dir: Path, chat_wxid: str) -> dict[tuple[int, int], str]:
    table = "Msg_" + hashlib.md5(chat_wxid.encode("utf-8")).hexdigest()
    msg_dir = dec_dir / "message"
    out: dict[tuple[int, int], str] = {}
    if not msg_dir.is_dir():
        return out
    for db in sorted(msg_dir.glob("*.db")):
        if db.name.startswith("._"):
            continue
        conn = None
        try:
            conn = sqlite3.connect(db)
            if not conn.execute(
                "SELECT 1 FROM sqlite_master WHERE type='table' AND name=?", (table,)
            ).fetchone():
                continue
            for lid, ts, packed in conn.execute(
                f"SELECT local_id, create_time, packed_info_data FROM [{table}] "
                f"WHERE (local_type & 0xFFFF)=34 AND length(packed_info_data) > 10"
            ):
                txt = _parse_packed_voicetrans(bytes(packed) if packed else None)
                if txt:
                    out[(int(ts or 0), int(lid or 0))] = txt
        except sqlite3.Error:
            pass
        finally:
            if conn is not None:
                conn.close()
    return out


def _extract_builtin_voicetrans(raw_content: str) -> str:
    if not raw_content:
        return ""
    m = re.search(r"<voicetrans[^>]*>(.*?)</voicetrans>", raw_content, re.S | re.I)
    if m:
        val = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S).strip()
        if val:
            return html_lib.unescape(val)
    m2 = re.search(r'<voicemsg\b[^>]*\bvoicetrans="([^"]*)"', raw_content, re.S | re.I)
    if m2 and m2.group(1).strip():
        return html_lib.unescape(m2.group(1).strip())
    return ""


def _find_whisper_cli() -> str | None:
    env_cli = os.environ.get("WHISPER_CLI", "").strip()
    if env_cli and Path(env_cli).is_file():
        return env_cli
    return shutil.which("whisper-cli") or shutil.which("whisper-cli.exe")


def _run_whisper_cli(whisper_cli: str, model_path: Path, wav_path: Path) -> str:
    cmd = [whisper_cli, "-m", str(model_path), "-l", "zh", "-nt", "-np", "-f", str(wav_path)]
    try:
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=90, check=False)
        if proc.returncode == 0:
            return " ".join(ln.strip() for ln in proc.stdout.splitlines() if ln.strip()).strip()
    except Exception:
        pass
    return ""


def _enrich_ai_export(
    json_path: Path,
    export_dir: Path,
    whisper_cli: str | None = None,
    whisper_model: Path | None = None,
    stt_missing: bool = False,
    dec_dir: Path | None = None,
) -> tuple[Path, Path, dict]:
    data = json.loads(json_path.read_text(encoding="utf-8"))
    session = data.get("session", {})
    messages = data.get("messages", [])
    display = session.get("displayName") or session.get("wxid") or "chat"
    safe_name = re.sub(r'[\\/:*?"<>|]+', "_", display)
    packed_trans_map = (
        _load_packed_voicetrans_map(dec_dir, session.get("wxid", ""))
        if dec_dir and session.get("wxid")
        else {}
    )

    ai_dir = export_dir / "ai_ready"
    ai_dir.mkdir(parents=True, exist_ok=True)
    md_path = ai_dir / f"{safe_name}_AI可读聊天记录.md"
    jsonl_path = ai_dir / f"{safe_name}_AI可读聊天记录.jsonl"

    voice_total = voice_builtin_trans = voice_whisper_trans = voice_wav_ok = 0

    with (
        open(md_path, "w", encoding="utf-8") as f_md,
        open(jsonl_path, "w", encoding="utf-8") as f_jl,
    ):
        f_md.write(f"# 微信聊天记录：{display}\n\n")
        f_md.write(f"- 会话 ID：`{session.get('wxid', '')}`\n")
        f_md.write(f"- 类型：{session.get('type', '')}\n")
        f_md.write(f"- 消息总数：{len(messages)}\n\n---\n\n")

        last_day = ""
        for msg in messages:
            ts = int(msg.get("createTime") or 0)
            dt = datetime.fromtimestamp(ts)
            day, hms = dt.strftime("%Y-%m-%d"), dt.strftime("%H:%M:%S")
            if day != last_day:
                f_md.write(f"## {day}\n\n")
                last_day = day

            who = "我" if msg.get("isSend") else (msg.get("senderDisplayName") or "对方")
            ltype = int(msg.get("localType") or 0)
            content = msg.get("content") or ""
            raw_content = msg.get("rawContent") or ""
            media_file = msg.get("mediaFile") or ""

            voice_meta = msg.get("voice") or {}
            voice_transcript = ""
            voice_transcript_src = ""
            duration_s = None

            if ltype == 34:
                voice_total += 1
                dur_ms = int(voice_meta.get("durationMs") or 0)
                duration_s = round(dur_ms / 1000.0, 1) if dur_ms else None
                if media_file and (export_dir / media_file).is_file():
                    voice_wav_ok += 1
                voice_transcript = _extract_builtin_voicetrans(raw_content) or packed_trans_map.get(
                    (ts, int(msg.get("localId") or 0)), ""
                )
                if voice_transcript:
                    voice_transcript_src = "wechat_builtin"
                    voice_builtin_trans += 1
                elif (
                    stt_missing
                    and whisper_cli
                    and whisper_model
                    and media_file.lower().endswith(".wav")
                    and (export_dir / media_file).is_file()
                ):
                    voice_transcript = _run_whisper_cli(
                        whisper_cli, whisper_model, export_dir / media_file
                    )
                    if voice_transcript:
                        voice_transcript_src = "whisper_local"
                        voice_whisper_trans += 1

                dur_label = f"{duration_s}s" if duration_s is not None else "未知时长"
                parts = [f"[语音 {dur_label}]"]
                if voice_transcript:
                    tag = "微信转文字" if voice_transcript_src == "wechat_builtin" else "离线转写"
                    parts.append(f"（{tag}：{voice_transcript}）")
                if media_file:
                    parts.append(f"[音频: {media_file}]")
                rendered = " ".join(parts)
            else:
                rendered = content.replace("\n", "  \n")
                if media_file:
                    rendered += f"  \n[媒体: {media_file}]"

            quote = msg.get("quote")
            if isinstance(quote, dict) and quote.get("content"):
                q_who = quote.get("senderName") or quote.get("sender") or ""
                q_txt = str(quote.get("content", "")).replace("\n", " ")[:120]
                f_md.write(f"> 引用 {q_who}: {q_txt}\n\n")

            f_md.write(f"**{who}** `{hms}`：{rendered}\n\n")

            rec = {
                "localId": msg.get("localId"),
                "createTime": ts,
                "time": f"{day} {hms}",
                "sender": who,
                "isSend": int(bool(msg.get("isSend"))),
                "localType": ltype,
                "typeName": msg.get("typeName", ""),
                "content": content,
                "mediaFile": media_file or None,
                "quote": quote,
                "link": msg.get("link"),
            }
            if ltype == 34:
                rec["voiceDurationSec"] = duration_s
                rec["voiceTranscript"] = voice_transcript or None
                rec["voiceTranscriptSource"] = voice_transcript_src or None
            f_jl.write(json.dumps(rec, ensure_ascii=False) + "\n")

    return md_path, jsonl_path, {
        "messages": len(messages),
        "voice_total": voice_total,
        "voice_wav_ok": voice_wav_ok,
        "voice_builtin_trans": voice_builtin_trans,
        "voice_whisper_trans": voice_whisper_trans,
    }


def main() -> int:
    ap = argparse.ArgumentParser(description="Cross-platform WeChat decrypt & export.")
    ap.add_argument("--data-root", type=Path, default=_default_data_root())
    ap.add_argument("--account", default="", help="Account folder name inside xwechat_files")
    ap.add_argument("--key-hex", default="", help="64-hex master key from chatlog-keeper")
    ap.add_argument("--key-file", type=Path, default=None)
    ap.add_argument("--contact", default="", help="Filter contact/group display name (substring)")
    ap.add_argument("--all-chats", action="store_true", help="Export all non-official chats")
    ap.add_argument("--list-only", action="store_true", help="Only list contacts")
    ap.add_argument("--stt-missing", action="store_true", help="Run whisper-cli for untranscribed voice")
    ap.add_argument("--whisper-model", type=Path, default=BASE_DIR / "models/ggml-small.bin")
    ap.add_argument("--use-decrypted", action="store_true", help="Reuse decrypted/ directory")
    ap.add_argument("--no-media", action="store_true", help="Skip image/video/file attachments (still exports voice)")
    ap.add_argument("--workers", type=int, default=4)
    args = ap.parse_args()

    dec_root = BASE_DIR / "decrypted"
    if args.use_decrypted:
        dec_accounts = [d for d in sorted(dec_root.iterdir()) if d.is_dir() and (d / "message").is_dir()]
        if not dec_accounts:
            print(f"No decrypted account found in {dec_root}", file=sys.stderr)
            return 1
        dec_dir = next((d for d in dec_accounts if d.name == args.account), None) if args.account else dec_accounts[0]
        if dec_dir is None:
            print(f"Decrypted account {args.account} not found", file=sys.stderr)
            return 1
        wxid = dec_dir.name
        print(f"[decrypt] Reusing decrypted dir: {dec_dir}")
    else:
        accounts = _find_accounts(args.data_root)
        if not accounts:
            print(f"No account found in {args.data_root}", file=sys.stderr)
            return 1
        wxid, db_dir = (
            next(((a, p) for a, p in accounts if a == args.account), (None, None))
            if args.account
            else accounts[0]
        )
        if not wxid:
            print(f"Account {args.account} not found", file=sys.stderr)
            return 1
        master_key = _load_master_key(args.key_hex or None, args.key_file)
        ok_cnt, total_cnt = _register_keys(db_dir, master_key)
        print(f"[keys] Verified & registered {ok_cnt}/{total_cnt} database keys")
        if ok_cnt == 0:
            return 2
        dec_dir = dec_root / wxid
        rep = extract.decrypt_dir(str(db_dir), str(dec_dir), log=print, workers=args.workers, use_cache=True)
        print(f"[decrypt] ok={rep['ok']} cached={rep['cached']} failed={rep['failed']} -> {dec_dir}")

    sessions = _list_sessions(dec_dir)
    if args.list_only:
        print(f"\nFound {len(sessions)} sessions (top 50):")
        for s in sessions[:50]:
            print(f"  {s['display']} ({s['username']})")
        return 0

    if args.contact:
        q = args.contact.strip().lower()
        targets = [s for s in sessions if q in (s["display"] or "").lower() or q in s["username"].lower()]
        if not targets:
            print(f"No session matched '{args.contact}'", file=sys.stderr)
            return 3
    elif args.all_chats:
        targets = [s for s in sessions if not s["username"].startswith("gh_")]
    else:
        print("Specify --contact <name>, --all-chats, or --list-only", file=sys.stderr)
        return 1

    export_root = BASE_DIR / "exports"
    export_root.mkdir(parents=True, exist_ok=True)
    whisper_cli = _find_whisper_cli() if args.stt_missing else None

    for s in targets:
        print(f"\n[export] Exporting: {s['display']} ({s['username']})")
        res = run_export(
            dec_dir,
            wxid,
            s["username"],
            display=s["display"],
            fmt=["json", "markdown", "html"],
            want_messages=True,
            want_media=not args.no_media,
            want_voice=True,
            want_avatars=not args.no_media,
            pack="none",
            export_root=export_root,
            progress=lambda pct, msg: print(f"  [{pct:3d}%] {msg}", flush=True) if msg else None,
        )
        json_files = [Path(f) for f in res.get("files", []) if str(f).endswith(".json")]
        if json_files:
            jf = json_files[0]
            md_p, jl_p, vstats = _enrich_ai_export(
                jf,
                jf.parent,
                whisper_cli=whisper_cli,
                whisper_model=args.whisper_model if args.whisper_model.is_file() else None,
                stt_missing=args.stt_missing,
                dec_dir=dec_dir,
            )
            print(f"  -> messages={res.get('message_count')}, voice={vstats}")
            print(f"  -> AI Markdown: {md_p}")
            print(f"  -> AI JSONL:    {jl_p}")

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
