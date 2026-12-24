"""Hash-only API key authentication, scopes, rate limiting, and audit logging.

Unlike cashflow's App echo column, this service NEVER stores plaintext API keys.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import secrets
import sqlite3
import threading
import time
from collections import deque
from typing import Any

KEY_PREFIX_READ = "sk-wx-r-"
KEY_PREFIX_ADMIN = "sk-wx-a-"
VALID_SCOPES = frozenset({"read", "ingest", "admin"})

RATE_READ_PER_MIN = 60
RATE_READ_PER_DAY = 3000
RATE_INGEST_PER_MIN = 600
RATE_INGEST_PER_DAY = 20000


class AuthError(Exception):
    def __init__(self, code: str, status: int = 401) -> None:
        self.code = code
        self.status = status
        super().__init__(code)


def hash_secret(plain: str) -> str:
    return hashlib.sha256(plain.encode("utf-8")).hexdigest()


def ip_hash(ip: str | None) -> str:
    if not ip:
        return ""
    return hashlib.sha256(f"wxmcp:{ip.strip()}".encode("utf-8")).hexdigest()[:16]


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS api_keys (
          key_id TEXT PRIMARY KEY,
          label TEXT NOT NULL,
          key_hash TEXT NOT NULL UNIQUE,
          last4 TEXT NOT NULL,
          scopes_json TEXT NOT NULL,
          created_at INTEGER NOT NULL,
          expires_at INTEGER,
          revoked_at INTEGER,
          last_used_at INTEGER,
          use_count INTEGER NOT NULL DEFAULT 0
        );

        CREATE TABLE IF NOT EXISTS audit_log (
          id INTEGER PRIMARY KEY AUTOINCREMENT,
          key_id TEXT NOT NULL,
          channel TEXT NOT NULL,
          action TEXT NOT NULL,
          arg_digest TEXT NOT NULL DEFAULT '',
          result_count INTEGER,
          ok INTEGER NOT NULL,
          error_code TEXT NOT NULL DEFAULT '',
          duration_ms INTEGER NOT NULL DEFAULT 0,
          ip_hash TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_audit_time ON audit_log(created_at);
        """
    )


def create_key(
    conn: sqlite3.Connection,
    *,
    label: str,
    scopes: list[str],
    ttl_days: int = 0,
    now: int | None = None,
) -> dict[str, Any]:
    moment = int(time.time()) if now is None else now
    clean_scopes = sorted({s for s in scopes if s in VALID_SCOPES})
    if not clean_scopes:
        raise AuthError("bad_scopes", 400)
    clean_label = (label or "key").strip()[:48] or "key"
    prefix = KEY_PREFIX_ADMIN if ("admin" in clean_scopes or "ingest" in clean_scopes) else KEY_PREFIX_READ
    plain = prefix + secrets.token_urlsafe(30)
    key_id = "wxk_" + secrets.token_hex(6)
    expires_at = None if ttl_days <= 0 else moment + int(ttl_days) * 86400
    conn.execute(
        """
        INSERT INTO api_keys(key_id, label, key_hash, last4, scopes_json, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (key_id, clean_label, hash_secret(plain), plain[-4:], json.dumps(clean_scopes), moment, expires_at),
    )
    conn.commit()
    return {
        "key_id": key_id,
        "label": clean_label,
        "last4": plain[-4:],
        "scopes": clean_scopes,
        "created_at": moment,
        "expires_at": expires_at,
        "secret": plain,  # returned ONCE on creation; never stored in plaintext
    }


def seed_env_keys(conn: sqlite3.Connection, admin_key: str = "", read_key: str = "") -> None:
    """Register bootstrap keys from environment variables (hashed only, idempotent)."""
    moment = int(time.time())
    for label, plain, scopes in (
        ("env-admin", admin_key.strip(), ["admin", "ingest", "read"]),
        ("env-read", read_key.strip(), ["read"]),
    ):
        if not plain or len(plain) < 16:
            continue
        kh = hash_secret(plain)
        row = conn.execute("SELECT key_id FROM api_keys WHERE key_hash = ?", (kh,)).fetchone()
        if row:
            continue
        conn.execute(
            """
            INSERT INTO api_keys(key_id, label, key_hash, last4, scopes_json, created_at, expires_at)
            VALUES (?, ?, ?, ?, ?, ?, NULL)
            """,
            ("wxk_" + kh[:12], label, kh, plain[-4:], json.dumps(scopes), moment),
        )
    conn.commit()


def list_keys(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    rows = conn.execute(
        """
        SELECT key_id, label, last4, scopes_json, created_at, expires_at, revoked_at, last_used_at, use_count
        FROM api_keys ORDER BY created_at DESC
        """
    ).fetchall()
    out = []
    for r in rows:
        out.append({
            "key_id": r["key_id"],
            "label": r["label"],
            "last4": r["last4"],
            "scopes": json.loads(r["scopes_json"]),
            "created_at": r["created_at"],
            "expires_at": r["expires_at"],
            "revoked_at": r["revoked_at"],
            "last_used_at": r["last_used_at"],
            "use_count": r["use_count"],
        })
    return out


def revoke_key(conn: sqlite3.Connection, key_id: str, now: int | None = None) -> bool:
    moment = int(time.time()) if now is None else now
    cur = conn.execute(
        "UPDATE api_keys SET revoked_at = ? WHERE key_id = ? AND revoked_at IS NULL",
        (moment, key_id),
    )
    conn.commit()
    return cur.rowcount > 0


def authenticate(
    conn: sqlite3.Connection,
    token: str,
    required_scope: str,
    now: int | None = None,
) -> dict[str, Any]:
    moment = int(time.time()) if now is None else now
    if not token:
        raise AuthError("missing_token", 401)
    kh = hash_secret(token)
    row = conn.execute("SELECT * FROM api_keys WHERE key_hash = ?", (kh,)).fetchone()
    if row is None or not hmac.compare_digest(str(row["key_hash"]), kh):
        raise AuthError("invalid_token", 401)
    if row["revoked_at"] is not None:
        raise AuthError("revoked_token", 401)
    if row["expires_at"] is not None and int(row["expires_at"]) <= moment:
        raise AuthError("expired_token", 401)
    scopes = json.loads(row["scopes_json"])
    if required_scope not in scopes:
        raise AuthError("insufficient_scope", 403)
    return {
        "key_id": row["key_id"],
        "label": row["label"],
        "last4": row["last4"],
        "scopes": scopes,
    }


def touch_key(conn: sqlite3.Connection, key_id: str, now: int | None = None) -> None:
    moment = int(time.time()) if now is None else now
    conn.execute(
        "UPDATE api_keys SET last_used_at = ?, use_count = use_count + 1 WHERE key_id = ?",
        (moment, key_id),
    )
    conn.commit()


def record_audit(
    conn: sqlite3.Connection,
    *,
    key_id: str,
    channel: str,
    action: str,
    args: dict[str, Any] | None,
    result_count: int | None,
    ok: bool,
    error_code: str = "",
    duration_ms: int = 0,
    hashed_ip: str = "",
    now: int | None = None,
) -> None:
    moment = int(time.time()) if now is None else now
    digest = ""
    if isinstance(args, dict):
        canon = json.dumps(args, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
        digest = hashlib.sha256(canon.encode("utf-8")).hexdigest()[:16]
    conn.execute(
        """
        INSERT INTO audit_log(key_id, channel, action, arg_digest, result_count, ok, error_code, duration_ms, ip_hash, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (key_id, channel, action, digest, result_count, 1 if ok else 0, error_code[:48], int(duration_ms), hashed_ip, moment),
    )
    conn.commit()


class RateLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._buckets: dict[str, deque[int]] = {}

    def check(self, key_id: str, channel: str, now: int | None = None) -> tuple[bool, int]:
        moment = int(time.time()) if now is None else now
        per_min = RATE_INGEST_PER_MIN if channel == "ingest" else RATE_READ_PER_MIN
        per_day = RATE_INGEST_PER_DAY if channel == "ingest" else RATE_READ_PER_DAY
        bucket_key = f"{channel}:{key_id}"
        with self._lock:
            dq = self._buckets.setdefault(bucket_key, deque())
            cutoff_day = moment - 86400
            while dq and dq[0] <= cutoff_day:
                dq.popleft()
            if len(dq) >= per_day:
                return False, max(1, dq[0] + 86400 - moment)
            cutoff_min = moment - 60
            recent = sum(1 for ts in dq if ts > cutoff_min)
            if recent >= per_min:
                return False, 60
            dq.append(moment)
            return True, 0


limiter = RateLimiter()
