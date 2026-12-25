"""SQLite storage, FTS5 search index, idempotent ingest, media quota guard, and remote control ops."""

from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import sqlite3
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import redaction

CN = timezone(timedelta(hours=8))
SCHEMA_VERSION = 1

DEFAULT_MEDIA_MAX_FILE_BYTES = 10 * 1024 * 1024  # 10 MB per file
DEFAULT_MEDIA_QUOTA_MB = 1024                    # 1 GB total media cap
MIN_FREE_DISK_BYTES = 5 * 1024 * 1024 * 1024     # Refuse media uploads below 5 GB free

SAFE_MEDIA_KINDS = frozenset({"image", "file", "archive", "video", "audio"})
MAX_BATCH_ITEMS = 500
MAX_ARCHIVE_RAW_BYTES = 64 * 1024 * 1024  # Anti-zip-bomb unpacked cap per chunk
MAX_ARCHIVE_LINES = 50000
MAX_CONTENT_CHARS = 20000
MAX_TOKENS_CHARS = 30000


class StoreError(Exception):
    def __init__(self, code: str, message: str = "", status: int = 400) -> None:
        self.code = code
        self.message = message or code
        self.status = status
        super().__init__(self.code)


def connect(db_path: Path) -> sqlite3.Connection:
    db_path.parent.mkdir(parents=True, exist_ok=True)
    conn = sqlite3.connect(str(db_path), timeout=30.0, check_same_thread=False)
    conn.row_factory = sqlite3.Row
    conn.execute("PRAGMA journal_mode=WAL")
    conn.execute("PRAGMA synchronous=NORMAL")
    conn.execute("PRAGMA busy_timeout=15000")
    conn.execute("PRAGMA cache_size=-16000")  # 16 MB cap for small-RAM ECS
    conn.execute("PRAGMA mmap_size=0")
    conn.execute("PRAGMA foreign_keys=ON")
    return conn


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS meta (
          key TEXT PRIMARY KEY,
          value TEXT NOT NULL
        );

        CREATE TABLE IF NOT EXISTS sessions (
          session_id TEXT PRIMARY KEY,
          display_name TEXT NOT NULL,
          kind TEXT NOT NULL DEFAULT '私聊',
          remark TEXT NOT NULL DEFAULT '',
          nick TEXT NOT NULL DEFAULT '',
          is_pseudonym INTEGER NOT NULL DEFAULT 0,
          msg_count INTEGER NOT NULL DEFAULT 0,
          me_count INTEGER NOT NULL DEFAULT 0,
          voice_count INTEGER NOT NULL DEFAULT 0,
          first_ts INTEGER NOT NULL DEFAULT 0,
          last_ts INTEGER NOT NULL DEFAULT 0,
          updated_at INTEGER NOT NULL DEFAULT 0
        );
        CREATE INDEX IF NOT EXISTS idx_sessions_count ON sessions(msg_count DESC);
        CREATE INDEX IF NOT EXISTS idx_sessions_last ON sessions(last_ts DESC);

        CREATE TABLE IF NOT EXISTS messages (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          session_id TEXT NOT NULL,
          msg_uid TEXT NOT NULL,
          local_id INTEGER NOT NULL DEFAULT 0,
          server_id INTEGER NOT NULL DEFAULT 0,
          create_time INTEGER NOT NULL,
          day TEXT NOT NULL,
          ym TEXT NOT NULL,
          hour INTEGER NOT NULL,
          sender_id TEXT NOT NULL DEFAULT '',
          sender_name TEXT NOT NULL DEFAULT '',
          is_send INTEGER NOT NULL DEFAULT 0,
          local_type INTEGER NOT NULL DEFAULT 1,
          type_name TEXT NOT NULL DEFAULT '文本消息',
          content TEXT NOT NULL DEFAULT '',
          voice_transcript TEXT NOT NULL DEFAULT '',
          voice_source TEXT NOT NULL DEFAULT '',
          voice_duration_sec REAL,
          tokens TEXT NOT NULL DEFAULT '',
          redaction_level TEXT NOT NULL DEFAULT 'high_risk',
          redacted_hits INTEGER NOT NULL DEFAULT 0,
          has_media INTEGER NOT NULL DEFAULT 0,
          media_id TEXT,
          content_hash TEXT NOT NULL DEFAULT '',
          updated_at INTEGER NOT NULL DEFAULT 0,
          UNIQUE(session_id, msg_uid)
        );
        CREATE INDEX IF NOT EXISTS idx_msg_session_time ON messages(session_id, create_time);
        CREATE INDEX IF NOT EXISTS idx_msg_day ON messages(day);
        CREATE INDEX IF NOT EXISTS idx_msg_ym ON messages(ym);
        CREATE INDEX IF NOT EXISTS idx_msg_hour ON messages(hour);
        CREATE INDEX IF NOT EXISTS idx_msg_type ON messages(local_type);

        CREATE VIRTUAL TABLE IF NOT EXISTS messages_fts USING fts5(
          tokens,
          content,
          voice_transcript,
          tokenize='unicode61'
        );

        CREATE TABLE IF NOT EXISTS media_objects (
          media_id TEXT PRIMARY KEY,
          session_id TEXT NOT NULL,
          msg_uid TEXT NOT NULL DEFAULT '',
          kind TEXT NOT NULL DEFAULT 'file',
          filename TEXT NOT NULL DEFAULT '',
          mime TEXT NOT NULL DEFAULT 'application/octet-stream',
          size_bytes INTEGER NOT NULL,
          storage_relpath TEXT NOT NULL,
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_media_session ON media_objects(session_id);

        CREATE TABLE IF NOT EXISTS sync_runs (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          source_host TEXT NOT NULL DEFAULT '',
          inserted INTEGER NOT NULL DEFAULT 0,
          updated INTEGER NOT NULL DEFAULT 0,
          skipped INTEGER NOT NULL DEFAULT 0,
          redacted_hits INTEGER NOT NULL DEFAULT 0,
          redaction_level TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL
        );
        """
    )
    now = int(time.time())
    defaults = {
        "schema_version": str(SCHEMA_VERSION),
        "created_at": str(now),
        "last_sync_at": "0",
        "redaction_policy_json": json.dumps(redaction.DEFAULT_POLICY, ensure_ascii=False),
        "media_enabled": "0",
        "media_max_file_bytes": str(DEFAULT_MEDIA_MAX_FILE_BYTES),
        "media_quota_mb": str(DEFAULT_MEDIA_QUOTA_MB),
    }
    for k, v in defaults.items():
        conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES (?, ?)", (k, v))
    cols = {str(r[1]) for r in conn.execute("PRAGMA table_info(messages)").fetchall()}
    if "sensitivity_tags" not in cols:
        conn.execute("ALTER TABLE messages ADD COLUMN sensitivity_tags TEXT NOT NULL DEFAULT ''")
    conn.commit()


def _get_meta(conn: sqlite3.Connection, key: str, default: str = "") -> str:
    row = conn.execute("SELECT value FROM meta WHERE key = ?", (key,)).fetchone()
    return str(row["value"]) if row else default


def _set_meta(conn: sqlite3.Connection, key: str, value: str) -> None:
    conn.execute("INSERT OR REPLACE INTO meta(key, value) VALUES (?, ?)", (key, value))


def get_redaction_policy(conn: sqlite3.Connection) -> dict[str, Any]:
    raw = _get_meta(conn, "redaction_policy_json", "")
    try:
        parsed = json.loads(raw) if raw else {}
    except json.JSONDecodeError:
        parsed = {}
    return redaction.normalize_policy(parsed)


def set_redaction_policy(conn: sqlite3.Connection, raw_policy: dict[str, Any]) -> dict[str, Any]:
    pol = redaction.normalize_policy(raw_policy)
    _set_meta(conn, "redaction_policy_json", json.dumps(pol, ensure_ascii=False))
    conn.commit()
    return pol


def get_media_settings(conn: sqlite3.Connection) -> dict[str, Any]:
    return {
        "media_enabled": _get_meta(conn, "media_enabled", "0") == "1",
        "media_max_file_bytes": int(_get_meta(conn, "media_max_file_bytes", str(DEFAULT_MEDIA_MAX_FILE_BYTES))),
        "media_quota_mb": int(_get_meta(conn, "media_quota_mb", str(DEFAULT_MEDIA_QUOTA_MB))),
        "min_free_disk_gb": round(MIN_FREE_DISK_BYTES / (1024 ** 3), 1),
    }


def set_media_settings(conn: sqlite3.Connection, incoming: dict[str, Any]) -> dict[str, Any]:
    if "media_enabled" in incoming:
        _set_meta(conn, "media_enabled", "1" if incoming["media_enabled"] else "0")
    if "media_max_file_bytes" in incoming:
        val = max(65536, min(int(incoming["media_max_file_bytes"]), 100 * 1024 * 1024))
        _set_meta(conn, "media_max_file_bytes", str(val))
    if "media_quota_mb" in incoming:
        val = max(10, min(int(incoming["media_quota_mb"]), 20 * 1024))
        _set_meta(conn, "media_quota_mb", str(val))
    conn.commit()
    return get_media_settings(conn)


def _time_fields(ts: int) -> tuple[str, str, int]:
    dt = datetime.fromtimestamp(max(0, ts), tz=CN)
    return dt.strftime("%Y-%m-%d"), dt.strftime("%Y-%m"), dt.hour


def _content_hash(
    content: str,
    voice_transcript: str,
    tokens: str,
    redaction_level: str,
    has_media: int,
    media_id: str | None,
    is_send: int = 0,
    sender_id: str = "",
    sender_name: str = "",
) -> str:
    payload = f"{content}\x1f{voice_transcript}\x1f{tokens}\x1f{redaction_level}\x1f{has_media}\x1f{media_id or ''}\x1f{1 if is_send else 0}\x1f{sender_id}\x1f{sender_name}"
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()[:20]


def _sync_fts_row(conn: sqlite3.Connection, row_id: int, tokens: str, content: str, voice_transcript: str) -> None:
    conn.execute("DELETE FROM messages_fts WHERE rowid = ?", (row_id,))
    if tokens or content or voice_transcript:
        conn.execute(
            "INSERT INTO messages_fts(rowid, tokens, content, voice_transcript) VALUES (?, ?, ?, ?)",
            (row_id, tokens, content, voice_transcript),
        )


def recompute_session_stats(conn: sqlite3.Connection, session_ids: set[str] | None = None) -> None:
    now = int(time.time())
    if session_ids is None:
        rows = conn.execute("SELECT session_id FROM sessions").fetchall()
        targets = [r["session_id"] for r in rows]
    else:
        targets = [s for s in session_ids if s]
    for sid in targets:
        agg = conn.execute(
            """
            SELECT COUNT(*) AS cnt,
                   SUM(CASE WHEN is_send = 1 THEN 1 ELSE 0 END) AS me_cnt,
                   SUM(CASE WHEN (local_type & 65535) = 34 THEN 1 ELSE 0 END) AS v_cnt,
                   MIN(create_time) AS f_ts,
                   MAX(create_time) AS l_ts
            FROM messages WHERE session_id = ?
            """,
            (sid,),
        ).fetchone()
        cnt = int(agg["cnt"] or 0)
        conn.execute(
            """
            UPDATE sessions
            SET msg_count = ?, me_count = ?, voice_count = ?,
                first_ts = ?, last_ts = ?, updated_at = ?
            WHERE session_id = ?
            """,
            (
                cnt,
                int(agg["me_cnt"] or 0),
                int(agg["v_cnt"] or 0),
                int(agg["f_ts"] or 0) if cnt else 0,
                int(agg["l_ts"] or 0) if cnt else 0,
                now,
                sid,
            ),
        )


def upsert_batch(
    conn: sqlite3.Connection,
    *,
    session: dict[str, Any] | None,
    items: list[dict[str, Any]],
    enforce_server_redaction: bool = True,
    source_host: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    if not isinstance(items, list):
        raise StoreError("bad_items", "items must be a list", 400)
    if len(items) > MAX_BATCH_ITEMS:
        raise StoreError("batch_too_large", f"max {MAX_BATCH_ITEMS} items per batch", 413)

    moment = int(time.time()) if now is None else now
    server_policy = get_redaction_policy(conn)
    touched_sessions: set[str] = set()
    changed_sessions: set[str] = set()

    if isinstance(session, dict) and str(session.get("session_id") or "").strip():
        sid = str(session["session_id"]).strip()[:128]
        disp = str(session.get("display_name") or sid).strip()[:128]
        kind = str(session.get("kind") or "私聊").strip()[:24]
        remark = str(session.get("remark") or "").strip()[:128]
        nick = str(session.get("nick") or "").strip()[:128]
        is_pseudo = 1 if session.get("is_pseudonym") else 0
        conn.execute(
            """
            INSERT INTO sessions(session_id, display_name, kind, remark, nick, is_pseudonym, updated_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            ON CONFLICT(session_id) DO UPDATE SET
              display_name = excluded.display_name,
              kind = excluded.kind,
              remark = excluded.remark,
              nick = excluded.nick,
              is_pseudonym = excluded.is_pseudonym,
              updated_at = excluded.updated_at
            """,
            (sid, disp, kind, remark, nick, is_pseudo, moment),
        )
        touched_sessions.add(sid)

    inserted = 0
    updated = 0
    skipped = 0
    total_redacted_hits = 0

    for item in items:
        if not isinstance(item, dict):
            skipped += 1
            continue
        sid = str(item.get("session_id") or (session.get("session_id") if isinstance(session, dict) else "") or "").strip()[:128]
        if not sid:
            skipped += 1
            continue
        ct = int(item.get("create_time") or 0)
        local_id = int(item.get("local_id") or 0)
        server_id = int(item.get("server_id") or 0)
        is_send = 1 if item.get("is_send") else 0
        msg_uid = str(item.get("msg_uid") or "").strip()[:96]
        if not msg_uid:
            msg_uid = f"srv:{server_id}" if server_id else f"loc:{local_id}:{ct}:{is_send}"
        local_type = int(item.get("local_type") or 1)
        type_name = str(item.get("type_name") or "文本消息").strip()[:32]
        sender_id = str(item.get("sender_id") or "").strip()[:128]
        sender_name = str(item.get("sender_name") or "").strip()[:128]
        content = str(item.get("content") or "")[:MAX_CONTENT_CHARS]
        voice_transcript = str(item.get("voice_transcript") or "")[:MAX_CONTENT_CHARS]
        voice_source = str(item.get("voice_source") or "").strip()[:32]
        dur_raw = item.get("voice_duration_sec")
        voice_dur = float(dur_raw) if isinstance(dur_raw, (int, float)) and dur_raw >= 0 else None
        tokens = str(item.get("tokens") or "")[:MAX_TOKENS_CHARS]
        client_red_level = str(item.get("redaction_level") or "none").strip()[:32]
        red_hits = int(item.get("redacted_hits") or 0)
        sens_tags = _norm_tags(item.get("sensitivity_tags"))
        has_media = 1 if item.get("has_media") else 0
        media_id = str(item.get("media_id") or "").strip()[:64] or None

        if enforce_server_redaction and server_policy.get("enabled"):
            content, h1 = redaction.redact_text(content, server_policy)
            voice_transcript, h2 = redaction.redact_text(voice_transcript, server_policy)
            tokens, h3 = redaction.redact_text(tokens, server_policy)
            extra_hits = sum(h1.values()) + sum(h2.values()) + sum(h3.values())
            if extra_hits > 0:
                red_hits += extra_hits
                client_red_level = str(server_policy["level"])

        total_redacted_hits += red_hits
        day, ym, hour = _time_fields(ct)
        chash = _content_hash(content, voice_transcript, tokens, client_red_level, has_media, media_id, is_send, sender_id, sender_name) + (f"\x1f{sens_tags}" if sens_tags else "")

        # Ensure session row exists even when session metadata wasn't passed separately
        if sid not in touched_sessions:
            conn.execute(
                "INSERT OR IGNORE INTO sessions(session_id, display_name, updated_at) VALUES (?, ?, ?)",
                (sid, sid, moment),
            )
            touched_sessions.add(sid)

        existing = conn.execute(
            "SELECT id, msg_uid, content_hash, voice_transcript, voice_source FROM messages WHERE session_id = ? AND msg_uid = ?",
            (sid, msg_uid),
        ).fetchone()
        if existing is None and server_id == 0 and msg_uid.startswith("loc:"):
            alt_uid = f"loc:{local_id}:{ct}:{0 if is_send else 1}"
            existing = conn.execute(
                "SELECT id, msg_uid, content_hash, voice_transcript, voice_source FROM messages WHERE session_id = ? AND msg_uid = ?",
                (sid, alt_uid),
            ).fetchone()
        if existing is None:
            cur = conn.execute(
                """
                INSERT INTO messages(
                  session_id, msg_uid, local_id, server_id, create_time, day, ym, hour,
                  sender_id, sender_name, is_send, local_type, type_name,
                  content, voice_transcript, voice_source, voice_duration_sec,
                  tokens, redaction_level, redacted_hits, sensitivity_tags, has_media, media_id,
                  content_hash, updated_at
                ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                """,
                (
                    sid, msg_uid, local_id, server_id, ct, day, ym, hour,
                    sender_id, sender_name, is_send, local_type, type_name,
                    content, voice_transcript, voice_source, voice_dur,
                    tokens, client_red_level, red_hits, sens_tags, has_media, media_id,
                    chash, moment,
                ),
            )
            _sync_fts_row(conn, int(cur.lastrowid), tokens, content, voice_transcript)
            inserted += 1
            changed_sessions.add(sid)
        elif existing["content_hash"] != chash or existing["msg_uid"] != msg_uid:
            row_id = int(existing["id"])
            keep_vsrc = (
                str(existing["voice_source"])
                if (voice_transcript and voice_transcript == str(existing["voice_transcript"]) and str(existing["voice_source"]))
                else voice_source
            )
            conn.execute(
                """
                UPDATE messages SET
                  msg_uid = ?, sender_id = ?, sender_name = ?, is_send = ?,
                  content = ?, voice_transcript = ?, voice_source = ?, voice_duration_sec = ?,
                  tokens = ?, redaction_level = ?, redacted_hits = ?, sensitivity_tags = ?,
                  has_media = ?, media_id = ?, content_hash = ?, updated_at = ?
                WHERE id = ?
                """,
                (
                    msg_uid, sender_id, sender_name, is_send,
                    content, voice_transcript, keep_vsrc, voice_dur,
                    tokens, client_red_level, red_hits, sens_tags,
                    has_media, media_id, chash, moment, row_id,
                ),
            )
            _sync_fts_row(conn, row_id, tokens, content, voice_transcript)
            updated += 1
            changed_sessions.add(sid)
        else:
            skipped += 1

    recompute_session_stats(conn, changed_sessions)
    _set_meta(conn, "last_sync_at", str(moment))
    if inserted or updated:
        if _get_meta(conn, "cached_vt_count", "") != "" or _get_meta(conn, "cached_red_hits", "") != "":
            # Invalidate lazy counters so background/next refresh stays exact without slow scan on write
            _set_meta(conn, "cached_stats_dirty", "1")
        conn.execute(
            """
            INSERT INTO sync_runs(source_host, inserted, updated, skipped, redacted_hits, redaction_level, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (source_host[:64], inserted, updated, skipped, total_redacted_hits, str(server_policy["level"]), moment),
        )
    conn.commit()
    return {
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "redacted_hits": total_redacted_hits,
        "server_redaction_level": server_policy["level"],
        "sessions_touched": len(touched_sessions),
    }


def upsert_archive(
    conn: sqlite3.Connection,
    archive_bytes: bytes,
    *,
    enforce_server_redaction: bool = True,
    source_host: str = "",
    now: int | None = None,
) -> dict[str, Any]:
    """Safely unpack a .tar.gz chunk bundle in memory and import all rows in one SQLite transaction.

    Security guarantees:
    - Never extracts files to disk (zero path-traversal or symlink attack surface).
    - Strictly allows only regular files named `manifest.json` and `messages.jsonl`.
    - Caps uncompressed bytes (MAX_ARCHIVE_RAW_BYTES) and line count (MAX_ARCHIVE_LINES) against zip bombs.
    """
    import io
    import tarfile

    t_unpack0 = time.monotonic()
    moment = int(time.time()) if now is None else now
    server_policy = get_redaction_policy(conn)
    touched_sessions: set[str] = set()
    changed_sessions: set[str] = set()
    inserted = 0
    updated = 0
    skipped = 0
    total_redacted_hits = 0
    unpacked_bytes = 0
    line_count = 0
    manifest: dict[str, Any] = {}
    t_db0 = 0.0

    try:
        with tarfile.open(fileobj=io.BytesIO(archive_bytes), mode="r:gz") as tf:
            members = tf.getmembers()
            msg_member = None
            for m in members:
                if not m.isfile():
                    raise StoreError("bad_archive", "archive must contain only regular files", 400)
                clean_name = m.name.lstrip("./")
                if "/" in clean_name or "\\" in clean_name or clean_name not in ("manifest.json", "messages.jsonl"):
                    raise StoreError("bad_archive", f"unexpected archive entry: {m.name}", 400)
                if m.size > MAX_ARCHIVE_RAW_BYTES:
                    raise StoreError("archive_too_large", "uncompressed entry exceeds cap", 413)
                if clean_name == "manifest.json":
                    fobj = tf.extractfile(m)
                    if fobj is not None:
                        raw_m = fobj.read(min(m.size + 1, 256 * 1024))
                        unpacked_bytes += len(raw_m)
                        manifest = json.loads(raw_m.decode("utf-8"))
                elif clean_name == "messages.jsonl":
                    msg_member = m
            if msg_member is None:
                raise StoreError("bad_archive", "missing messages.jsonl in archive", 400)

            fobj = tf.extractfile(msg_member)
            if fobj is None:
                raise StoreError("bad_archive", "unable to read messages.jsonl", 400)

            unpack_ms = int((time.monotonic() - t_unpack0) * 1000)
            t_db0 = time.monotonic()

            while True:
                raw_line = fobj.readline(256 * 1024)
                if not raw_line:
                    break
                unpacked_bytes += len(raw_line)
                if unpacked_bytes > MAX_ARCHIVE_RAW_BYTES:
                    conn.rollback()
                    raise StoreError("archive_too_large", "uncompressed stream exceeded limit", 413)
                line_s = raw_line.decode("utf-8", "ignore").strip()
                if not line_s:
                    continue
                line_count += 1
                if line_count > MAX_ARCHIVE_LINES:
                    conn.rollback()
                    raise StoreError("archive_too_large", "archive line count exceeded limit", 413)
                try:
                    rec = json.loads(line_s)
                except json.JSONDecodeError:
                    skipped += 1
                    continue
                if not isinstance(rec, dict):
                    skipped += 1
                    continue

                rtype = rec.get("type")
                if rtype == "session":
                    sid = str(rec.get("session_id") or "").strip()[:128]
                    if not sid:
                        continue
                    disp = str(rec.get("display_name") or sid).strip()[:128]
                    kind = str(rec.get("kind") or "私聊").strip()[:24]
                    remark = str(rec.get("remark") or "").strip()[:128]
                    nick = str(rec.get("nick") or "").strip()[:128]
                    is_pseudo = 1 if rec.get("is_pseudonym") else 0
                    conn.execute(
                        """
                        INSERT INTO sessions(session_id, display_name, kind, remark, nick, is_pseudonym, updated_at)
                        VALUES (?, ?, ?, ?, ?, ?, ?)
                        ON CONFLICT(session_id) DO UPDATE SET
                          display_name = excluded.display_name,
                          kind = excluded.kind,
                          remark = excluded.remark,
                          nick = excluded.nick,
                          is_pseudonym = excluded.is_pseudonym,
                          updated_at = excluded.updated_at
                        """,
                        (sid, disp, kind, remark, nick, is_pseudo, moment),
                    )
                    touched_sessions.add(sid)
                    continue

                # Message line (default when type is 'msg' or omitted)
                item = rec.get("item") if rtype == "msg" and isinstance(rec.get("item"), dict) else rec
                sid = str(item.get("session_id") or "").strip()[:128]
                if not sid:
                    skipped += 1
                    continue
                ct = int(item.get("create_time") or 0)
                local_id = int(item.get("local_id") or 0)
                server_id = int(item.get("server_id") or 0)
                is_send = 1 if item.get("is_send") else 0
                msg_uid = str(item.get("msg_uid") or "").strip()[:96]
                if not msg_uid:
                    msg_uid = f"srv:{server_id}" if server_id else f"loc:{local_id}:{ct}:{is_send}"
                local_type = int(item.get("local_type") or 1)
                type_name = str(item.get("type_name") or "文本消息").strip()[:32]
                sender_id = str(item.get("sender_id") or "").strip()[:128]
                sender_name = str(item.get("sender_name") or "").strip()[:128]
                content = str(item.get("content") or "")[:MAX_CONTENT_CHARS]
                voice_transcript = str(item.get("voice_transcript") or "")[:MAX_CONTENT_CHARS]
                voice_source = str(item.get("voice_source") or "").strip()[:32]
                dur_raw = item.get("voice_duration_sec")
                voice_dur = float(dur_raw) if isinstance(dur_raw, (int, float)) and dur_raw >= 0 else None
                tokens = str(item.get("tokens") or "")[:MAX_TOKENS_CHARS]
                client_red_level = str(item.get("redaction_level") or "none").strip()[:32]
                red_hits = int(item.get("redacted_hits") or 0)
                sens_tags = _norm_tags(item.get("sensitivity_tags"))
                has_media = 1 if item.get("has_media") else 0
                media_id = str(item.get("media_id") or "").strip()[:64] or None

                if enforce_server_redaction and server_policy.get("enabled"):
                    content, h1 = redaction.redact_text(content, server_policy)
                    voice_transcript, h2 = redaction.redact_text(voice_transcript, server_policy)
                    tokens, h3 = redaction.redact_text(tokens, server_policy)
                    extra_hits = sum(h1.values()) + sum(h2.values()) + sum(h3.values())
                    if extra_hits > 0:
                        red_hits += extra_hits
                        client_red_level = str(server_policy["level"])

                total_redacted_hits += red_hits
                day, ym, hour = _time_fields(ct)
                chash = _content_hash(content, voice_transcript, tokens, client_red_level, has_media, media_id, is_send, sender_id, sender_name) + (f"\x1f{sens_tags}" if sens_tags else "")

                if sid not in touched_sessions:
                    conn.execute("INSERT OR IGNORE INTO sessions(session_id, display_name, updated_at) VALUES (?, ?, ?)", (sid, sid, moment))
                    touched_sessions.add(sid)

                existing = conn.execute(
                    "SELECT id, msg_uid, content_hash, voice_transcript, voice_source FROM messages WHERE session_id = ? AND msg_uid = ?",
                    (sid, msg_uid),
                ).fetchone()
                if existing is None and server_id == 0 and msg_uid.startswith("loc:"):
                    alt_uid = f"loc:{local_id}:{ct}:{0 if is_send else 1}"
                    existing = conn.execute(
                        "SELECT id, msg_uid, content_hash, voice_transcript, voice_source FROM messages WHERE session_id = ? AND msg_uid = ?",
                        (sid, alt_uid),
                    ).fetchone()
                if existing is None:
                    cur = conn.execute(
                        """
                        INSERT INTO messages(
                          session_id, msg_uid, local_id, server_id, create_time, day, ym, hour,
                          sender_id, sender_name, is_send, local_type, type_name,
                          content, voice_transcript, voice_source, voice_duration_sec,
                          tokens, redaction_level, redacted_hits, sensitivity_tags, has_media, media_id,
                          content_hash, updated_at
                        ) VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
                        """,
                        (
                            sid, msg_uid, local_id, server_id, ct, day, ym, hour,
                            sender_id, sender_name, is_send, local_type, type_name,
                            content, voice_transcript, voice_source, voice_dur,
                            tokens, client_red_level, red_hits, sens_tags, has_media, media_id,
                            chash, moment,
                        ),
                    )
                    _sync_fts_row(conn, int(cur.lastrowid), tokens, content, voice_transcript)
                    inserted += 1
                    changed_sessions.add(sid)
                elif existing["content_hash"] != chash or existing["msg_uid"] != msg_uid:
                    row_id = int(existing["id"])
                    keep_vsrc = (
                        str(existing["voice_source"])
                        if (voice_transcript and voice_transcript == str(existing["voice_transcript"]) and str(existing["voice_source"]))
                        else voice_source
                    )
                    conn.execute(
                        """
                        UPDATE messages SET
                          msg_uid = ?, sender_id = ?, sender_name = ?, is_send = ?,
                          content = ?, voice_transcript = ?, voice_source = ?, voice_duration_sec = ?,
                          tokens = ?, redaction_level = ?, redacted_hits = ?, sensitivity_tags = ?,
                          has_media = ?, media_id = ?, content_hash = ?, updated_at = ?
                        WHERE id = ?
                        """,
                        (
                            msg_uid, sender_id, sender_name, is_send,
                            content, voice_transcript, keep_vsrc, voice_dur,
                            tokens, client_red_level, red_hits, sens_tags,
                            has_media, media_id, chash, moment, row_id,
                        ),
                    )
                    _sync_fts_row(conn, row_id, tokens, content, voice_transcript)
                    updated += 1
                    changed_sessions.add(sid)
                else:
                    skipped += 1
    except StoreError:
        raise
    except (tarfile.TarError, EOFError, OSError, json.JSONDecodeError) as exc:
        conn.rollback()
        raise StoreError("bad_archive", f"invalid tar.gz archive: {exc}", 400) from exc

    recompute_session_stats(conn, changed_sessions)
    _set_meta(conn, "last_sync_at", str(moment))
    if inserted or updated:
        if _get_meta(conn, "cached_vt_count", "") != "" or _get_meta(conn, "cached_red_hits", "") != "":
            _set_meta(conn, "cached_stats_dirty", "1")
        host_tag = (f"{source_host[:52]} [archive]" if source_host else "[archive]")
        conn.execute(
            """
            INSERT INTO sync_runs(source_host, inserted, updated, skipped, redacted_hits, redaction_level, created_at)
            VALUES (?, ?, ?, ?, ?, ?, ?)
            """,
            (host_tag, inserted, updated, skipped, total_redacted_hits, str(server_policy["level"]), moment),
        )
    conn.commit()
    db_ms = int((time.monotonic() - t_db0) * 1000) if t_db0 else 0
    return {
        "ok": True,
        "inserted": inserted,
        "updated": updated,
        "skipped": skipped,
        "redacted_hits": total_redacted_hits,
        "server_redaction_level": server_policy["level"],
        "sessions_touched": len(touched_sessions),
        "archive_bytes": len(archive_bytes),
        "unpacked_bytes": unpacked_bytes,
        "unpack_ms": unpack_ms,
        "db_ms": db_ms,
        "chunk_index": manifest.get("chunk_index"),
    }


def apply_redaction_retroactive(conn: sqlite3.Connection, policy: dict[str, Any] | None = None) -> dict[str, Any]:
    """Re-run redaction rules across all existing messages in streaming batches."""
    pol = set_redaction_policy(conn, policy) if policy is not None else get_redaction_policy(conn)
    if not pol.get("enabled"):
        return {"ok": True, "policy": pol, "scanned": 0, "updated": 0, "hits": {}}

    scanned = 0
    changed = 0
    hit_totals: Counter[str] = Counter()
    last_id = 0
    now = int(time.time())

    while True:
        rows = conn.execute(
            """
            SELECT id, is_send, sender_id, sender_name, content, voice_transcript, voice_source, tokens,
                   redacted_hits, has_media, media_id
            FROM messages WHERE id > ? ORDER BY id ASC LIMIT 500
            """,
            (last_id,),
        ).fetchall()
        if not rows:
            break
        for r in rows:
            last_id = int(r["id"])
            scanned += 1
            new_c, h1 = redaction.redact_text(str(r["content"]), pol)
            new_v, h2 = redaction.redact_text(str(r["voice_transcript"]), pol)
            new_t, h3 = redaction.redact_text(str(r["tokens"]), pol)
            hits_here = sum(h1.values()) + sum(h2.values()) + sum(h3.values())
            if new_c != r["content"] or new_v != r["voice_transcript"] or new_t != r["tokens"]:
                for d in (h1, h2, h3):
                    hit_totals.update(d)
                total_hits = int(r["redacted_hits"] or 0) + hits_here
                chash = _content_hash(
                    new_c, new_v, new_t, str(pol["level"]), int(r["has_media"] or 0), r["media_id"],
                    int(r["is_send"] or 0), str(r["sender_id"] or ""), str(r["sender_name"] or ""),
                )
                conn.execute(
                    """
                    UPDATE messages SET content = ?, voice_transcript = ?, tokens = ?,
                      redaction_level = ?, redacted_hits = ?, content_hash = ?, updated_at = ?
                    WHERE id = ?
                    """,
                    (new_c, new_v, new_t, str(pol["level"]), total_hits, chash, now, last_id),
                )
                _sync_fts_row(conn, last_id, new_t, new_c, new_v)
                changed += 1
        conn.commit()
    return {"ok": True, "policy": pol, "scanned": scanned, "updated": changed, "hits": dict(hit_totals)}


def store_media(
    conn: sqlite3.Connection,
    media_root: Path,
    *,
    data: bytes,
    session_id: str,
    msg_uid: str = "",
    kind: str = "file",
    filename: str = "",
    mime: str = "application/octet-stream",
) -> dict[str, Any]:
    settings = get_media_settings(conn)
    if not settings["media_enabled"]:
        raise StoreError("media_disabled", "服务器当前已关闭图片/文件/视频/音频等媒体对象存储", 403)
    if len(data) == 0:
        raise StoreError("empty_file", "empty media payload", 400)
    if len(data) > settings["media_max_file_bytes"]:
        raise StoreError("file_too_large", f"exceeds max {settings['media_max_file_bytes']} bytes", 413)

    clean_kind = kind if kind in SAFE_MEDIA_KINDS else "file"
    media_root.mkdir(parents=True, exist_ok=True)
    disk = shutil.disk_usage(str(media_root))
    if disk.free - len(data) < MIN_FREE_DISK_BYTES:
        raise StoreError("low_disk_space", "server free disk below 5 GB safety floor", 507)

    used_bytes = int(conn.execute("SELECT COALESCE(SUM(size_bytes), 0) AS s FROM media_objects").fetchone()["s"])
    sha = hashlib.sha256(data).hexdigest()
    existing = conn.execute("SELECT media_id, size_bytes FROM media_objects WHERE media_id = ?", (sha,)).fetchone()
    if existing:
        return {"media_id": sha, "size_bytes": int(existing["size_bytes"]), "dedup": True}

    quota_bytes = settings["media_quota_mb"] * 1024 * 1024
    if used_bytes + len(data) > quota_bytes:
        raise StoreError("media_quota_exceeded", f"media quota {settings['media_quota_mb']} MB reached", 507)

    rel = f"{sha[:2]}/{sha}"
    target = media_root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    tmp = target.with_suffix(".tmp")
    tmp.write_bytes(data)
    os.replace(tmp, target)

    safe_name = re.sub(r"[^\w.\-\u4e00-\u9fa5 ]+", "_", os.path.basename(filename or sha))[:120]
    conn.execute(
        """
        INSERT INTO media_objects(media_id, session_id, msg_uid, kind, filename, mime, size_bytes, storage_relpath, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (sha, session_id[:128], msg_uid[:96], clean_kind, safe_name, mime[:80], len(data), rel, int(time.time())),
    )
    conn.commit()
    return {"media_id": sha, "size_bytes": len(data), "dedup": False}


def delete_session(conn: sqlite3.Connection, media_root: Path, session_id: str) -> dict[str, Any]:
    ids = [int(r["id"]) for r in conn.execute("SELECT id FROM messages WHERE session_id = ?", (session_id,)).fetchall()]
    for rid in ids:
        conn.execute("DELETE FROM messages_fts WHERE rowid = ?", (rid,))
    cur_m = conn.execute("DELETE FROM messages WHERE session_id = ?", (session_id,))
    cur_s = conn.execute("DELETE FROM sessions WHERE session_id = ?", (session_id,))
    media_removed = _delete_media_rows(conn, media_root, "session_id = ?", (session_id,))
    conn.commit()
    return {"deleted_messages": cur_m.rowcount, "deleted_sessions": cur_s.rowcount, "deleted_media": media_removed}


def delete_by_range(conn: sqlite3.Connection, media_root: Path, from_day: str, to_day: str, session_id: str = "") -> dict[str, Any]:
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", from_day) or not re.match(r"^\d{4}-\d{2}-\d{2}$", to_day):
        raise StoreError("bad_date", "from_day and to_day must be YYYY-MM-DD", 400)
    where = "day >= ? AND day <= ?"
    params: list[Any] = [from_day, to_day]
    if session_id:
        where += " AND session_id = ?"
        params.append(session_id)
    rows = conn.execute(f"SELECT id, session_id FROM messages WHERE {where}", params).fetchall()
    touched = {r["session_id"] for r in rows}
    for r in rows:
        conn.execute("DELETE FROM messages_fts WHERE rowid = ?", (int(r["id"]),))
    cur = conn.execute(f"DELETE FROM messages WHERE {where}", params)
    recompute_session_stats(conn, touched)
    conn.execute("DELETE FROM sessions WHERE msg_count = 0")
    conn.commit()
    return {"deleted_messages": cur.rowcount, "sessions_updated": len(touched)}


def _delete_media_rows(conn: sqlite3.Connection, media_root: Path, where_sql: str, params: tuple[Any, ...]) -> int:
    rows = conn.execute(f"SELECT media_id, storage_relpath FROM media_objects WHERE {where_sql}", params).fetchall()
    removed = 0
    for r in rows:
        fp = media_root / str(r["storage_relpath"])
        try:
            if fp.is_file():
                fp.unlink()
        except OSError:
            pass
        removed += 1
    conn.execute(f"DELETE FROM media_objects WHERE {where_sql}", params)
    return removed


def delete_all_media(conn: sqlite3.Connection, media_root: Path) -> dict[str, Any]:
    removed = _delete_media_rows(conn, media_root, "1=1", ())
    conn.execute("UPDATE messages SET has_media = 0, media_id = NULL WHERE media_id IS NOT NULL")
    conn.commit()
    return {"deleted_media": removed}


def wipe_all_data(conn: sqlite3.Connection, media_root: Path, confirm: str) -> dict[str, Any]:
    if confirm != "DELETE":
        raise StoreError("confirm_required", "must pass confirm='DELETE'", 400)
    msg_cnt = int(conn.execute("SELECT COUNT(*) FROM messages").fetchone()[0])
    sess_cnt = int(conn.execute("SELECT COUNT(*) FROM sessions").fetchone()[0])
    media_removed = delete_all_media(conn, media_root)["deleted_media"]
    conn.execute("DELETE FROM messages_fts")
    conn.execute("DELETE FROM messages")
    conn.execute("DELETE FROM sessions")
    conn.execute("DELETE FROM sync_runs")
    _set_meta(conn, "last_sync_at", "0")
    _set_meta(conn, "cached_vt_count", "0")
    _set_meta(conn, "cached_red_hits", "0")
    _set_meta(conn, "cached_stats_dirty", "0")
    conn.commit()
    conn.execute("VACUUM")
    return {"deleted_messages": msg_cnt, "deleted_sessions": sess_cnt, "deleted_media": media_removed}


def _session_source(session_id: str) -> str:
    return "qq" if str(session_id).startswith("qq:") else "wechat"


def _fast_rollup(conn: sqlite3.Connection, *, exact_threshold: int = 100000, force_exact: bool = False) -> dict[str, Any]:
    """Sub-millisecond rollup from `sessions` + `idx_msg_day`, avoiding full-table scans on huge DBs."""
    s_agg = conn.execute(
        """
        SELECT COUNT(*) AS sc,
               COALESCE(SUM(msg_count), 0) AS mc,
               COALESCE(SUM(me_count), 0) AS mec,
               COALESCE(SUM(voice_count), 0) AS vc
        FROM sessions
        """
    ).fetchone()
    sess_cnt = int(s_agg["sc"] or 0)
    msg_cnt = int(s_agg["mc"] or 0)
    me_cnt = int(s_agg["mec"] or 0)
    voice_cnt = int(s_agg["vc"] or 0)
    rng = conn.execute("SELECT MIN(day) AS d0, MAX(day) AS d1 FROM messages").fetchone()
    d0 = rng["d0"] or ""
    d1 = rng["d1"] or ""
    if force_exact or msg_cnt <= exact_threshold:
        trans_cnt = int(conn.execute("SELECT COUNT(*) FROM messages WHERE voice_transcript != ''").fetchone()[0])
        red_sum = int(conn.execute("SELECT COALESCE(SUM(redacted_hits), 0) FROM messages").fetchone()[0])
        _set_meta(conn, "cached_vt_count", str(trans_cnt))
        _set_meta(conn, "cached_red_hits", str(red_sum))
        _set_meta(conn, "cached_stats_dirty", "0")
        conn.commit()
        stats_exact = True
    else:
        raw_vt = _get_meta(conn, "cached_vt_count", "")
        raw_rh = _get_meta(conn, "cached_red_hits", "")
        if raw_vt != "" and raw_rh != "":
            trans_cnt = int(raw_vt)
            red_sum = int(raw_rh)
            stats_exact = _get_meta(conn, "cached_stats_dirty", "0") != "1"
        else:
            # Estimate quickly from voice_count & sync_runs so /control/status never times out
            trans_cnt = voice_cnt
            red_sum = int(conn.execute("SELECT COALESCE(SUM(redacted_hits), 0) FROM sync_runs").fetchone()[0])
            stats_exact = False
    return {
        "sessions": sess_cnt,
        "messages": msg_cnt,
        "me_messages": me_cnt,
        "voices": voice_cnt,
        "voice_transcripts": trans_cnt,
        "redacted_hits_total": red_sum,
        "stats_exact": stats_exact,
        "first_day": d0,
        "last_day": d1,
    }


def server_status(conn: sqlite3.Connection, db_path: Path, media_root: Path, *, refresh: bool = False) -> dict[str, Any]:
    roll = _fast_rollup(conn, force_exact=refresh)
    media_agg = conn.execute("SELECT COUNT(*) AS c, COALESCE(SUM(size_bytes), 0) AS s FROM media_objects").fetchone()
    db_bytes = db_path.stat().st_size if db_path.is_file() else 0
    wal = db_path.with_name(db_path.name + "-wal")
    if wal.is_file():
        db_bytes += wal.stat().st_size
    disk_target = media_root if media_root.exists() else db_path.parent
    disk = shutil.disk_usage(str(disk_target))
    runs = [
        dict(r)
        for r in conn.execute("SELECT * FROM sync_runs ORDER BY created_at DESC LIMIT 8").fetchall()
    ]
    return {
        "sessions": roll["sessions"],
        "messages": roll["messages"],
        "voices": roll["voices"],
        "voice_transcripts": roll["voice_transcripts"],
        "redacted_hits_total": roll["redacted_hits_total"],
        "stats_exact": roll["stats_exact"],
        "first_day": roll["first_day"],
        "last_day": roll["last_day"],
        "last_sync_at": int(_get_meta(conn, "last_sync_at", "0")),
        "db_bytes": db_bytes,
        "media_count": int(media_agg["c"] or 0),
        "media_bytes": int(media_agg["s"] or 0),
        "disk_total_bytes": disk.total,
        "disk_free_bytes": disk.free,
        "redaction_policy": get_redaction_policy(conn),
        "media_settings": get_media_settings(conn),
        "recent_sync_runs": runs,
    }


# ── Query functions for MCP tools ────────────────────────────────────────────

def overview(conn: sqlite3.Connection) -> dict[str, Any]:
    roll = _fast_rollup(conn)
    sess_cnt = roll["sessions"]
    msg_cnt = roll["messages"]
    me_cnt = roll["me_messages"]
    voice_cnt = roll["voices"]
    trans_cnt = roll["voice_transcripts"]
    by_source = [
        {"source": r["src"], "sessions": int(r["sc"]), "messages": int(r["mc"] or 0)}
        for r in conn.execute(
            """
            SELECT CASE WHEN session_id LIKE 'qq:%' THEN 'qq' ELSE 'wechat' END AS src,
                   COUNT(*) AS sc, COALESCE(SUM(msg_count), 0) AS mc
            FROM sessions GROUP BY src ORDER BY mc DESC
            """
        ).fetchall()
    ]
    by_kind = [
        {"kind": r["kind"], "sessions": int(r["sc"]), "messages": int(r["mc"] or 0)}
        for r in conn.execute(
            "SELECT kind, COUNT(*) AS sc, SUM(msg_count) AS mc FROM sessions GROUP BY kind ORDER BY mc DESC"
        ).fetchall()
    ]
    top10 = [
        {
            "session_id": r["session_id"],
            "source": _session_source(str(r["session_id"])),
            "display_name": r["display_name"],
            "kind": r["kind"],
            "msg_count": int(r["msg_count"]),
            "me_count": int(r["me_count"]),
            "voice_count": int(r["voice_count"]),
            "last_day": _time_fields(int(r["last_ts"]))[0] if r["last_ts"] else "",
        }
        for r in conn.execute("SELECT * FROM sessions ORDER BY msg_count DESC LIMIT 10").fetchall()
    ]
    return {
        "sessions": sess_cnt,
        "messages": msg_cnt,
        "me_messages": me_cnt,
        "other_messages": msg_cnt - me_cnt,
        "voices": voice_cnt,
        "voice_transcripts": trans_cnt,
        "first_day": roll["first_day"],
        "last_day": roll["last_day"],
        "last_sync_at": int(_get_meta(conn, "last_sync_at", "0")),
        "redaction_level": get_redaction_policy(conn)["level"],
        "by_source": by_source,
        "by_kind": by_kind,
        "top10": top10,
    }


def list_sessions(
    conn: sqlite3.Connection,
    *,
    kind: str = "",
    source: str = "",
    keyword: str = "",
    sort_by: str = "msg_count",
    limit: int = 50,
    offset: int = 0,
) -> dict[str, Any]:
    lim = max(1, min(int(limit), 200))
    off = max(0, int(offset))
    clauses = ["1=1"]
    params: list[Any] = []
    if kind:
        clauses.append("kind = ?")
        params.append(kind)
    src = source.strip().lower()
    if src == "qq":
        clauses.append("session_id LIKE 'qq:%'")
    elif src == "wechat":
        clauses.append("session_id NOT LIKE 'qq:%'")
    if keyword:
        clauses.append("(display_name LIKE ? OR remark LIKE ? OR nick LIKE ? OR session_id LIKE ?)")
        like = f"%{keyword}%"
        params.extend([like, like, like, like])
    order = "last_ts DESC" if sort_by == "last_ts" else "msg_count DESC"
    where = " AND ".join(clauses)
    total = int(conn.execute(f"SELECT COUNT(*) FROM sessions WHERE {where}", params).fetchone()[0])
    rows = conn.execute(
        f"SELECT * FROM sessions WHERE {where} ORDER BY {order} LIMIT ? OFFSET ?",
        [*params, lim, off],
    ).fetchall()
    items = [
        {
            "session_id": r["session_id"],
            "source": _session_source(str(r["session_id"])),
            "display_name": r["display_name"],
            "kind": r["kind"],
            "msg_count": int(r["msg_count"]),
            "me_count": int(r["me_count"]),
            "other_count": int(r["msg_count"]) - int(r["me_count"]),
            "voice_count": int(r["voice_count"]),
            "first_day": _time_fields(int(r["first_ts"]))[0] if r["first_ts"] else "",
            "last_day": _time_fields(int(r["last_ts"]))[0] if r["last_ts"] else "",
        }
        for r in rows
    ]
    return {"total": total, "count": len(items), "offset": off, "items": items}


def timeline(
    conn: sqlite3.Connection,
    *,
    granularity: str = "year",
    kind: str = "私聊",
    from_day: str = "",
    to_day: str = "",
    top_n: int = 5,
) -> dict[str, Any]:
    col = "ym" if granularity == "month" else "substr(day, 1, 4)"
    top_lim = max(1, min(int(top_n), 10))
    clauses = ["1=1"]
    params: list[Any] = []
    if kind:
        clauses.append("s.kind = ?")
        params.append(kind)
    if from_day:
        clauses.append("m.day >= ?")
        params.append(from_day)
    if to_day:
        clauses.append("m.day <= ?")
        params.append(to_day)
    where = " AND ".join(clauses)
    rows = conn.execute(
        f"""
        SELECT {col} AS bucket, m.session_id, s.display_name, COUNT(*) AS cnt
        FROM messages m
        JOIN sessions s ON s.session_id = m.session_id
        WHERE {where}
        GROUP BY bucket, m.session_id
        ORDER BY bucket ASC, cnt DESC
        """,
        params,
    ).fetchall()
    buckets: dict[str, list[dict[str, Any]]] = defaultdict(list)
    totals: Counter[str] = Counter()
    for r in rows:
        b = str(r["bucket"])
        c = int(r["cnt"])
        totals[b] += c
        if len(buckets[b]) < top_lim:
            buckets[b].append({"session_id": r["session_id"], "display_name": r["display_name"], "count": c})
    items = [
        {"period": b, "total": totals[b], "top": buckets[b]}
        for b in sorted(buckets)
    ]
    return {"granularity": granularity, "kind": kind, "count": len(items), "items": items}


def stats(
    conn: sqlite3.Connection,
    *,
    session_id: str = "",
    from_day: str = "",
    to_day: str = "",
) -> dict[str, Any]:
    clauses = ["1=1"]
    params: list[Any] = []
    if session_id:
        clauses.append("session_id = ?")
        params.append(session_id)
    if from_day:
        clauses.append("day >= ?")
        params.append(from_day)
    if to_day:
        clauses.append("day <= ?")
        params.append(to_day)
    where = " AND ".join(clauses)
    agg = conn.execute(
        f"""
        SELECT COUNT(*) AS total,
               SUM(CASE WHEN is_send = 1 THEN 1 ELSE 0 END) AS me_cnt,
               COUNT(DISTINCT day) AS active_days,
               SUM(CASE WHEN (local_type & 65535) = 34 THEN 1 ELSE 0 END) AS voice_cnt,
               SUM(CASE WHEN hour IN (23,0,1,2,3) THEN 1 ELSE 0 END) AS late_cnt,
               MIN(day) AS d0, MAX(day) AS d1
        FROM messages WHERE {where}
        """,
        params,
    ).fetchone()
    hourly = [0] * 24
    for r in conn.execute(f"SELECT hour, COUNT(*) AS c FROM messages WHERE {where} GROUP BY hour", params):
        h = int(r["hour"])
        if 0 <= h < 24:
            hourly[h] = int(r["c"])
    by_month = [
        {"ym": r["ym"], "total": int(r["c"]), "me": int(r["me_c"] or 0)}
        for r in conn.execute(
            f"SELECT ym, COUNT(*) AS c, SUM(is_send) AS me_c FROM messages WHERE {where} GROUP BY ym ORDER BY ym ASC",
            params,
        )
    ]
    total = int(agg["total"] or 0)
    me_cnt = int(agg["me_cnt"] or 0)
    return {
        "session_id": session_id or None,
        "total": total,
        "me_count": me_cnt,
        "other_count": total - me_cnt,
        "me_pct": round(me_cnt * 100 / total, 1) if total else 0.0,
        "active_days": int(agg["active_days"] or 0),
        "voice_count": int(agg["voice_cnt"] or 0),
        "late_night_pct": round(int(agg["late_cnt"] or 0) * 100 / total, 1) if total else 0.0,
        "first_day": agg["d0"] or "",
        "last_day": agg["d1"] or "",
        "hourly": hourly,
        "monthly": by_month,
    }


def _norm_tags(raw: Any) -> str:
    if isinstance(raw, list):
        vals = sorted({str(x).strip() for x in raw if str(x).strip()})
        return ",".join(vals)[:180]
    s = str(raw or "").strip()
    if not s:
        return ""
    vals = sorted({x.strip() for x in s.split(",") if x.strip()})
    return ",".join(vals)[:180]


def _strip_session_label(s: str) -> str:
    return re.sub(r"\s+", " ", re.sub(r"\[[^\]]*\]|〔[^〕]*〕|【[^】]*】", "", str(s or ""))).strip()


def resolve_session(conn: sqlite3.Connection, raw_query: str) -> tuple[str, str]:
    """Resolve user/AI-provided session name or id to canonical session_id (inspired by personal-data-hub)."""
    raw = str(raw_query or "").strip()
    if not raw:
        raise StoreError("bad_session", "session_id is required", 400)
    r = conn.execute("SELECT session_id FROM sessions WHERE session_id = ? LIMIT 1", (raw,)).fetchone()
    if r:
        return str(r["session_id"]), ""
    stripped = _strip_session_label(raw)
    for cand in [c for c in (raw, stripped) if c]:
        rows = conn.execute(
            "SELECT session_id FROM sessions WHERE display_name = ? OR remark = ? OR nick = ? LIMIT 5",
            (cand, cand, cand),
        ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["session_id"]), raw
    base = stripped or raw
    if len(base) >= 2:
        like = f"%{base}%"
        rows = conn.execute(
            "SELECT session_id, display_name FROM sessions WHERE display_name LIKE ? OR remark LIKE ? OR nick LIKE ? OR session_id LIKE ? ORDER BY msg_count DESC LIMIT 8",
            (like, like, like, like),
        ).fetchall()
        if len(rows) == 1:
            return str(rows[0]["session_id"]), raw
        if len(rows) > 1:
            cands = " | ".join(f"「{x['display_name']}」({x['session_id']})" for x in rows)
            raise StoreError("ambiguous_session", f"匹配到多个会话：{cands}。请直接传括号内的 session_id。", 404)
    top = conn.execute("SELECT session_id, display_name FROM sessions ORDER BY last_ts DESC LIMIT 8").fetchall()
    hint = " | ".join(f"「{x['display_name']}」({x['session_id']})" for x in top)
    raise StoreError("session_not_found", f"未找到会话「{raw}」。最近会话：{hint}", 404)


def _row_to_msg(r: sqlite3.Row) -> dict[str, Any]:
    dt = datetime.fromtimestamp(int(r["create_time"]), tz=CN).strftime("%Y-%m-%d %H:%M:%S")
    sid = str(r["session_id"])
    item: dict[str, Any] = {
        "msg_uid": r["msg_uid"],
        "session_id": sid,
        "source": _session_source(sid),
        "time": dt,
        "create_time": int(r["create_time"]),
        "sender": "我" if r["is_send"] else (r["sender_name"] or sid),
        "is_send": bool(r["is_send"]),
        "type": r["type_name"],
        "content": r["content"],
    }
    if r["voice_transcript"]:
        item["voice_transcript"] = r["voice_transcript"]
        item["voice_source"] = r["voice_source"]
    if r["voice_duration_sec"] is not None:
        item["voice_duration_sec"] = r["voice_duration_sec"]
    if r["media_id"]:
        item["media_id"] = r["media_id"]
    if "sensitivity_tags" in r.keys() and r["sensitivity_tags"]:
        item["sensitivity_tags"] = [t for t in str(r["sensitivity_tags"]).split(",") if t]
    return item


def get_day_log(
    conn: sqlite3.Connection,
    *,
    from_day: str,
    to_day: str = "",
    source: str = "",
    limit: int = 200,
    offset: int = 0,
) -> dict[str, Any]:
    """Chronological cross-session transcript across 1..31 days (inspired by personal-data-hub mode=timeline)."""
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", from_day):
        raise StoreError("bad_date", "from must be YYYY-MM-DD", 400)
    td = to_day or from_day
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", td):
        raise StoreError("bad_date", "to must be YYYY-MM-DD", 400)
    if td < from_day:
        from_day, td = td, from_day
    d0 = datetime.strptime(from_day, "%Y-%m-%d")
    d1 = datetime.strptime(td, "%Y-%m-%d")
    if (d1 - d0).days > 30:
        raise StoreError("range_too_large", "一次最多查询 31 天，请缩小日期范围", 400)
    lim = max(1, min(int(limit), 500))
    off = max(0, int(offset))
    clauses = ["m.day >= ?", "m.day <= ?"]
    params: list[Any] = [from_day, td]
    src = source.strip().lower()
    if src == "qq":
        clauses.append("m.session_id LIKE 'qq:%'")
    elif src == "wechat":
        clauses.append("m.session_id NOT LIKE 'qq:%'")
    where = " AND ".join(clauses)
    total = int(conn.execute(f"SELECT COUNT(*) FROM messages m WHERE {where}", params).fetchone()[0])
    rows = conn.execute(
        f"""
        SELECT m.*, s.display_name AS session_display
        FROM messages m
        LEFT JOIN sessions s ON s.session_id = m.session_id
        WHERE {where}
        ORDER BY m.create_time ASC, m.id ASC
        LIMIT ? OFFSET ?
        """,
        [*params, lim, off],
    ).fetchall()
    items = []
    for r in rows:
        it = _row_to_msg(r)
        it["session_name"] = str(r["session_display"] or it["session_id"])
        items.append(it)
    return {
        "from": from_day,
        "to": td,
        "total": total,
        "offset": off,
        "count": len(items),
        "has_more": (off + len(items)) < total,
        "items": items,
    }


def search_messages(
    conn: sqlite3.Connection,
    *,
    keyword: str,
    session_id: str = "",
    from_day: str = "",
    to_day: str = "",
    is_send: int | None = None,
    tag: str = "",
    limit: int = 30,
    offset: int = 0,
) -> dict[str, Any]:
    kw = (keyword or "").strip()[:64]
    if not kw:
        raise StoreError("bad_keyword", "keyword is required", 400)
    lim = max(1, min(int(limit), 100))
    off = max(0, int(offset))

    clauses = ["1=1"]
    params: list[Any] = []
    if session_id:
        clauses.append("m.session_id = ?")
        params.append(session_id)
    if from_day:
        clauses.append("m.day >= ?")
        params.append(from_day)
    if to_day:
        clauses.append("m.day <= ?")
        params.append(to_day)
    if is_send in (0, 1):
        clauses.append("m.is_send = ?")
        params.append(is_send)
    if tag.strip():
        clauses.append("m.sensitivity_tags LIKE ?")
        params.append(f"%{tag.strip()}%")

    # First try FTS5 match on whitespace-safe tokens, fallback to LIKE for CJK substrings
    safe_fts = '"' + kw.replace('"', '""') + '"'
    items: list[dict[str, Any]] = []
    where = " AND ".join(clauses)
    try:
        rows = conn.execute(
            f"""
            SELECT m.* FROM messages_fts f
            JOIN messages m ON m.id = f.rowid
            WHERE messages_fts MATCH ? AND {where}
            ORDER BY m.create_time DESC
            LIMIT ? OFFSET ?
            """,
            [safe_fts, *params, lim, off],
        ).fetchall()
        items = [_row_to_msg(r) for r in rows]
    except sqlite3.OperationalError:
        items = []

    mode = "fts"
    if not items:
        mode = "like"
        like = f"%{kw}%"
        rows = conn.execute(
            f"""
            SELECT m.* FROM messages m
            WHERE (m.content LIKE ? OR m.voice_transcript LIKE ?) AND {where}
            ORDER BY m.create_time DESC
            LIMIT ? OFFSET ?
            """,
            [like, like, *params, lim, off],
        ).fetchall()
        items = [_row_to_msg(r) for r in rows]

    return {"keyword": kw, "mode": mode, "count": len(items), "offset": off, "items": items}


def get_messages(
    conn: sqlite3.Connection,
    *,
    session_id: str,
    from_day: str = "",
    to_day: str = "",
    limit: int = 50,
    offset: int = 0,
    order: str = "desc",
) -> dict[str, Any]:
    if not session_id:
        raise StoreError("bad_session", "session_id is required", 400)
    lim = max(1, min(int(limit), 100))
    off = max(0, int(offset))
    clauses = ["session_id = ?"]
    params: list[Any] = [session_id]
    if from_day:
        clauses.append("day >= ?")
        params.append(from_day)
    if to_day:
        clauses.append("day <= ?")
        params.append(to_day)
    where = " AND ".join(clauses)
    direction = "ASC" if order.lower() == "asc" else "DESC"
    rows = conn.execute(
        f"SELECT * FROM messages WHERE {where} ORDER BY create_time {direction}, id {direction} LIMIT ? OFFSET ?",
        [*params, lim, off],
    ).fetchall()
    return {"session_id": session_id, "count": len(rows), "offset": off, "items": [_row_to_msg(r) for r in rows]}


def get_context(conn: sqlite3.Connection, *, session_id: str, msg_uid: str, window: int = 10) -> dict[str, Any]:
    anchor = conn.execute(
        "SELECT id, create_time FROM messages WHERE session_id = ? AND msg_uid = ?",
        (session_id, msg_uid),
    ).fetchone()
    if anchor is None:
        raise StoreError("not_found", "message not found", 404)
    w = max(1, min(int(window), 40))
    aid = int(anchor["id"])
    act = int(anchor["create_time"])
    before = conn.execute(
        """
        SELECT * FROM messages
        WHERE session_id = ? AND (create_time < ? OR (create_time = ? AND id < ?))
        ORDER BY create_time DESC, id DESC LIMIT ?
        """,
        (session_id, act, act, aid, w),
    ).fetchall()
    current = conn.execute("SELECT * FROM messages WHERE id = ?", (aid,)).fetchall()
    after = conn.execute(
        """
        SELECT * FROM messages
        WHERE session_id = ? AND (create_time > ? OR (create_time = ? AND id > ?))
        ORDER BY create_time ASC, id ASC LIMIT ?
        """,
        (session_id, act, act, aid, w),
    ).fetchall()
    combined = list(reversed(before)) + list(current) + list(after)
    return {"session_id": session_id, "anchor": msg_uid, "count": len(combined), "items": [_row_to_msg(r) for r in combined]}
