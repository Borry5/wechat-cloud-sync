"""Anti-ban, offline-first WeChat 4.x local database reader & decryptor bridge.

Safety guarantees:
- Normal sync NEVER injects, hooks, patches, or automates the live WeChat client.
- Reads ONLY from decrypted local SQLite databases (optionally copied to a temp snapshot first).
- Ignores macOS exFAT AppleDouble `._*.db` files.
- Supports WeChat 4.x zstd-compressed message_content and packed_info_data protobuf field 5 -> 2 voice transcripts.
- Explicit user-triggered key extraction/decryption delegates to the `wechat-chat-export` skill
  (`chatlog-keeper` + `SIWX` + macOS unsandboxed copy) or a user-provided decryptor command.
"""

from __future__ import annotations

import glob
import hashlib
import html as html_lib
import json
import os
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import xml.etree.ElementTree as ET
from pathlib import Path
from typing import Any

TYPE_NAMES = {
    1: "文本消息",
    3: "图片消息",
    34: "语音消息",
    42: "名片消息",
    43: "视频消息",
    47: "动画表情",
    48: "位置消息",
    49: "链接/文件",
    50: "通话消息",
    10000: "系统消息",
    10002: "撤回/拍一拍",
}


def find_decrypted_dir(cfg: dict[str, Any]) -> Path | None:
    local = cfg.get("local") or {}
    explicit = str(local.get("decrypted_dir") or "").strip()
    if explicit:
        p = Path(explicit).expanduser()
        if (p / "message").is_dir():
            return p
    exp_home = Path(str(local.get("export_home") or "")).expanduser()
    dec_root = exp_home / "decrypted"
    if dec_root.is_dir():
        account_name = str(local.get("account_name") or "").strip()
        if account_name and (dec_root / account_name / "message").is_dir():
            return dec_root / account_name
        for child in sorted(dec_root.iterdir()):
            if child.is_dir() and not child.name.startswith("._") and (child / "message").is_dir():
                return child
    return None


def detect_my_wxid(dec_dir: Path) -> str:
    """Infer owner wxid from account directory name validated against Name2Id."""
    name = dec_dir.name
    for db_p in sorted((dec_dir / "message").glob("message_*.db")):
        if db_p.name.startswith("._"):
            continue
        conn = _open_ro(db_p)
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(Name2Id)")]
            col = "user_name" if "user_name" in cols else ("name" if "name" in cols else "")
            if not col:
                continue
            for (u,) in conn.execute(f"SELECT {col} FROM Name2Id"):
                if u and (name == u or name.startswith(u + "_")):
                    return str(u)
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    # Fallback strip trailing _XXXX suffix
    return re.sub(r"_[0-9a-zA-Z]{4}$", "", name)


def _open_ro(path: Path) -> sqlite3.Connection:
    uri = f"file:{path.as_posix()}?mode=ro"
    try:
        conn = sqlite3.connect(uri, uri=True, timeout=10.0)
    except sqlite3.Error:
        conn = sqlite3.connect(str(path), timeout=10.0)
    conn.row_factory = sqlite3.Row
    return conn


def snapshot_db_dir(dec_dir: Path) -> tuple[Path, tempfile.TemporaryDirectory[str]]:
    """Copy SQLite DB files (plus WAL/SHM) into a read-only temp snapshot to avoid lock contention."""
    td = tempfile.TemporaryDirectory(prefix="wx_sync_snap_")
    snap = Path(td.name)
    for sub in ("contact", "session", "message"):
        src_sub = dec_dir / sub
        if not src_sub.is_dir():
            continue
        dst_sub = snap / sub
        dst_sub.mkdir(parents=True, exist_ok=True)
        for fp in src_sub.iterdir():
            if not fp.is_file() or fp.name.startswith("._"):
                continue
            if fp.name.endswith((".db", ".db-wal", ".db-shm")):
                if sub == "message" and not (
                    fp.name.startswith("message_") or fp.name.startswith("biz_message_") or fp.name.startswith("media_")
                ):
                    continue
                shutil.copy2(fp, dst_sub / fp.name)
    return snap, td


def kind_of_username(u: str) -> str:
    if u.endswith("@chatroom"):
        return "群聊"
    if u.startswith("gh_"):
        return "公众号"
    if u in ("filehelper", "brandsessionholder", "@placeholder_foldgroup", "medianote", "floatbottle", "notifymessage"):
        return "系统"
    return "私聊"


def load_contacts(dec_dir: Path) -> dict[str, dict[str, str]]:
    out: dict[str, dict[str, str]] = {}
    cdb = dec_dir / "contact" / "contact.db"
    if not cdb.is_file():
        return out
    conn = _open_ro(cdb)
    try:
        for row in conn.execute("SELECT username, remark, nick_name, alias FROM contact"):
            u = str(row[0] or "").strip()
            if not u:
                continue
            rem = str(row[1] or "").strip()
            nick = str(row[2] or "").strip()
            alias = str(row[3] or "").strip()
            out[u] = {
                "username": u,
                "display": rem or nick or alias or u,
                "remark": rem,
                "nick": nick,
                "alias": alias,
                "kind": kind_of_username(u),
            }
    except sqlite3.Error:
        pass
    finally:
        conn.close()
    return out


def _decompress_maybe(val: Any) -> str:
    if val is None:
        return ""
    if isinstance(val, str):
        return val
    raw = bytes(val)
    if raw[:4] == b"\x28\xb5\x2f\xfd":
        try:
            import zstandard as zstd  # type: ignore

            return zstd.ZstdDecompressor().decompress(raw).decode("utf-8", "ignore")
        except Exception:
            pass
    return raw.decode("utf-8", "ignore")


def parse_packed_voicetrans(blob: bytes | None) -> str:
    """Parse WeChat 4.x packed_info_data protobuf field 5 -> subfield 2 (UTF-8 built-in voice transcript)."""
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


def _extract_voicetrans_xml(raw: str) -> str:
    if not raw:
        return ""
    m = re.search(r"<voicetrans[^>]*>(.*?)</voicetrans>", raw, re.S | re.I)
    if m:
        val = re.sub(r"<!\[CDATA\[(.*?)\]\]>", r"\1", m.group(1), flags=re.S).strip()
        if val:
            return html_lib.unescape(val)
    m2 = re.search(r'<voicemsg\b[^>]*\bvoicetrans="([^"]*)"', raw, re.S | re.I)
    if m2 and m2.group(1).strip():
        return html_lib.unescape(m2.group(1).strip())
    return ""


def _parse_voice_duration(raw: str) -> float | None:
    if not raw:
        return None
    m = re.search(r'voicelength="(\d+)"', raw)
    if m:
        ms = int(m.group(1))
        if ms > 0:
            return round(ms / 1000.0, 2)
    return None


def _summarize_appmsg(raw: str) -> str:
    if not raw:
        return "[链接/文件]"
    try:
        root = ET.fromstring(raw.split(":\n", 1)[-1] if ":\n" in raw[:80] and "<" in raw else raw)
        title = (root.findtext(".//appmsg/title") or root.findtext(".//title") or "").strip()
        if title:
            return title[:500]
    except Exception:
        pass
    m = re.search(r"<title>(?:<!\[CDATA\[)?(.*?)(?:\]\]>)?</title>", raw, re.S)
    if m and m.group(1).strip():
        return html_lib.unescape(m.group(1).strip())[:500]
    return "[链接/文件]"


def format_message(base_type: int, raw_content: str, packed: bytes | None, is_group: bool, include_vt: bool) -> tuple[str, str, str, float | None]:
    """Return (display_content, voice_transcript, voice_source, voice_duration_sec)."""
    text = raw_content
    if is_group and base_type in (1, 34, 49) and ":\n" in text[:80]:
        prefix, rest = text.split(":\n", 1)
        if re.match(r"^[A-Za-z0-9_@.-]+$", prefix.strip()):
            text = rest

    if base_type == 1:
        return text, "", "", None
    if base_type == 34:
        dur = _parse_voice_duration(text)
        vt = ""
        src = ""
        if include_vt:
            vt = _extract_voicetrans_xml(text)
            if vt:
                src = "wechat_xml"
            else:
                vt = parse_packed_voicetrans(packed)
                if vt:
                    src = "wechat_packed"
        return "[语音]", vt, src, dur
    if base_type == 3:
        return "[图片]", "", "", None
    if base_type == 43:
        return "[视频]", "", "", None
    if base_type == 47:
        return "[动画表情]", "", "", None
    if base_type == 48:
        m = re.search(r'label="([^"]*)"', text)
        return f"[位置] {m.group(1)}" if m else "[位置]", "", "", None
    if base_type == 49:
        return _summarize_appmsg(text), "", "", None
    if base_type == 50:
        return "[通话]", "", "", None
    if base_type in (10000, 10002):
        clean = re.sub(r"<[^>]+>", "", text).strip()
        return clean or "[系统消息]", "", "", None
    return TYPE_NAMES.get(base_type, f"[类型{base_type}]"), "", "", None


def load_whisper_cache(export_home: Path) -> dict[tuple[str, int, int], str]:
    """Scan existing exports/*/ai_ready/whisper_cache.jsonl if available."""
    out: dict[tuple[str, int, int], str] = {}
    exp_dir = export_home / "exports"
    if not exp_dir.is_dir():
        return out
    for cache_f in exp_dir.rglob("whisper_cache.jsonl"):
        if cache_f.name.startswith("._"):
            continue
        # Match sibling *.json export to map mediaFile -> (wxid, createTime, localId)
        parent_exp = cache_f.parent.parent
        json_files = [p for p in parent_exp.glob("*.json") if p.name != "manifest.json" and not p.name.startswith("._")]
        if not json_files:
            continue
        try:
            cache_map: dict[str, str] = {}
            for ln in cache_f.read_text(encoding="utf-8", errors="ignore").splitlines():
                if ln.strip():
                    obj = json.loads(ln)
                    if obj.get("mediaFile") and obj.get("text"):
                        cache_map[str(obj["mediaFile"])] = str(obj["text"]).strip()
            if not cache_map:
                continue
            exp_data = json.loads(json_files[0].read_text(encoding="utf-8", errors="ignore"))
            wxid = str((exp_data.get("session") or {}).get("wxid") or "")
            for msg in exp_data.get("messages") or []:
                mf = str(msg.get("mediaFile") or "")
                if mf in cache_map:
                    out[(wxid, int(msg.get("createTime") or 0), int(msg.get("localId") or 0))] = cache_map[mf]
        except Exception:
            continue
    return out


def iter_messages(
    dec_dir: Path,
    my_wxid: str,
    contacts: dict[str, dict[str, str]],
    *,
    allowed_sessions: set[str] | None = None,
    cursors: dict[str, int] | None = None,
    date_from_ts: int = 0,
    include_vt: bool = True,
    whisper_map: dict[tuple[str, int, int], str] | None = None,
):
    """Yield (session_meta, message_dict) incrementally for all matching sessions."""
    msg_dir = dec_dir / "message"
    if not msg_dir.is_dir():
        return
    dbs = sorted(
        p for p in msg_dir.glob("message_*.db")
        if not p.name.startswith("._") and re.match(r"^message_\d+\.db$", p.name)
    )
    if not dbs:
        return

    hash_to_user: dict[str, str] = {}
    for u in contacts:
        hash_to_user[hashlib.md5(u.encode("utf-8")).hexdigest()] = u

    for db_p in dbs:
        conn = _open_ro(db_p)
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(Name2Id)")]
            name_col = "user_name" if "user_name" in cols else ("name" if "name" in cols else "")
            if not name_col:
                continue
            n2id = dict(conn.execute(f"SELECT {name_col}, rowid FROM Name2Id"))
            id2name = {v: k for k, v in n2id.items() if k}
            for u in n2id:
                if u:
                    hash_to_user.setdefault(hashlib.md5(u.encode("utf-8")).hexdigest(), u)
            my_id = n2id.get(my_wxid)
            tabs = [
                r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'")
            ]
            for tbl in tabs:
                h = tbl[4:]
                u = hash_to_user.get(h)
                if not u or u == my_wxid:
                    continue
                if allowed_sessions is not None and u not in allowed_sessions:
                    continue
                cmeta = contacts.get(u, {
                    "username": u, "display": u, "remark": "", "nick": "", "alias": "", "kind": kind_of_username(u)
                })
                is_group = cmeta["kind"] == "群聊"
                min_ts = max(date_from_ts, int((cursors or {}).get(u, 0)))
                try:
                    tcols = {r[1] for r in conn.execute(f"PRAGMA table_info([{tbl}])")}
                    has_packed = "packed_info_data" in tcols
                    sel = (
                        f"SELECT local_id, server_id, local_type, real_sender_id, create_time, message_content"
                        + (", packed_info_data" if has_packed else "")
                        + f" FROM [{tbl}] WHERE create_time >= ? ORDER BY create_time ASC, local_id ASC"
                    )
                    cur = conn.execute(sel, (min_ts,))
                except sqlite3.Error:
                    continue

                for row in cur:
                    lid = int(row[0] or 0)
                    sid_srv = int(row[1] or 0)
                    lt_raw = int(row[2] or 1)
                    base_type = lt_raw & 0xFFFF
                    sender_num = int(row[3] or 0)
                    ct = int(row[4] or 0)
                    raw_txt = _decompress_maybe(row[5])
                    packed = bytes(row[6]) if (has_packed and row[6] is not None) else None
                    is_send = 1 if (my_id is not None and sender_num == my_id) else 0
                    sender_wxid = my_wxid if is_send else (id2name.get(sender_num, u) if is_group else u)
                    sender_name = "我" if is_send else contacts.get(sender_wxid, {}).get("display", sender_wxid)
                    content, vt, vsrc, vdur = format_message(base_type, raw_txt, packed, is_group, include_vt)
                    if base_type == 34 and not vt and whisper_map:
                        cached_vt = whisper_map.get((u, ct, lid), "")
                        if cached_vt:
                            vt = cached_vt
                            vsrc = "whisper_local"
                    msg_uid = f"srv:{sid_srv}" if sid_srv else f"loc:{lid}:{ct}:{is_send}"
                    yield cmeta, {
                        "session_id": u,
                        "msg_uid": msg_uid,
                        "local_id": lid,
                        "server_id": sid_srv,
                        "create_time": ct,
                        "is_send": is_send,
                        "sender_id": sender_wxid,
                        "sender_name": sender_name,
                        "local_type": base_type,
                        "type_name": TYPE_NAMES.get(base_type, f"类型{base_type}"),
                        "content": content,
                        "voice_transcript": vt,
                        "voice_source": vsrc,
                        "voice_duration_sec": vdur,
                    }
        finally:
            conn.close()


def run_decrypt_pipeline(cfg: dict[str, Any], *, allow_key_capture: bool = False) -> dict[str, Any]:
    """Optional explicit decryption trigger referencing the wechat-chat-export skill.

    Never called silently by background checks.
    """
    local = cfg.get("local") or {}
    custom_cmd = str(local.get("custom_decrypt_cmd") or "").strip()
    if custom_cmd:
        # User supplied an external decryptor (e.g. chatlog / PyWxDump / SIWX)
        proc = subprocess.run(custom_cmd, shell=True, capture_output=True, text=True, timeout=600)
        return {
            "ok": proc.returncode == 0,
            "method": "custom_cmd",
            "returncode": proc.returncode,
            "stdout": proc.stdout[-2000:],
            "stderr": proc.stderr[-2000:],
        }

    exp_home = Path(str(local.get("export_home") or "")).expanduser()
    skill_dir = Path(str(local.get("skill_dir") or Path.home() / ".gemini/config/skills/wechat-chat-export")).expanduser()
    bridge = exp_home / "bridge_export.py"
    if not bridge.is_file():
        bridge = skill_dir / "scripts" / "bridge_export.py"
    if not bridge.is_file():
        return {"ok": False, "error": f"未找到 bridge_export.py（请在高级设置确认 export_home 或 skill_dir）: {exp_home}"}

    venv_py = exp_home / (".venv/Scripts/python.exe" if os.name == "nt" else ".venv/bin/python")
    py_exe = str(venv_py) if venv_py.is_file() else sys.executable

    env = os.environ.copy()
    env["WECHAT_EXPORT_HOME"] = str(exp_home)
    data_root = str(local.get("wechat_data_root") or "").strip()
    account = str(local.get("account_name") or "").strip()

    if allow_key_capture:
        ck_dir = exp_home / "chatlog-keeper"
        if sys.platform == "darwin":
            mac_ext = exp_home / "extract_key_macos27.py"
            if not mac_ext.is_file():
                mac_ext = skill_dir / "scripts" / "extract_key_macos27.py"
            if mac_ext.is_file() and account:
                proc_k = subprocess.run([py_exe, str(mac_ext), "--account", account, "--timeout", "60"], env=env, capture_output=True, text=True, timeout=180)
                if proc_k.returncode != 0:
                    return {"ok": False, "method": "macos_capture", "stdout": proc_k.stdout[-1500:], "stderr": proc_k.stderr[-1500:]}
        elif ck_dir.is_dir():
            env_k = env.copy()
            env_k["PYTHONPATH"] = str(ck_dir)
            cmd = [py_exe, "-m", "chatlog_keeper.cli", "extract-key", "--source", "wechat", "--method", "auto" if os.name == "nt" else "active"]
            if data_root:
                cmd.extend(["--data-root", data_root])
            proc_k = subprocess.run(cmd, env=env_k, capture_output=True, text=True, timeout=180)
            if proc_k.returncode != 0:
                return {"ok": False, "method": "chatlog_keeper", "stdout": proc_k.stdout[-1500:], "stderr": proc_k.stderr[-1500:]}

    args = [py_exe, str(bridge), "--list-only"]
    if data_root:
        args.extend(["--data-root", data_root])
    if account:
        args.extend(["--account", account])
    key_hex = str(local.get("key_hex") or "").strip()
    key_file = str(local.get("key_file") or "").strip()
    if key_hex:
        args.extend(["--key-hex", key_hex])
    elif key_file:
        args.extend(["--key-file", key_file])
    proc = subprocess.run(args, env=env, capture_output=True, text=True, timeout=600)
    return {
        "ok": proc.returncode == 0,
        "method": "bridge_export",
        "returncode": proc.returncode,
        "stdout": proc.stdout[-2500:],
        "stderr": proc.stderr[-2000:],
    }
