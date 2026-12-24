"""Incremental sync engine: scope filtering, local redaction, pre-tokenization, dry-run & upload."""

from __future__ import annotations

import hashlib
import mimetypes
import platform
import re
import time
from collections import Counter, defaultdict
from datetime import datetime
from pathlib import Path
from typing import Any

import config
import redaction
import server_control
import wechat_local

try:
    import jieba  # type: ignore

    _HAS_JIEBA = True
except Exception:
    jieba = None
    _HAS_JIEBA = False

_WORD_SPLIT_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fa5]{2,}")


def tokenize(text: str) -> str:
    """Pre-tokenize text locally so the small-RAM ECS FTS5 index stays fast and lightweight."""
    if not text or len(text) < 2:
        return ""
    if _HAS_JIEBA and jieba is not None:
        words = [w.strip() for w in jieba.cut_for_search(text) if len(w.strip()) >= 2]
    else:
        words = []
        for m in _WORD_SPLIT_RE.finditer(text):
            tok = m.group(0)
            if len(tok) >= 2:
                words.append(tok)
                # Add bigrams for pure CJK spans when jieba is unavailable
                if "\u4e00" <= tok[0] <= "\u9fa5" and len(tok) > 2:
                    for i in range(len(tok) - 1):
                        words.append(tok[i : i + 2])
    # Deduplicate preserving order, cap length
    seen = set()
    uniq = []
    for w in words:
        lw = w.lower()
        if lw not in seen:
            seen.add(lw)
            uniq.append(lw)
        if len(uniq) >= 120:
            break
    return " ".join(uniq)


def _match_list(patterns: list[str], cmeta: dict[str, str]) -> bool:
    if not patterns:
        return False
    hay = f"{cmeta.get('username','')} {cmeta.get('display','')} {cmeta.get('remark','')} {cmeta.get('nick','')}".lower()
    for p in patterns:
        ps = str(p or "").strip().lower()
        if ps and ps in hay:
            return True
    return False


def filter_sessions(contacts: dict[str, dict[str, str]], dec_dir: Path, cfg: dict[str, Any]) -> set[str]:
    scope = cfg.get("scope") or {}
    inc_priv = bool(scope.get("include_private", True))
    inc_grp = bool(scope.get("include_groups", False))
    inc_off = bool(scope.get("include_official", False))
    inc_sys = bool(scope.get("include_system", False))
    wl = [str(x).strip() for x in (scope.get("whitelist") or []) if str(x).strip()]
    bl = [str(x).strip() for x in (scope.get("blacklist") or []) if str(x).strip()]

    # Discover all usernames present in message_N.db Name2Id as well
    all_c = dict(contacts)
    msg_dir = dec_dir / "message"
    if msg_dir.is_dir():
        for db_p in sorted(msg_dir.glob("message_*.db")):
            if db_p.name.startswith("._"):
                continue
            conn = wechat_local._open_ro(db_p)
            try:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(Name2Id)")]
                col = "user_name" if "user_name" in cols else ("name" if "name" in cols else "")
                if not col:
                    continue
                for (u,) in conn.execute(f"SELECT {col} FROM Name2Id"):
                    us = str(u or "").strip()
                    if us and us not in all_c:
                        all_c[us] = {
                            "username": us,
                            "display": us,
                            "remark": "",
                            "nick": "",
                            "alias": "",
                            "kind": wechat_local.kind_of_username(us),
                        }
            except Exception:
                pass
            finally:
                conn.close()

    allowed: set[str] = set()
    for u, meta in all_c.items():
        k = meta.get("kind", "私聊")
        if k == "私聊" and not inc_priv:
            continue
        if k == "群聊" and not inc_grp:
            continue
        if k == "公众号" and not inc_off:
            continue
        if k == "系统" and not inc_sys:
            continue
        if bl and _match_list(bl, meta):
            continue
        if wl and not _match_list(wl, meta):
            continue
        allowed.add(u)
    return allowed


def _get_pseudonym(st: dict[str, Any], wxid: str, kind: str) -> str:
    pmap = st.setdefault("pseudonyms", {})
    if wxid in pmap:
        return str(pmap[wxid])
    prefix = "G" if kind == "群聊" else "P"
    idx = sum(1 for v in pmap.values() if str(v).startswith(prefix)) + 1
    alias = f"{prefix}{idx:04d}"
    pmap[wxid] = alias
    return alias


def _date_floor_ts(date_str: str) -> int:
    s = (date_str or "").strip()
    if not s:
        return 0
    try:
        return int(datetime.strptime(s, "%Y-%m-%d").timestamp())
    except ValueError:
        return 0


def run_sync(cfg: dict[str, Any], *, dry_run: bool = True, full_rescan: bool = False, max_messages: int = 0) -> dict[str, Any]:
    """Run standard offline-safe pipeline: snapshot -> incremental extract -> redact -> tokenize -> (optional) upload."""
    t0 = time.time()
    dec_dir = wechat_local.find_decrypted_dir(cfg)
    if not dec_dir:
        return {"ok": False, "error": "未找到已解密的微信数据库目录（请先在「解密与提醒」或高级设置中配置 decrypted_dir / export_home）"}

    st = config.load_state()
    cursors = {} if full_rescan else dict(st.get("cursors") or {})
    local_cfg = cfg.get("local") or {}
    srv_cfg = cfg.get("server") or {}
    scope_cfg = cfg.get("scope") or {}
    red_pol = redaction.normalize_policy(cfg.get("redaction"))
    use_pseudo = bool(red_pol.get("enabled") and red_pol.get("pseudonymize_contacts"))
    include_vt = bool(scope_cfg.get("include_voice_transcripts", True))
    date_floor = _date_floor_ts(str(scope_cfg.get("date_from") or ""))
    batch_size = max(50, min(int(srv_cfg.get("batch_size") or 300), 500))
    throttle_sec = max(0.0, int(srv_cfg.get("throttle_ms") or 0) / 1000.0)
    enforce_srv = bool(srv_cfg.get("enforce_server_redaction", True))
    source_host = platform.node()[:64]

    client = None if dry_run else server_control.ServerClient(cfg)
    exp_home = Path(str(local_cfg.get("export_home") or "")).expanduser()
    whisper_map = wechat_local.load_whisper_cache(exp_home) if include_vt else {}

    snap_ctx = None
    read_dir = dec_dir
    if bool(local_cfg.get("snapshot_before_read", True)):
        read_dir, snap_ctx = wechat_local.snapshot_db_dir(dec_dir)

    total_scanned = 0
    total_inserted = 0
    total_updated = 0
    total_skipped = 0
    total_vt = 0
    red_hit_totals: Counter[str] = Counter()
    samples: list[dict[str, str]] = []
    session_counts: Counter[str] = Counter()
    session_max_ts: dict[str, int] = dict(cursors)
    buffers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    session_metas: dict[str, dict[str, Any]] = {}
    errors: list[str] = []

    def _flush(sid_key: str) -> None:
        nonlocal total_inserted, total_updated, total_skipped
        buf = buffers.get(sid_key)
        if not buf or dry_run or client is None:
            if buf:
                buf.clear()
            return
        try:
            res = client.upload_batch(session_metas[sid_key], buf, enforce_srv, source_host)
            total_inserted += int(res.get("inserted") or 0)
            total_updated += int(res.get("updated") or 0)
            total_skipped += int(res.get("skipped") or 0)
        except Exception as exc:
            errors.append(f"{sid_key}: {exc}")
        finally:
            buf.clear()
        if throttle_sec > 0:
            time.sleep(throttle_sec)

    try:
        my_wxid = wechat_local.detect_my_wxid(read_dir)
        contacts = wechat_local.load_contacts(read_dir)
        allowed = filter_sessions(contacts, read_dir, cfg)

        for cmeta, msg in wechat_local.iter_messages(
            read_dir,
            my_wxid,
            contacts,
            allowed_sessions=allowed,
            cursors=cursors,
            date_from_ts=date_floor,
            include_vt=include_vt,
            whisper_map=whisper_map,
        ):
            raw_wxid = str(cmeta["username"])
            kind = str(cmeta.get("kind") or "私聊")
            if use_pseudo:
                pub_sid = _get_pseudonym(st, raw_wxid, kind)
                pub_disp = pub_sid
                pub_remark = ""
                pub_nick = ""
                sender_name = "我" if msg["is_send"] else (pub_sid if kind != "群聊" else _get_pseudonym(st, msg["sender_id"], "私聊"))
                sender_id = "me" if msg["is_send"] else sender_name
            else:
                pub_sid = raw_wxid
                pub_disp = str(cmeta.get("display") or raw_wxid)
                pub_remark = str(cmeta.get("remark") or "")
                pub_nick = str(cmeta.get("nick") or "")
                sender_name = str(msg["sender_name"])
                sender_id = str(msg["sender_id"])

            if pub_sid not in session_metas:
                session_metas[pub_sid] = {
                    "session_id": pub_sid,
                    "display_name": pub_disp,
                    "kind": kind,
                    "remark": pub_remark,
                    "nick": pub_nick,
                    "is_pseudonym": use_pseudo,
                }

            orig_content = msg["content"]
            orig_vt = msg["voice_transcript"]
            clean_c, h1 = redaction.redact_text(orig_content, red_pol)
            clean_vt, h2 = redaction.redact_text(orig_vt, red_pol)
            hits_sum = sum(h1.values()) + sum(h2.values())
            for d in (h1, h2):
                red_hit_totals.update(d)

            if hits_sum > 0 and len(samples) < 12:
                samples.append({
                    "session": pub_disp,
                    "before": (orig_content if orig_content != "[语音]" else orig_vt)[:120],
                    "after": (clean_c if orig_content != "[语音]" else clean_vt)[:120],
                })
            if clean_vt:
                total_vt += 1

            toks = tokenize(f"{clean_c} {clean_vt}".strip()) if (clean_c not in ("[图片]", "[动画表情]", "[语音]", "[视频]", "[通话]")) or clean_vt else ""
            item = {
                "session_id": pub_sid,
                "msg_uid": msg["msg_uid"],
                "local_id": msg["local_id"],
                "server_id": msg["server_id"],
                "create_time": msg["create_time"],
                "is_send": msg["is_send"],
                "sender_id": sender_id,
                "sender_name": sender_name,
                "local_type": msg["local_type"],
                "type_name": msg["type_name"],
                "content": clean_c,
                "voice_transcript": clean_vt,
                "voice_source": msg["voice_source"],
                "voice_duration_sec": msg["voice_duration_sec"],
                "tokens": toks,
                "redaction_level": str(red_pol["level"]),
                "redacted_hits": hits_sum,
            }
            buffers[pub_sid].append(item)
            session_counts[pub_disp] += 1
            total_scanned += 1
            if int(msg["create_time"]) > int(session_max_ts.get(raw_wxid, 0)):
                session_max_ts[raw_wxid] = int(msg["create_time"])

            if len(buffers[pub_sid]) >= batch_size:
                _flush(pub_sid)

            if max_messages > 0 and total_scanned >= max_messages:
                break

        for sid_key in list(buffers.keys()):
            _flush(sid_key)

        # Optional media upload (DEFAULT OFF)
        media_summary = {"enabled": False, "uploaded": 0, "skipped": 0}
        media_cfg = scope_cfg.get("media_sync") or {}
        if bool(media_cfg.get("enabled")) and not dry_run and client is not None:
            media_summary = _sync_optional_media(client, exp_home, media_cfg, errors)
    finally:
        if snap_ctx is not None:
            snap_ctx.cleanup()

    elapsed = round(time.time() - t0, 2)
    summary = {
        "ok": len(errors) == 0,
        "dry_run": dry_run,
        "decrypted_dir": str(dec_dir),
        "elapsed_sec": elapsed,
        "jieba_enabled": _HAS_JIEBA,
        "redaction_summary": redaction.policy_summary(red_pol),
        "sessions_matched": len(session_counts),
        "messages_scanned": total_scanned,
        "voice_transcripts_included": total_vt,
        "inserted": total_inserted,
        "updated": total_updated,
        "skipped": total_skipped,
        "redaction_hits": dict(red_hit_totals),
        "redaction_samples": samples,
        "top_sessions": [{"name": k, "count": v} for k, v in session_counts.most_common(12)],
        "media": media_summary,
        "errors": errors[:20],
    }

    if not dry_run and not errors:
        st["cursors"] = session_max_ts
        st["last_sync_at"] = int(time.time())
        st["last_run_summary"] = summary
        config.save_state(st)
    return summary


def _sync_optional_media(client: server_control.ServerClient, exp_home: Path, media_cfg: dict[str, Any], errors: list[str]) -> dict[str, Any]:
    """Upload exported media files only when explicitly enabled, honoring strict size & quota caps."""
    ext_map = {
        "images": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic"},
        "files": {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".csv"},
        "archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
        "video": {".mp4", ".mov", ".mkv", ".webm"},
        "audio": {".wav", ".mp3", ".m4a", ".ogg", ".silk"},
    }
    allowed_exts: set[str] = set()
    for kind, exts in ext_map.items():
        if media_cfg.get(kind):
            allowed_exts.update(exts)
    if not allowed_exts:
        return {"enabled": True, "uploaded": 0, "skipped": 0, "note": "未勾选任何媒体子类型"}

    max_bytes = max(1, int(media_cfg.get("max_file_mb") or 10)) * 1024 * 1024
    quota_bytes = max(10, int(media_cfg.get("total_quota_mb") or 500)) * 1024 * 1024
    exp_dir = exp_home / "exports"
    if not exp_dir.is_dir():
        return {"enabled": True, "uploaded": 0, "skipped": 0, "note": "无 exports 目录"}

    uploaded = 0
    skipped = 0
    sent_bytes = 0
    for fp in sorted(exp_dir.rglob("*")):
        if not fp.is_file() or fp.name.startswith("._"):
            continue
        ext = fp.suffix.lower()
        if ext not in allowed_exts:
            continue
        sz = fp.stat().st_size
        if sz == 0 or sz > max_bytes or (sent_bytes + sz) > quota_bytes:
            skipped += 1
            continue
        kind = next((k for k, exts in ext_map.items() if ext in exts), "files")
        srv_kind = {"images": "image", "files": "file", "archives": "archive", "video": "video", "audio": "audio"}[kind]
        mime = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
        try:
            client.upload_media(fp.read_bytes(), session_id=fp.parent.parent.name, msg_uid="", kind=srv_kind, filename=fp.name, mime=mime)
            uploaded += 1
            sent_bytes += sz
        except Exception as exc:
            errors.append(f"media:{fp.name}: {exc}")
            if "media_disabled" in str(exc) or "quota" in str(exc) or "disk" in str(exc):
                break
    return {"enabled": True, "uploaded": uploaded, "skipped": skipped, "bytes": sent_bytes}
