"""WeChat backup inspector & direct text/voice restorer.

Supports two open-source-documented formats honestly and transparently:
1. `xb_sqlite` — WeChat NAS / Android migration `.xb` SQLite backup databases
   (algorithm adapted from `duyufansh2008/wx-backup-decrypt`):
   - Automatic known-plaintext XOR key recovery (`wx_backup_history.display` vs `wx_chat.content`).
   - Optional `MD5(IMEI + UIN)[:7]` fallback and single-byte XOR brute-force fallback.
   - Restores text messages + voice message placeholders/metadata into standard JSONL.
2. `rmfh_xwechat` — WeChat 4.x PC roaming backup directories (`xwechat_backup/`):
   - Full offline inventory of `RMFH` (128B header, IV at `[19:31]`) + `RMFT` (128B footer, GCM tag at `[10:26]`)
     containers (`ChatPackage/<start_ms>-<end_ms>`, `Index/*`, `Media/*.tar.enc`), plus incremental range detection.
   - Direct AES-GCM decryption & protobuf UTF-8 string + `.tar.enc` media extraction when the user legally
     supplies their own backup AES session key (`--rmfh-key-hex`). Without that key, reports `key_required`
     honestly (no live-process hooking, no anti-ban violation).
"""

from __future__ import annotations

import hashlib
import io
import json
import re
import sqlite3
import tarfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import config

CN = timezone(timedelta(hours=8))
_PKG_RE = re.compile(r"^(\d{10,13})-(\d{10,13})$")
_HEX_RE = re.compile(r"^[0-9a-fA-F]+$")
_UTF8_RUN_RE = re.compile(r"(?:[\u4e00-\u9fa5A-Za-z0-9，。！？、；：（）“”‘’,.!?:;()\[\]\-_/ @]{2,})")


def _is_likely_hex(s: str) -> bool:
    return bool(s and len(s) >= 4 and len(s) % 2 == 0 and _HEX_RE.match(s))


def _xor_decrypt_hex(hex_str: str, key_bytes: bytes) -> str | None:
    if not hex_str or len(hex_str) % 2 != 0 or not key_bytes:
        return None
    try:
        cipher = bytes.fromhex(hex_str)
        if len(key_bytes) == 1:
            plain = bytes(b ^ key_bytes[0] for b in cipher)
        else:
            plain = bytes(b ^ key_bytes[i % len(key_bytes)] for i, b in enumerate(cipher))
        return plain.decode("utf-8", errors="replace")
    except Exception:
        return None


def _try_decrypt_field(value: Any, key_bytes: bytes) -> str:
    s = "" if value is None else str(value)
    if _is_likely_hex(s) and key_bytes:
        dec = _xor_decrypt_hex(s, key_bytes)
        if dec is not None and "\ufffd" not in dec:
            return dec
    return s


def _safe_filename(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (s or "").strip())[:60] or "session"


def _fmt_ms(ms: int) -> str:
    if ms <= 0:
        return ""
    sec = ms / 1000.0 if ms > 10_000_000_000 else float(ms)
    return datetime.fromtimestamp(sec, tz=CN).strftime("%Y-%m-%d %H:%M:%S +08:00")


def detect_backup(path: Path) -> str:
    p = path.expanduser()
    if p.is_file():
        if p.suffix.lower() == ".xb":
            return "xb_sqlite"
        try:
            if p.read_bytes()[:16] == b"SQLite format 3\x00":
                conn = sqlite3.connect(f"file:{p.as_posix()}?mode=ro", uri=True)
                try:
                    tabs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
                    if "wx_chat" in tabs:
                        return "xb_sqlite"
                finally:
                    conn.close()
        except Exception:
            pass
    if p.is_dir():
        for hit in p.rglob("*"):
            if hit.name.startswith("._"):
                continue
            if hit.is_file() and (hit.parent.name == "ChatPackage" or hit.name == "backup.attr"):
                try:
                    if hit.read_bytes()[:4] == b"RMFH":
                        return "rmfh_xwechat"
                except OSError:
                    continue
            if hit.is_file() and hit.suffix.lower() == ".xb":
                return "xb_sqlite"
    return "unknown"


def _discover_xb_key(conn: sqlite3.Connection, imei: str = "", uin: str = "") -> tuple[bytes | None, str]:
    """Recover XOR key for `.xb` backup DBs via known-plaintext, IMEI/UIN, or single-byte brute force."""
    tabs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
    if "wx_backup_history" in tabs and "wx_chat" in tabs:
        pairs: list[tuple[bytes, bytes]] = []
        try:
            rows = conn.execute(
                "SELECT display, talkerId, endTime FROM wx_backup_history "
                "WHERE display IS NOT NULL AND display != '' AND length(display) > 2 AND length(display) < 80"
            ).fetchall()
            for disp, talker, endtime in rows:
                r = conn.execute(
                    "SELECT content FROM wx_chat WHERE session = ? AND create_time = ? AND msg_type = 1 LIMIT 1",
                    (talker, endtime),
                ).fetchone()
                if r and r[0] and _is_likely_hex(str(r[0])):
                    pb = str(disp).encode("utf-8")
                    cb = bytes.fromhex(str(r[0]))
                    if len(pb) == len(cb):
                        pairs.append((pb, cb))
        except sqlite3.Error:
            pairs = []

        if pairs:
            key_lists = [[p ^ c for p, c in zip(pb, cb)] for pb, cb in pairs]
            first = key_lists[0][0]
            if all(k == first for kl in key_lists for k in kl):
                return bytes([first]), "known_plaintext_single_byte"
            max_len = min(32, max(len(kl) for kl in key_lists))
            for period in range(2, max_len + 1):
                if all(kl[i] == kl[i % period] for kl in key_lists for i in range(len(kl))):
                    return bytes(key_lists[0][:period]), f"known_plaintext_repeat_{period}b"

    if imei and uin:
        digest = hashlib.md5(f"{imei}{uin}".encode("utf-8")).hexdigest()[:7].encode("ascii")
        return digest, "imei_uin_md5"

    # Single-byte brute force scored by valid UTF-8 printable ratio on sample rows
    if "wx_chat" in tabs:
        samples = [
            str(r[0])
            for r in conn.execute("SELECT content FROM wx_chat WHERE msg_type = 1 AND content IS NOT NULL LIMIT 40").fetchall()
            if _is_likely_hex(str(r[0]))
        ]
        if samples:
            best_k, best_score = None, -1.0
            for k in range(256):
                ok_chars = 0
                total_chars = 0
                for hx in samples[:15]:
                    try:
                        raw = bytes(b ^ k for b in bytes.fromhex(hx))
                        txt = raw.decode("utf-8")
                    except Exception:
                        total_chars += 4
                        continue
                    total_chars += max(1, len(txt))
                    ok_chars += sum(1 for ch in txt if ch.isprintable() or ch in "\r\n\t")
                score = ok_chars / max(1, total_chars)
                if score > best_score:
                    best_score = score
                    best_k = k
            if best_k is not None and best_score >= 0.92:
                return bytes([best_k]), "bruteforce_single_byte"
    return None, "not_found"


def scan_backup(path_str: str, *, after_ts: int = 0) -> dict[str, Any]:
    p = Path(path_str).expanduser()
    if not p.exists():
        return {"ok": False, "error": f"路径不存在: {p}"}
    kind = detect_backup(p)
    if kind == "xb_sqlite":
        db_file = p if p.is_file() else next((x for x in sorted(p.rglob("*.xb")) if not x.name.startswith("._")), None)
        if db_file is None:
            return {"ok": False, "error": "未找到 .xb 数据库文件"}
        conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True)
        try:
            tabs = sorted(r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'"))
            msg_cnt = int(conn.execute("SELECT COUNT(*) FROM wx_chat").fetchone()[0]) if "wx_chat" in tabs else 0
            voice_cnt = int(conn.execute("SELECT COUNT(*) FROM wx_chat WHERE msg_type = 34").fetchone()[0]) if "wx_chat" in tabs else 0
            key_b, method = _discover_xb_key(conn)
            return {
                "ok": True,
                "format": "xb_sqlite",
                "path": str(db_file),
                "tables": tabs,
                "messages": msg_cnt,
                "voices": voice_cnt,
                "key_auto_recoverable": key_b is not None,
                "key_method": method,
                "direct_decrypt_supported": True,
                "source_project": "duyufansh2008/wx-backup-decrypt",
            }
        finally:
            conn.close()

    if kind == "rmfh_xwechat":
        rmfh_files = 0
        rmft_files = 0
        media_enc = 0
        pkgs: list[dict[str, Any]] = []
        inc_pkgs = 0
        max_end_ms = 0
        roam_devices = 0
        sample_meta: dict[str, Any] = {}
        for f in sorted(p.rglob("*")):
            if f.name.startswith("._") or f.is_dir():
                continue
            if f.name == "roam_device_info.dat":
                roam_devices += 1
                continue
            sz = f.stat().st_size
            if sz < 256:
                continue
            try:
                with open(f, "rb") as rf:
                    hdr = rf.read(128)
                    if hdr[:4] != b"RMFH":
                        continue
                    rmfh_files += 1
                    rf.seek(-128, 2)
                    ftr = rf.read(128)
                    if ftr[:4] == b"RMFT":
                        rmft_files += 1
            except OSError:
                continue
            if f.parent.name == "Media" and f.name.endswith(".tar.enc"):
                media_enc += 1
            if f.parent.name == "ChatPackage":
                m = _PKG_RE.match(f.name)
                t0, t1 = (int(m.group(1)), int(m.group(2))) if m else (0, 0)
                if t1 > max_end_ms:
                    max_end_ms = t1
                is_inc = bool(after_ts > 0 and (t1 / 1000.0 if t1 > 10_000_000_000 else float(t1)) > after_ts)
                if is_inc:
                    inc_pkgs += 1
                pkgs.append({"file": str(f.relative_to(p)), "start_ms": t0, "end_ms": t1, "size": sz, "incremental": is_inc})
                if not sample_meta:
                    sample_meta = {
                        "name": f.name,
                        "magic": "RMFH/RMFT",
                        "iv_hex_len": 24,
                        "tag_hex_len": 32,
                        "cipher_bytes": sz - 256,
                    }
        pkgs.sort(key=lambda x: x["end_ms"], reverse=True)
        return {
            "ok": True,
            "format": "rmfh_xwechat",
            "path": str(p),
            "rmfh_files": rmfh_files,
            "rmft_files": rmft_files,
            "chat_packages": len(pkgs),
            "incremental_packages": inc_pkgs,
            "media_archives": media_enc,
            "roam_devices": roam_devices,
            "newest_end_time": _fmt_ms(max_end_ms),
            "sample_container": sample_meta,
            "newest_packages": pkgs[:8],
            "direct_decrypt_supported": "with_key_only",
            "note": (
                "微信 4.x PC 漫游备份使用 RMFH(128B)/AES-GCM/RMFT(128B) 容器封装；"
                "目前开源社区尚无离线免密钥直解方案（密钥由手机端配对协商，不在 roam_device_info.dat 内）。"
                "若你已合法持有备份会话密钥，可传入 --rmfh-key-hex 尝试离线解包；"
                "否则请先在微信客户端「迁移与备份 → 恢复聊天记录」恢复至桌面端，再用已缓存 SQLCipher 主密钥增量解密。"
            ),
        }

    return {"ok": False, "format": "unknown", "path": str(p), "error": "未识别的备份格式（支持 .xb SQLite 或微信 4.x xwechat_backup/ 目录）"}


def restore_xb_backup(
    path_str: str,
    out_dir: Path | None = None,
    *,
    imei: str = "",
    uin: str = "",
) -> dict[str, Any]:
    """Decrypt a `.xb` SQLite backup database into standard JSONL text files (no media binaries)."""
    p = Path(path_str).expanduser()
    db_file = p if p.is_file() else next((x for x in sorted(p.rglob("*.xb")) if not x.name.startswith("._")), None)
    if db_file is None or not db_file.is_file():
        return {"ok": False, "error": f"未找到 .xb 数据库文件: {path_str}"}

    target_root = (out_dir or (config.default_config_dir() / "restored_xb")).expanduser()
    sess_dir = target_root / "sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)

    conn = sqlite3.connect(f"file:{db_file.as_posix()}?mode=ro", uri=True)
    conn.row_factory = sqlite3.Row
    try:
        key_b, method = _discover_xb_key(conn, imei=imei, uin=uin)
        if key_b is None:
            return {"ok": False, "error": "无法自动恢复 .xb 异或密钥，请尝试提供 --imei 与 --uin 参数"}

        names: dict[str, str] = {}
        tabs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
        if "wx_friend" in tabs:
            for r in conn.execute("SELECT * FROM wx_friend"):
                d = dict(r)
                uid = str(d.get("userName") or d.get("wxid") or d.get("id") or "").strip()
                if uid:
                    names[uid] = str(d.get("conRemark") or d.get("remark") or d.get("nickname") or d.get("nickName") or uid)
        if "wx_group" in tabs:
            for r in conn.execute("SELECT * FROM wx_group"):
                d = dict(r)
                uid = str(d.get("groupId") or d.get("chatroomName") or d.get("userName") or "").strip()
                if uid:
                    names[uid] = str(d.get("nickName") or d.get("nickname") or uid)

        handles: dict[str, Any] = {}
        stats: dict[str, dict[str, Any]] = {}
        total_msgs = 0
        total_me = 0
        total_voices = 0

        try:
            for r in conn.execute("SELECT * FROM wx_chat ORDER BY session, create_time ASC"):
                d = dict(r)
                sid = str(d.get("session") or d.get("talker") or "unknown").strip()
                ct_raw = int(d.get("create_time") or d.get("createTime") or 0)
                ct = ct_raw // 1000 if ct_raw > 10_000_000_000 else ct_raw
                mtype = int(d.get("msg_type") or d.get("type") or 1)
                is_send = int(bool(d.get("is_send") or d.get("isSend") or 0))
                raw_content = d.get("content")
                content = _try_decrypt_field(raw_content, key_b) if mtype == 1 else (
                    "[语音]" if mtype == 34 else ("[图片]" if mtype == 3 else f"[类型{mtype}]")
                )
                disp = names.get(sid, sid)
                if sid not in handles:
                    fn = f"{_safe_filename(disp)}__{re.sub(r'[^A-Za-z0-9_@-]+', '_', sid)[:24]}.jsonl"
                    handles[sid] = (open(sess_dir / fn, "w", encoding="utf-8"), fn)
                    stats[sid] = {"session_id": sid, "display_name": disp, "file": f"sessions/{fn}", "msg_count": 0, "me_count": 0, "voice_count": 0}
                fh, _ = handles[sid]
                fh.write(json.dumps({
                    "t": datetime.fromtimestamp(ct, tz=CN).strftime("%Y-%m-%d %H:%M:%S") if ct else "",
                    "ts": ct,
                    "me": bool(is_send),
                    "s": "我" if is_send else disp,
                    "type": mtype,
                    "c": content,
                }, ensure_ascii=False, separators=(",", ":")) + "\n")
                st = stats[sid]
                st["msg_count"] += 1
                st["me_count"] += is_send
                if mtype == 34:
                    st["voice_count"] += 1
                    total_voices += 1
                total_msgs += 1
                total_me += is_send
        finally:
            for fh, _ in handles.values():
                fh.close()

        index = {
            "format": "xb_sqlite",
            "source_db": str(db_file),
            "key_method": method,
            "sessions": len(stats),
            "messages": total_msgs,
            "me_messages": total_me,
            "voices": total_voices,
            "items": sorted(stats.values(), key=lambda x: x["msg_count"], reverse=True),
        }
        (target_root / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
        return {"ok": True, "format": "xb_sqlite", "out_dir": str(target_root), "key_method": method, "sessions": len(stats), "messages": total_msgs, "me_messages": total_me, "voices": total_voices}
    finally:
        conn.close()


def _decrypt_rmfh_bytes(raw: bytes, key_bytes: bytes) -> tuple[bytes, bool]:
    """Decrypt a single RMFH(128B) + ciphertext + RMFT(128B) AES-GCM container."""
    from Crypto.Cipher import AES  # type: ignore

    if len(raw) < 256 or raw[:4] != b"RMFH" or raw[-128:-124] != b"RMFT":
        raise ValueError("Not a valid RMFH/RMFT container")
    rmfh = raw[:128]
    rmft = raw[-128:]
    ciphertext = raw[128:-128]
    nonce = rmfh[19:31]
    tag = rmft[10:26]
    cipher = AES.new(key_bytes, AES.MODE_GCM, nonce=nonce)
    try:
        return cipher.decrypt_and_verify(ciphertext, tag), True
    except ValueError:
        cipher2 = AES.new(key_bytes, AES.MODE_GCM, nonce=nonce)
        return cipher2.decrypt(ciphertext), False


def _extract_utf8_strings(blob: bytes) -> list[str]:
    """Best-effort UTF-8 readable string extraction from decrypted protobuf ChatPackage payloads."""
    text = blob.decode("utf-8", errors="ignore")
    return [m.group(0).strip() for m in _UTF8_RUN_RE.finditer(text) if len(m.group(0).strip()) >= 2]


def restore_rmfh_backup(
    path_str: str,
    out_dir: Path | None = None,
    *,
    key_hex: str = "",
    after_ts: int = 0,
    max_packages: int = 0,
) -> dict[str, Any]:
    """Scan WeChat 4.x RMFH/RMFT backup and decrypt ChatPackage / Media/*.tar.enc if key_hex is provided."""
    scan = scan_backup(path_str, after_ts=after_ts)
    if not scan.get("ok"):
        return scan
    clean_hex = re.sub(r"\s+", "", key_hex or "")
    if not clean_hex:
        return {
            "ok": False,
            "status": "key_required",
            "format": "rmfh_xwechat",
            "scan": scan,
            "error": (
                "未提供 RMFH/AES-GCM 备份会话密钥。微信 4.x 备份密钥由手机端协商保护，无法离线免密钥直接还原；"
                "请在微信客户端「迁移与备份 → 恢复聊天记录」恢复至桌面端，再使用已缓存 SQLCipher 主密钥增量解密。"
            ),
        }
    if len(clean_hex) not in (32, 64) or not _HEX_RE.match(clean_hex):
        return {"ok": False, "error": "key_hex 必须是 32 位(AES-128)或 64 位(AES-256)十六进制字符串"}

    try:
        from Crypto.Cipher import AES  # noqa: F401
    except Exception:
        return {"ok": False, "error": "需要安装 pycryptodome 才能执行 AES-GCM 解密（pip install pycryptodome）"}

    key_bytes = bytes.fromhex(clean_hex)
    src = Path(path_str).expanduser()
    target_root = (out_dir or (config.default_config_dir() / "restored_rmfh")).expanduser()
    pkg_out = target_root / "packages"
    media_out = target_root / "media"
    pkg_out.mkdir(parents=True, exist_ok=True)
    media_out.mkdir(parents=True, exist_ok=True)

    candidates = [
        f for f in sorted(src.rglob("*"))
        if f.is_file() and not f.name.startswith("._") and f.parent.name in ("ChatPackage", "Media")
    ]
    dec_ok = 0
    tag_verified = 0
    extracted_media = 0
    failed = 0
    for f in candidates:
        if f.parent.name == "ChatPackage":
            m = _PKG_RE.match(f.name)
            if m and after_ts > 0:
                t1 = int(m.group(2))
                if (t1 / 1000.0 if t1 > 10_000_000_000 else float(t1)) <= after_ts:
                    continue
        if max_packages > 0 and dec_ok >= max_packages:
            break
        try:
            raw = f.read_bytes()
            plain, verified = _decrypt_rmfh_bytes(raw, key_bytes)
            dec_ok += 1
            if verified:
                tag_verified += 1
            if f.parent.name == "ChatPackage":
                strings = _extract_utf8_strings(plain)
                (pkg_out / f"{f.name}.json").write_text(
                    json.dumps({"file": f.name, "verified": verified, "bytes": len(plain), "strings": strings[:5000]}, ensure_ascii=False, indent=2),
                    encoding="utf-8",
                )
            elif f.name.endswith(".tar.enc"):
                root_res = media_out.resolve()
                with tarfile.open(fileobj=io.BytesIO(plain), mode="r:*") as tf:
                    for member in tf.getmembers():
                        if not member.isfile():
                            continue
                        dest = (media_out / Path(member.name).name).resolve()
                        if dest.parent == root_res:
                            ef = tf.extractfile(member)
                            if ef is not None:
                                dest.write_bytes(ef.read())
                                extracted_media += 1
        except Exception:
            failed += 1

    return {
        "ok": dec_ok > 0 and tag_verified > 0,
        "format": "rmfh_xwechat",
        "out_dir": str(target_root),
        "decrypted_containers": dec_ok,
        "gcm_tag_verified": tag_verified,
        "extracted_media": extracted_media,
        "failed": failed,
    }
