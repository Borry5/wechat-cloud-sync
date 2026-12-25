"""QQ NT 9.x local database probe, export importer, and unified message reader.

Leverages `chatlog-keeper` (already supports `--source qq`) for live decryption on
supported platforms (Windows passive/active; Linux GDB) and imports any existing
QQ JSON export (`chatlog-keeper qq`, `qq-chat-exporter`, `qqnt-export-macos`, or
normalized JSONL) straight into `<AppData>/decrypted/qq/<account>/`.
"""

from __future__ import annotations

import json
import os
import re
import subprocess
import sys
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any, Callable, Iterator

import config
import media_archive

CN = timezone(timedelta(hours=8))


def default_qq_data_root() -> str:
    if sys.platform == "darwin":
        return str(Path.home() / "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ")
    if os.name == "nt":
        return str(Path.home() / "Documents/Tencent Files")
    return str(Path.home() / ".config/QQ")


def find_qq_decrypted_dirs(cfg: dict[str, Any]) -> list[Path]:
    root = config.default_qq_decrypted_root()
    if not root.is_dir():
        return []
    out: list[Path] = []
    for child in sorted(root.iterdir()):
        if child.is_dir() and not child.name.startswith("._"):
            if (child / "messages.jsonl").is_file() or (child / "sessions").is_dir() or (child / "index.json").is_file():
                out.append(child)
    return out


def _find_qq_dbs(data_root: Path) -> list[Path]:
    if not data_root.is_dir():
        return []
    hits: list[Path] = []
    try:
        for p in sorted(data_root.rglob("*")):
            if p.name.startswith("._") or not p.is_file():
                continue
            if p.name in ("nt_msg.db", "group_info.db", "profile_info.db"):
                hits.append(p)
            elif len(p.name) == 32 and re.match(r"^[0-9A-Fa-f]{32}$", p.name):
                try:
                    if p.stat().st_size >= 4096 and p.read_bytes()[:16] == b"SQLite header 3\x00":
                        hits.append(p)
                except OSError:
                    continue
            if len(hits) >= 40:
                break
    except PermissionError:
        return []
    return hits


def probe_qq(cfg: dict[str, Any]) -> dict[str, Any]:
    local = cfg.get("local") or {}
    exp_home = Path(str(local.get("export_home") or "")).expanduser()
    ck_dir = exp_home / "chatlog-keeper"
    qq_root_s = str(local.get("qq_data_root") or default_qq_data_root()).strip()
    qq_root = Path(qq_root_s).expanduser()
    dbs = _find_qq_dbs(qq_root) if qq_root.is_dir() else []
    dec_dirs = find_qq_decrypted_dirs(cfg)
    qq_app_installed = (
        Path("/Applications/QQ.app").exists()
        if sys.platform == "darwin"
        else bool(dbs)
    )
    return {
        "ok": True,
        "platform": sys.platform,
        "qq_app_detected": qq_app_installed,
        "chatlog_keeper_available": (ck_dir / "chatlog_keeper" / "cli.py").is_file(),
        "qq_data_root": str(qq_root),
        "qq_db_candidates": [str(p) for p in dbs[:10]],
        "qq_db_count": len(dbs),
        "decrypted_accounts": [d.name for d in dec_dirs],
        "decrypted_root": str(config.default_qq_decrypted_root()),
        "note": (
            "Windows/Linux 可直接通过 chatlog-keeper 提取 QQ NT 密钥并解密；"
            "macOS 因 QQ 启用 Hardened Runtime，支持导入 qqnt-export-macos / chatlog-keeper / qq-chat-exporter 导出的 JSON 文件后统一同步至 MCP。"
        ),
    }


def _parse_ts(val: Any) -> int:
    if isinstance(val, (int, float)):
        v = int(val)
        return v // 1000 if v > 10_000_000_000 else v
    s = str(val or "").strip()
    if not s:
        return 0
    if re.match(r"^\d{10,13}$", s):
        v = int(s)
        return v // 1000 if v > 10_000_000_000 else v
    for fmt in ("%Y-%m-%d %H:%M:%S", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M", "%Y/%m/%d %H:%M:%S"):
        try:
            return int(datetime.strptime(s[:19], fmt).replace(tzinfo=CN).timestamp())
        except ValueError:
            continue
    try:
        return int(datetime.fromisoformat(s.replace("Z", "+00:00")).timestamp())
    except ValueError:
        return 0


def _safe_name(s: str) -> str:
    return re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (s or "").strip())[:60] or "qq_chat"


def import_qq_export(
    src_path: str | Path,
    *,
    account_name: str = "default",
    out_root: Path | None = None,
) -> dict[str, Any]:
    """Normalize QQ JSON / JSONL exports into `<AppData>/decrypted/qq/<account>/`."""
    p = Path(src_path).expanduser()
    if not p.exists():
        return {"ok": False, "error": f"路径不存在: {p}"}
    files = [p] if p.is_file() else sorted(
        f for f in p.rglob("*") if f.is_file() and not f.name.startswith("._") and f.suffix.lower() in (".json", ".jsonl")
    )
    if not files:
        return {"ok": False, "error": "未找到可导入的 QQ JSON/JSONL 导出文件"}

    acc = re.sub(r"[^A-Za-z0-9_.-]+", "_", account_name.strip()) or "default"
    dest = (out_root or (config.default_qq_decrypted_root() / acc)).expanduser()
    sess_dir = dest / "sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)

    handles: dict[str, Any] = {}
    stats: dict[str, dict[str, Any]] = {}
    total_msgs = 0
    total_me = 0
    total_vt = 0

    def _emit_row(raw_sid: str, disp: str, is_group: bool, ts: int, is_send: int, sender: str, content: str, mtype: int, vt: str, uid: str) -> None:
        nonlocal total_msgs, total_me, total_vt
        sid = raw_sid if raw_sid.startswith("qq:") else f"qq:{raw_sid}"
        kind = "群聊" if is_group else "私聊"
        if sid not in handles:
            tag = re.sub(r"[^A-Za-z0-9_@-]+", "_", raw_sid)[:24]
            fn = f"{kind}_{_safe_name(disp)}__{tag}.jsonl"
            handles[sid] = open(sess_dir / fn, "w", encoding="utf-8")
            stats[sid] = {
                "session_id": sid, "display_name": disp, "kind": kind, "file": f"sessions/{fn}",
                "msg_count": 0, "me_count": 0, "voice_transcripts": 0, "first_ts": ts, "last_ts": ts,
            }
        fh = handles[sid]
        rec = {
            "t": datetime.fromtimestamp(ts, tz=CN).strftime("%Y-%m-%d %H:%M:%S") if ts else "",
            "ts": ts,
            "me": bool(is_send),
            "s": "我" if is_send else sender,
            "uid": uid,
            "type": mtype,
            "c": content,
        }
        if vt:
            rec["vt"] = vt
            total_vt += 1
        fh.write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        st = stats[sid]
        st["msg_count"] += 1
        st["me_count"] += is_send
        if vt:
            st["voice_transcripts"] += 1
        if ts and (st["first_ts"] == 0 or ts < st["first_ts"]):
            st["first_ts"] = ts
        if ts > st["last_ts"]:
            st["last_ts"] = ts
        total_msgs += 1
        total_me += is_send

    def _handle_obj(obj: dict[str, Any], fallback_sid: str) -> None:
        # Format A: chatlog-keeper / qq-chat-exporter `{chat/session/conversation, messages: [...]}`
        if isinstance(obj.get("messages"), list):
            meta = obj.get("conversation") or obj.get("session") or obj.get("chat") or {}
            raw_sid = str(meta.get("id") or meta.get("uid") or meta.get("uin") or obj.get("chat_uid") or fallback_sid)
            disp = str(meta.get("name") or meta.get("chat_name") or obj.get("chat_name") or raw_sid)
            ctype = str(meta.get("type") or obj.get("conversation_type") or "")
            is_grp = bool(meta.get("is_group") or ctype in ("group", "群聊"))
            for idx, m in enumerate(obj["messages"]):
                if not isinstance(m, dict):
                    continue
                ts = _parse_ts(m.get("timestamp") or m.get("create_time") or m.get("time") or m.get("msgTime"))
                is_send = int(bool(m.get("is_send") or m.get("isSend") or m.get("is_me") or m.get("sender") == "我"))
                sender = str(m.get("sender_name") or m.get("senderName") or m.get("sender") or disp)
                content = str(m.get("content") or m.get("text") or "")
                mtype = int(m.get("msg_type") or m.get("type") or 1) if str(m.get("msg_type") or m.get("type") or "1").isdigit() else 1
                vt = str(m.get("voice_transcript") or m.get("transcript") or "")
                uid = str(m.get("msg_uid") or m.get("msgId") or m.get("id") or f"q:{raw_sid}:{ts}:{idx}")
                _emit_row(raw_sid, disp, is_grp, ts, is_send, sender, content, mtype, vt, uid)
            return

        # Format B: single message row (JSONL or array item)
        raw_sid = str(obj.get("chat_uid") or obj.get("session_id") or obj.get("conversation_id") or fallback_sid)
        disp = str(obj.get("chat_name") or obj.get("display_name") or raw_sid)
        is_grp = bool(obj.get("is_group_chat") or obj.get("conversation_type") in ("group", "群聊") or obj.get("kind") == "群聊")
        ts = _parse_ts(obj.get("ts") or obj.get("timestamp") or obj.get("create_time") or obj.get("t"))
        is_send = int(bool(obj.get("me") or obj.get("is_send") or obj.get("isSend") or obj.get("s") == "我" or obj.get("sender_name") == "我"))
        sender = str(obj.get("s") or obj.get("sender_name") or obj.get("sender") or disp)
        content = str(obj.get("c") or obj.get("content") or obj.get("text") or "")
        mtype = int(obj.get("type") or obj.get("msg_type") or 1) if str(obj.get("type") or obj.get("msg_type") or "1").isdigit() else 1
        vt = str(obj.get("vt") or obj.get("voice_transcript") or "")
        uid = str(obj.get("uid") or obj.get("msg_uid") or f"q:{raw_sid}:{ts}:{total_msgs}")
        _emit_row(raw_sid, disp, is_grp, ts, is_send, sender, content, mtype, vt, uid)

    try:
        for fp in files:
            if fp.name == "index.json":
                continue
            if fp.suffix.lower() == ".jsonl":
                with open(fp, "r", encoding="utf-8", errors="ignore") as rf:
                    for ln in rf:
                        if ln.strip():
                            try:
                                obj = json.loads(ln)
                                if isinstance(obj, dict):
                                    _handle_obj(obj, fp.stem)
                            except json.JSONDecodeError:
                                continue
            else:
                try:
                    data = json.loads(fp.read_text(encoding="utf-8", errors="ignore"))
                except json.JSONDecodeError:
                    continue
                if isinstance(data, dict):
                    _handle_obj(data, fp.stem)
                elif isinstance(data, list):
                    for item in data:
                        if isinstance(item, dict):
                            _handle_obj(item, fp.stem)
    finally:
        for fh in handles.values():
            fh.close()

    index = {
        "source": "qq",
        "account": acc,
        "sessions": len(stats),
        "messages": total_msgs,
        "me_messages": total_me,
        "voice_transcripts": total_vt,
        "items": sorted(stats.values(), key=lambda x: x["msg_count"], reverse=True),
    }
    (dest / "index.json").write_text(json.dumps(index, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    return {"ok": total_msgs > 0, "source": "qq", "out_dir": str(dest), "sessions": len(stats), "messages": total_msgs, "me_messages": total_me, "voice_transcripts": total_vt}


def run_qq_decrypt(
    cfg: dict[str, Any],
    *,
    full: bool = False,
    days: int = 3650,
    media_opts: dict[str, Any] | None = None,
    log_cb: Callable[[str], None] | None = None,
    cancel_event: Any | None = None,
) -> dict[str, Any]:
    """Decrypt local QQ NT history via `chatlog-keeper` into `<AppData>/decrypted/qq/`."""
    local = cfg.get("local") or {}
    exp_home = Path(str(local.get("export_home") or "")).expanduser()
    ck_dir = exp_home / "chatlog-keeper"
    if not (ck_dir / "chatlog_keeper" / "cli.py").is_file():
        return {"ok": False, "error": "未找到 chatlog-keeper（请确认 export_home 或改用「导入 QQ 导出 JSON」）"}

    out_dir = config.default_qq_decrypted_root() / "default"
    raw_out = out_dir / "_raw_export"
    raw_out.mkdir(parents=True, exist_ok=True)

    env = os.environ.copy()
    env["PYTHONPATH"] = str(ck_dir)
    env["PYTHONUNBUFFERED"] = "1"
    cmd = [sys.executable, "-m", "chatlog_keeper.cli", "qq", "--days", str(days if full else min(days, 365)), "--out", str(raw_out)]
    if log_cb:
        log_cb(f"调用 chatlog-keeper 解密 QQ NT：{' '.join(cmd)}")
    proc = subprocess.run(cmd, env=env, capture_output=True, text=True, timeout=600)
    if proc.returncode != 0:
        err = (proc.stderr or proc.stdout or "")[-600:]
        return {
            "ok": False,
            "error": err or "QQ 解密失败",
            "hint": "macOS QQ 启用 Hardened Runtime，建议先用 qqnt-export-macos 或导出 JSON 后点击「导入 QQ 导出 JSON」。",
        }
    imp = import_qq_export(raw_out, account_name="default", out_root=out_dir)
    if media_opts and media_opts.get("enabled"):
        qq_root = Path(str(local.get("qq_data_root") or default_qq_data_root())).expanduser()
        imp["media"] = media_archive.extract_media_files([qq_root, raw_out], out_dir / "media", media_opts, full=full, log_cb=log_cb, cancel_event=cancel_event)
    return imp


def iter_qq_messages(
    cfg: dict[str, Any],
    *,
    cursors: dict[str, int] | None = None,
    date_from_ts: int = 0,
    include_vt: bool = True,
) -> Iterator[tuple[dict[str, str], dict[str, Any]]]:
    """Yield `(session_meta, message_dict)` in the exact same schema as `wechat_local.iter_messages`."""
    cur_map = cursors or {}
    for dec_dir in find_qq_decrypted_dirs(cfg):
        idx_p = dec_dir / "index.json"
        if not idx_p.is_file():
            continue
        try:
            index = json.loads(idx_p.read_text(encoding="utf-8"))
        except Exception:
            continue
        for item in index.get("items") or []:
            sid = str(item.get("session_id") or "")
            if not sid:
                continue
            disp = str(item.get("display_name") or sid)
            kind = str(item.get("kind") or "私聊")
            sf = dec_dir / str(item.get("file") or "")
            if not sf.is_file():
                continue
            min_ts = max(date_from_ts, int(cur_map.get(sid, 0)))
            cmeta = {"username": sid, "display": f"[QQ] {disp}" if not disp.startswith("[QQ]") else disp, "remark": disp, "nick": "", "alias": "", "kind": kind}
            with open(sf, "r", encoding="utf-8", errors="ignore") as rf:
                for line_idx, ln in enumerate(rf):
                    if not ln.strip():
                        continue
                    try:
                        rec = json.loads(ln)
                    except json.JSONDecodeError:
                        continue
                    ct = int(rec.get("ts") or 0)
                    if min_ts > 0 and ct < min_ts:
                        continue
                    is_send = 1 if rec.get("me") else 0
                    sender_name = "我" if is_send else str(rec.get("s") or disp)
                    mtype = int(rec.get("type") or 1)
                    vt = str(rec.get("vt") or "") if include_vt else ""
                    uid = str(rec.get("uid") or f"q:{sid}:{ct}:{line_idx}")
                    yield cmeta, {
                        "session_id": sid,
                        "msg_uid": uid,
                        "local_id": line_idx,
                        "server_id": 0,
                        "create_time": ct,
                        "is_send": is_send,
                        "sender_id": "me" if is_send else sid,
                        "sender_name": sender_name,
                        "local_type": mtype,
                        "type_name": "语音消息" if mtype == 34 else ("图片消息" if mtype == 3 else "文本消息"),
                        "content": str(rec.get("c") or ""),
                        "voice_transcript": vt,
                        "voice_source": "qq_import" if vt else "",
                        "voice_duration_sec": None,
                    }
