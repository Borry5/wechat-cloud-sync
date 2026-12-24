"""Web Admin panel authentication (initial password setup, PBKDF2, TOTP 2FA) & communication keys.

Pure Python stdlib. Mirrors CashFlow admin_auth security defaults:
- PBKDF2-SHA256 600,000 rounds password hashing
- SHA-256 hashed session tokens + per-session CSRF token
- Per-IP login failure rate limiting (8 attempts / 15 min)
- Pure-stdlib RFC 6238 TOTP 2FA
- Communication keys (`wx_comm_...`) stored as SHA-256 hashes only
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import json
import os
import secrets
import sqlite3
import struct
import threading
import time
import urllib.parse
from typing import Any

import auth

PBKDF2_ROUNDS = 600_000
SESSION_TTL = 14 * 24 * 3600
FAIL_WINDOW = 900
FAIL_LIMIT = 8
MIN_PASSWORD_LEN = 10

COMM_KEY_PREFIX = "wx_comm_"
VALID_COMM_SCOPES = frozenset({"ingest", "control", "all"})


class PanelAuthError(Exception):
    def __init__(self, code: str, message: str = "", status: int = 401) -> None:
        self.code = code
        self.message = message or code
        self.status = status
        super().__init__(code)


def _sha256(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def hash_password(password: str, rounds: int = PBKDF2_ROUNDS) -> str:
    salt = secrets.token_bytes(16)
    digest = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), salt, rounds)
    return f"pbkdf2_sha256${rounds}${salt.hex()}${digest.hex()}"


def check_password(password: str, stored: str) -> bool:
    try:
        algo, rounds_s, salt_hex, digest_hex = stored.split("$")
        if algo != "pbkdf2_sha256":
            return False
        got = hashlib.pbkdf2_hmac("sha256", password.encode("utf-8"), bytes.fromhex(salt_hex), int(rounds_s))
        return hmac.compare_digest(got, bytes.fromhex(digest_hex))
    except (ValueError, TypeError):
        return False


def _hotp(secret: bytes, counter: int, digits: int = 6) -> str:
    dg = hmac.new(secret, struct.pack(">Q", counter), hashlib.sha1).digest()
    off = dg[-1] & 0x0F
    code = struct.unpack(">I", dg[off : off + 4])[0] & 0x7FFFFFFF
    return str(code % (10**digits)).zfill(digits)


def totp_ok(secret_b32: str, code: str, now: float | None = None) -> bool:
    if not secret_b32 or not isinstance(code, str) or len(code) != 6 or not code.isdigit():
        return False
    pad = "=" * (-len(secret_b32) % 8)
    try:
        secret = base64.b32decode(secret_b32 + pad, casefold=True)
    except Exception:
        return False
    counter = int((time.time() if now is None else now) // 30)
    return any(hmac.compare_digest(_hotp(secret, counter + d), code) for d in (-1, 0, 1))


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS admin_users (
          id TEXT PRIMARY KEY,
          username TEXT NOT NULL UNIQUE,
          password_hash TEXT NOT NULL,
          totp_secret TEXT,
          totp_pending TEXT,
          totp_enabled INTEGER NOT NULL DEFAULT 0,
          created_at INTEGER NOT NULL,
          updated_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS admin_sessions (
          token_hash TEXT PRIMARY KEY,
          user_id TEXT NOT NULL,
          csrf_token TEXT NOT NULL,
          ip_hash TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL,
          expires_at INTEGER NOT NULL
        );

        CREATE TABLE IF NOT EXISTS comm_keys (
          key_id TEXT PRIMARY KEY,
          label TEXT NOT NULL,
          key_hash TEXT NOT NULL UNIQUE,
          last4 TEXT NOT NULL,
          scope TEXT NOT NULL DEFAULT 'all',
          created_at INTEGER NOT NULL,
          expires_at INTEGER,
          revoked_at INTEGER,
          last_used_at INTEGER,
          use_count INTEGER NOT NULL DEFAULT 0
        );
        """
    )
    conn.execute("INSERT OR IGNORE INTO meta(key, value) VALUES ('require_comm_key', '0')")
    conn.commit()


class PanelLimiter:
    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._fails: dict[str, list[float]] = {}

    def limited(self, ip: str) -> bool:
        now = time.time()
        with self._lock:
            hits = [t for t in self._fails.get(ip, []) if now - t < FAIL_WINDOW]
            self._fails[ip] = hits
            return len(hits) >= FAIL_LIMIT

    def note_fail(self, ip: str) -> None:
        with self._lock:
            self._fails.setdefault(ip, []).append(time.time())

    def clear(self, ip: str) -> None:
        with self._lock:
            self._fails.pop(ip, None)


panel_limiter = PanelLimiter()


def is_setup_required(conn: sqlite3.Connection) -> bool:
    ensure_schema(conn)
    row = conn.execute("SELECT COUNT(*) FROM admin_users").fetchone()
    return int(row[0] or 0) == 0


def _issue_session(conn: sqlite3.Connection, user_id: str, ip_h: str) -> tuple[str, str]:
    token = secrets.token_urlsafe(32)
    csrf = secrets.token_urlsafe(24)
    now = int(time.time())
    conn.execute("DELETE FROM admin_sessions WHERE expires_at < ?", (now,))
    conn.execute(
        "INSERT INTO admin_sessions (token_hash, user_id, csrf_token, ip_hash, created_at, expires_at) VALUES (?, ?, ?, ?, ?, ?)",
        (_sha256(token), user_id, csrf, ip_h, now, now + SESSION_TTL),
    )
    conn.commit()
    return token, csrf


def _verify_bootstrap_credential(conn: sqlite3.Connection, bootstrap_key: str) -> bool:
    cand = (bootstrap_key or "").strip()
    if not cand:
        return False
    env_tok = os.environ.get("WX_MCP_SETUP_TOKEN", "").strip()
    if env_tok and hmac.compare_digest(cand, env_tok):
        return True
    try:
        auth.authenticate(conn, cand, "admin")
        return True
    except auth.AuthError:
        return False


def setup_initial_password(
    conn: sqlite3.Connection,
    *,
    username: str,
    password: str,
    bootstrap_key: str,
    ip: str,
    rounds: int = PBKDF2_ROUNDS,
) -> tuple[dict[str, Any], str]:
    ensure_schema(conn)
    if panel_limiter.limited(ip):
        raise PanelAuthError("slow_down", "尝试过于频繁，请 15 分钟后再试", 429)
    if not is_setup_required(conn):
        raise PanelAuthError("already_initialized", "管理员密码已初始化，请直接登录", 409)
    if not _verify_bootstrap_credential(conn, bootstrap_key):
        panel_limiter.note_fail(ip)
        raise PanelAuthError("invalid_bootstrap_key", "初始化凭据无效（请输入本机同步助手配置中的 Admin Key sk-wx-a-...）", 403)
    uname = (username or "").strip()
    if not (2 <= len(uname) <= 32) or uname.lower() == "root":
        raise PanelAuthError("bad_username", "用户名长度需为 2–32 个字符，且不能为 root", 400)
    if not isinstance(password, str) or len(password) < MIN_PASSWORD_LEN:
        raise PanelAuthError("weak_password", f"密码长度至少需要 {MIN_PASSWORD_LEN} 位", 400)
    now = int(time.time())
    uid = secrets.token_hex(12)
    conn.execute(
        "INSERT INTO admin_users (id, username, password_hash, created_at, updated_at) VALUES (?, ?, ?, ?, ?)",
        (uid, uname, hash_password(password, rounds=rounds), now, now),
    )
    tok, csrf = _issue_session(conn, uid, auth.ip_hash(ip))
    panel_limiter.clear(ip)
    return {"ok": True, "username": uname, "csrf_token": csrf, "totp_enabled": False}, tok


def login(
    conn: sqlite3.Connection,
    *,
    username: str,
    password: str,
    totp: str = "",
    ip: str,
) -> tuple[dict[str, Any], str]:
    ensure_schema(conn)
    if panel_limiter.limited(ip):
        raise PanelAuthError("slow_down", "失败次数过多，请 15 分钟后再试", 429)
    if is_setup_required(conn):
        raise PanelAuthError("setup_required", "请先设置管理员初始密码", 409)
    uname = (username or "").strip()
    row = conn.execute("SELECT * FROM admin_users WHERE username = ?", (uname,)).fetchone()
    if row is None or not check_password(password or "", row["password_hash"]):
        panel_limiter.note_fail(ip)
        raise PanelAuthError("invalid_credentials", "用户名或密码不正确", 401)
    if int(row["totp_enabled"] or 0) == 1:
        if not totp:
            raise PanelAuthError("mfa_required", "请输入 6 位两步验证动态码", 401)
        if not totp_ok(str(row["totp_secret"] or ""), totp.strip()):
            panel_limiter.note_fail(ip)
            raise PanelAuthError("invalid_totp", "动态验证码错误", 401)
    tok, csrf = _issue_session(conn, row["id"], auth.ip_hash(ip))
    panel_limiter.clear(ip)
    return {"ok": True, "username": row["username"], "csrf_token": csrf, "totp_enabled": bool(row["totp_enabled"])}, tok


def session_from_token(conn: sqlite3.Connection, token: str | None) -> dict[str, Any] | None:
    if not token:
        return None
    ensure_schema(conn)
    now = int(time.time())
    row = conn.execute(
        """
        SELECT s.csrf_token, s.expires_at, u.id AS user_id, u.username, u.totp_enabled
        FROM admin_sessions s JOIN admin_users u ON u.id = s.user_id
        WHERE s.token_hash = ? AND s.expires_at > ?
        """,
        (_sha256(token), now),
    ).fetchone()
    if row is None:
        return None
    return dict(row)


def logout(conn: sqlite3.Connection, token: str | None) -> None:
    if not token:
        return
    ensure_schema(conn)
    conn.execute("DELETE FROM admin_sessions WHERE token_hash = ?", (_sha256(token),))
    conn.commit()


def revoke_other_sessions(conn: sqlite3.Connection, user_id: str, keep_token: str) -> int:
    ensure_schema(conn)
    cur = conn.execute(
        "DELETE FROM admin_sessions WHERE user_id = ? AND token_hash != ?",
        (user_id, _sha256(keep_token)),
    )
    conn.commit()
    return cur.rowcount


def change_password(conn: sqlite3.Connection, user_id: str, old_password: str, new_password: str, rounds: int = PBKDF2_ROUNDS) -> None:
    row = conn.execute("SELECT password_hash FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not check_password(old_password or "", row["password_hash"]):
        raise PanelAuthError("invalid_credentials", "当前密码不正确", 403)
    if not isinstance(new_password, str) or len(new_password) < MIN_PASSWORD_LEN:
        raise PanelAuthError("weak_password", f"新密码至少需要 {MIN_PASSWORD_LEN} 位", 400)
    conn.execute(
        "UPDATE admin_users SET password_hash = ?, updated_at = ? WHERE id = ?",
        (hash_password(new_password, rounds=rounds), int(time.time()), user_id),
    )
    conn.commit()


def totp_begin(conn: sqlite3.Connection, user_id: str, username: str) -> dict[str, str]:
    raw = secrets.token_bytes(20)
    b32 = base64.b32encode(raw).decode("ascii").rstrip("=")
    conn.execute("UPDATE admin_users SET totp_pending = ?, updated_at = ? WHERE id = ?", (b32, int(time.time()), user_id))
    conn.commit()
    label = urllib.parse.quote(f"WeChatSync:{username}")
    issuer = urllib.parse.quote(os.environ.get("WX_MCP_TOTP_ISSUER", "wechat-mcp").strip() or "wechat-mcp")
    uri = f"otpauth://totp/{label}?secret={b32}&issuer={issuer}&digits=6&period=30"
    return {"secret": b32, "otpauth_uri": uri}


def totp_confirm(conn: sqlite3.Connection, user_id: str, code: str) -> bool:
    row = conn.execute("SELECT totp_pending FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not row["totp_pending"]:
        raise PanelAuthError("no_pending_totp", "请先点击生成两步验证密钥", 400)
    if not totp_ok(str(row["totp_pending"]), (code or "").strip()):
        raise PanelAuthError("invalid_totp", "动态验证码校验失败，请确认设备时间同步", 400)
    conn.execute(
        "UPDATE admin_users SET totp_secret = totp_pending, totp_pending = NULL, totp_enabled = 1, updated_at = ? WHERE id = ?",
        (int(time.time()), user_id),
    )
    conn.commit()
    return True


def totp_disable(conn: sqlite3.Connection, user_id: str, password: str) -> bool:
    row = conn.execute("SELECT password_hash FROM admin_users WHERE id = ?", (user_id,)).fetchone()
    if row is None or not check_password(password or "", row["password_hash"]):
        raise PanelAuthError("invalid_credentials", "需要验证当前登录密码", 403)
    conn.execute(
        "UPDATE admin_users SET totp_secret = NULL, totp_pending = NULL, totp_enabled = 0, updated_at = ? WHERE id = ?",
        (int(time.time()), user_id),
    )
    conn.commit()
    return True


# ─── Communication Keys (`wx_comm_...`) ─────────────────────────────────────

def is_comm_key_required(conn: sqlite3.Connection) -> bool:
    row = conn.execute("SELECT value FROM meta WHERE key = 'require_comm_key'").fetchone()
    return bool(row and str(row[0]) == "1")


def set_comm_key_required(conn: sqlite3.Connection, required: bool) -> bool:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES ('require_comm_key', ?) ON CONFLICT(key) DO UPDATE SET value = excluded.value",
        ("1" if required else "0",),
    )
    conn.commit()
    return required


def create_comm_key(conn: sqlite3.Connection, *, label: str, scope: str = "all", ttl_days: int = 0, now: int | None = None) -> dict[str, Any]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    sc = (scope or "all").strip()
    if sc not in VALID_COMM_SCOPES:
        raise PanelAuthError("bad_scope", "通信密钥权限需为 ingest / control / all", 400)
    clean_label = (label or "comm-key").strip()[:48] or "comm-key"
    plain = COMM_KEY_PREFIX + secrets.token_urlsafe(28)
    kid = "wxc_" + secrets.token_hex(6)
    expires_at = None if ttl_days <= 0 else moment + int(ttl_days) * 86400
    conn.execute(
        """
        INSERT INTO comm_keys (key_id, label, key_hash, last4, scope, created_at, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (kid, clean_label, _sha256(plain), plain[-4:], sc, moment, expires_at),
    )
    conn.commit()
    return {
        "key_id": kid,
        "label": clean_label,
        "last4": plain[-4:],
        "scope": sc,
        "created_at": moment,
        "expires_at": expires_at,
        "secret": plain,  # shown ONCE
    }


def list_comm_keys(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT key_id, label, last4, scope, created_at, expires_at, revoked_at, last_used_at, use_count FROM comm_keys ORDER BY created_at DESC"
    ).fetchall()
    return [dict(r) for r in rows]


def revoke_comm_key(conn: sqlite3.Connection, key_id: str, now: int | None = None) -> bool:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    cur = conn.execute("UPDATE comm_keys SET revoked_at = ? WHERE key_id = ? AND revoked_at IS NULL", (moment, key_id))
    conn.commit()
    return cur.rowcount > 0


def verify_comm_key(conn: sqlite3.Connection, plain: str | None, required_scope: str, now: int | None = None) -> dict[str, Any]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    tok = (plain or "").strip()
    if not tok:
        raise PanelAuthError("missing_comm_key", "已启用通信密钥校验，请在请求头附带 X-Comm-Key", 401)
    kh = _sha256(tok)
    row = conn.execute("SELECT * FROM comm_keys WHERE key_hash = ?", (kh,)).fetchone()
    if row is None or not hmac.compare_digest(str(row["key_hash"]), kh):
        raise PanelAuthError("invalid_comm_key", "通信密钥无效", 401)
    if row["revoked_at"] is not None:
        raise PanelAuthError("revoked_comm_key", "通信密钥已吊销", 401)
    if row["expires_at"] is not None and int(row["expires_at"]) <= moment:
        raise PanelAuthError("expired_comm_key", "通信密钥已过期", 401)
    if row["scope"] != "all" and row["scope"] != required_scope:
        raise PanelAuthError("insufficient_comm_scope", "通信密钥权限不足", 403)
    conn.execute("UPDATE comm_keys SET last_used_at = ?, use_count = use_count + 1 WHERE key_id = ?", (moment, row["key_id"]))
    conn.commit()
    return {"key_id": row["key_id"], "label": row["label"], "scope": row["scope"]}
