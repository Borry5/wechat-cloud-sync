"""OAuth 2.1 authorization server & protected-resource support for wechat-mcp (pure stdlib).

Implements RFC 9728 (protected resource metadata), RFC 8414 (authorization server metadata),
RFC 7591 (dynamic client registration), PKCE S256, replay-protected auth codes,
refresh token rotation, and 6-digit pairing codes modeled after CashFlow MCP OAuth.
"""

from __future__ import annotations

import base64
import hashlib
import hmac
import html
import json
import os
import re
import secrets
import sqlite3
import time
import urllib.parse
from typing import Any

import auth

ACCESS_TOKEN_PREFIX = "wx_oa_"
REFRESH_TOKEN_PREFIX = "wx_or_"
AUTH_CODE_PREFIX = "wx_code_"
ACCESS_TOKEN_TTL = 3600
REFRESH_TOKEN_TTL = 90 * 86400
AUTH_CODE_TTL = 300
CSRF_TTL = 900
PAIR_CODE_TTL = 300
DCR_PER_HOUR_PER_IP = 30

DEFAULT_SCOPE = "read"
SUPPORTED_SCOPES = ("read",)

OAUTH_CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Expose-Headers": "WWW-Authenticate",
    "Cache-Control": "no-store",
}

_SCHEME_RE = re.compile(r"^[a-zA-Z][a-zA-Z0-9+.-]*$")
_PKCE_CHALLENGE_RE = re.compile(r"^[A-Za-z0-9_-]{43,128}$")
_PKCE_VERIFIER_RE = re.compile(r"^[A-Za-z0-9\-._~]{43,128}$")
_ALLOWED_AUTH_METHODS = frozenset({"none", "client_secret_post", "client_secret_basic"})
_DISALLOWED_SCHEMES = frozenset({"javascript", "data", "file", "vbscript", "about", "blob"})
_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


class OAuthError(Exception):
    def __init__(self, error: str, description: str = "", status: int = 400) -> None:
        self.error = error
        self.description = description or error
        self.status = status
        super().__init__(f"{error}: {self.description}")


def public_base() -> str:
    env_url = os.environ.get("WX_MCP_PUBLIC_URL", "").strip()
    if env_url:
        return env_url.rstrip("/")
    host = os.environ.get("WX_MCP_HOST", "127.0.0.1").strip() or "127.0.0.1"
    port = os.environ.get("WX_MCP_PORT", "8788").strip() or "8788"
    return f"http://{host}:{port}"


def docs_url() -> str:
    return os.environ.get("WX_MCP_DOCS_URL", "https://github.com/Borry5/wechat-cloud-sync#readme")


def resource_url() -> str:
    return f"{public_base()}/mcp"


def resource_metadata_url() -> str:
    return f"{public_base()}/.well-known/oauth-protected-resource"


def _hash(val: str) -> str:
    return hashlib.sha256(val.encode("utf-8")).hexdigest()


def _pkce_s256(verifier: str) -> str:
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


def ensure_schema(conn: sqlite3.Connection) -> None:
    conn.executescript(
        """
        CREATE TABLE IF NOT EXISTS oauth_clients (
          client_id TEXT PRIMARY KEY,
          client_secret_hash TEXT,
          client_name TEXT NOT NULL,
          redirect_uris TEXT NOT NULL,
          auth_method TEXT NOT NULL,
          created_ip_hash TEXT NOT NULL DEFAULT '',
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_oauth_clients_ip ON oauth_clients(created_ip_hash, created_at);

        CREATE TABLE IF NOT EXISTS oauth_csrf (
          nonce_hash TEXT PRIMARY KEY,
          client_id TEXT NOT NULL,
          redirect_uri TEXT NOT NULL,
          code_challenge TEXT NOT NULL,
          state TEXT,
          scope TEXT NOT NULL,
          resource TEXT NOT NULL,
          expires_at INTEGER NOT NULL,
          consumed_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS oauth_codes (
          code_hash TEXT PRIMARY KEY,
          client_id TEXT NOT NULL,
          source_key_id TEXT,
          redirect_uri TEXT NOT NULL,
          code_challenge TEXT NOT NULL,
          scope TEXT NOT NULL,
          resource TEXT NOT NULL,
          expires_at INTEGER NOT NULL,
          consumed_at INTEGER
        );

        CREATE TABLE IF NOT EXISTS oauth_tokens (
          token_id TEXT PRIMARY KEY,
          access_hash TEXT NOT NULL UNIQUE,
          refresh_hash TEXT NOT NULL UNIQUE,
          auth_code_hash TEXT NOT NULL,
          client_id TEXT NOT NULL,
          client_name TEXT NOT NULL,
          source_key_id TEXT,
          scope TEXT NOT NULL,
          resource TEXT NOT NULL,
          access_expires_at INTEGER NOT NULL,
          refresh_expires_at INTEGER NOT NULL,
          revoked_at INTEGER,
          last_used_at INTEGER,
          use_count INTEGER NOT NULL DEFAULT 0,
          created_at INTEGER NOT NULL
        );
        CREATE INDEX IF NOT EXISTS idx_oauth_tokens_code ON oauth_tokens(auth_code_hash);
        CREATE INDEX IF NOT EXISTS idx_oauth_tokens_src ON oauth_tokens(source_key_id);

        CREATE TABLE IF NOT EXISTS oauth_pair_codes (
          code_hash TEXT PRIMARY KEY,
          label TEXT NOT NULL DEFAULT 'pair',
          expires_at INTEGER NOT NULL,
          consumed_at INTEGER,
          created_at INTEGER NOT NULL
        );
        """
    )


def protected_resource_metadata() -> dict[str, Any]:
    iss = public_base()
    return {
        "resource": resource_url(),
        "authorization_servers": [iss],
        "scopes_supported": list(SUPPORTED_SCOPES),
        "bearer_methods_supported": ["header"],
        "resource_name": "微信云同步助手 MCP",
        "resource_documentation": docs_url(),
    }


def authorization_server_metadata() -> dict[str, Any]:
    iss = public_base()
    return {
        "issuer": iss,
        "authorization_endpoint": f"{iss}/oauth/authorize",
        "token_endpoint": f"{iss}/oauth/token",
        "registration_endpoint": f"{iss}/oauth/register",
        "revocation_endpoint": f"{iss}/oauth/revoke",
        "response_types_supported": ["code"],
        "response_modes_supported": ["query"],
        "grant_types_supported": ["authorization_code", "refresh_token"],
        "token_endpoint_auth_methods_supported": ["none", "client_secret_post", "client_secret_basic"],
        "code_challenge_methods_supported": ["S256"],
        "scopes_supported": list(SUPPORTED_SCOPES),
        "client_id_metadata_document_supported": False,
        "service_documentation": docs_url(),
    }


def _validate_redirect_uri(raw: object) -> str:
    if not isinstance(raw, str):
        raise OAuthError("invalid_redirect_uri", "redirect_uri must be a string", 400)
    uri = raw.strip()
    if not uri or len(uri) > 1024 or any(ord(ch) < 32 or ch.isspace() for ch in uri):
        raise OAuthError("invalid_redirect_uri", "invalid redirect_uri characters", 400)
    if "#" in uri:
        raise OAuthError("invalid_redirect_uri", "redirect_uri must not contain fragment", 400)
    parsed = urllib.parse.urlsplit(uri)
    scheme = (parsed.scheme or "").lower()
    if not scheme or not _SCHEME_RE.match(scheme) or scheme in _DISALLOWED_SCHEMES:
        raise OAuthError("invalid_redirect_uri", "unsupported redirect_uri scheme", 400)
    if scheme == "https":
        if not parsed.hostname:
            raise OAuthError("invalid_redirect_uri", "https redirect_uri missing host", 400)
        return uri
    if scheme == "http":
        if (parsed.hostname or "").lower() not in _LOOPBACK_HOSTS:
            raise OAuthError("invalid_redirect_uri", "http redirect_uri allowed only on loopback", 400)
        return uri
    if not parsed.netloc and not parsed.path:
        raise OAuthError("invalid_redirect_uri", "invalid custom scheme redirect_uri", 400)
    return uri


def _normalize_resource(raw: object) -> str:
    res = resource_url()
    iss = public_base()
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return res
    if not isinstance(raw, str):
        raise OAuthError("invalid_target", "resource must be a string", 400)
    cleaned = raw.strip().rstrip("/")
    if cleaned in (res.rstrip("/"), iss.rstrip("/")):
        return res
    raise OAuthError("invalid_target", "resource mismatch", 400)


def _normalize_scope(raw: object) -> str:
    if raw is None or (isinstance(raw, str) and not raw.strip()):
        return DEFAULT_SCOPE
    if not isinstance(raw, str):
        raise OAuthError("invalid_scope", "scope must be a string", 400)
    tokens = [p for p in raw.strip().split() if p]
    if not tokens:
        return DEFAULT_SCOPE
    if any(t in ("write", "admin", "delete", "ingest") for t in tokens):
        raise OAuthError("invalid_scope", "only read scope is supported", 400)
    valid = [t for t in tokens if t in SUPPORTED_SCOPES]
    return " ".join(valid) if valid else DEFAULT_SCOPE


def _build_redirect(redirect_uri: str, params: dict[str, str | None]) -> str:
    parts = urllib.parse.urlsplit(redirect_uri)
    existing = urllib.parse.parse_qsl(parts.query, keep_blank_values=True)
    for k, v in params.items():
        if v is not None and v != "":
            existing.append((k, v))
    return urllib.parse.urlunsplit((parts.scheme, parts.netloc, parts.path, urllib.parse.urlencode(existing), ""))


def _issue_csrf(
    conn: sqlite3.Connection,
    *,
    client_id: str,
    redirect_uri: str,
    code_challenge: str,
    state: str | None,
    scope: str,
    resource: str,
    now: int,
) -> str:
    nonce = secrets.token_urlsafe(24)
    conn.execute(
        """
        INSERT INTO oauth_csrf (nonce_hash, client_id, redirect_uri, code_challenge, state, scope, resource, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (_hash(nonce), client_id, redirect_uri, code_challenge, state, scope, resource, now + CSRF_TTL),
    )
    conn.commit()
    return nonce


def register_client(conn: sqlite3.Connection, body: object, *, ip_hash: str, now: int | None = None) -> dict[str, Any]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    if not isinstance(body, dict):
        raise OAuthError("invalid_client_metadata", "request body must be a JSON object", 400)
    recent = conn.execute(
        "SELECT COUNT(*) FROM oauth_clients WHERE created_ip_hash = ? AND created_at >= ?",
        (ip_hash or "", moment - 3600),
    ).fetchone()[0]
    if recent >= DCR_PER_HOUR_PER_IP:
        raise OAuthError("too_many_requests", "client registration rate limit exceeded", 429)

    raw_uris = body.get("redirect_uris")
    if not isinstance(raw_uris, list) or not raw_uris or len(raw_uris) > 10:
        raise OAuthError("invalid_redirect_uri", "redirect_uris must be a non-empty list (max 10)", 400)
    redirect_uris = [_validate_redirect_uri(u) for u in raw_uris]

    raw_name = body.get("client_name")
    client_name = (raw_name.strip()[:80] if isinstance(raw_name, str) and raw_name.strip() else "AI 助手")

    auth_method = body.get("token_endpoint_auth_method") or "none"
    if not isinstance(auth_method, str) or auth_method not in _ALLOWED_AUTH_METHODS:
        raise OAuthError("invalid_client_metadata", "unsupported token_endpoint_auth_method", 400)

    client_id = f"wx_cid_{secrets.token_urlsafe(16)}"
    client_secret: str | None = None
    secret_hash: str | None = None
    if auth_method != "none":
        client_secret = f"wx_cs_{secrets.token_urlsafe(24)}"
        secret_hash = _hash(client_secret)

    conn.execute(
        """
        INSERT INTO oauth_clients (client_id, client_secret_hash, client_name, redirect_uris, auth_method, created_ip_hash, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?)
        """,
        (client_id, secret_hash, client_name, json.dumps(redirect_uris), auth_method, ip_hash or "", moment),
    )
    conn.commit()
    payload: dict[str, Any] = {
        "client_id": client_id,
        "client_id_issued_at": moment,
        "client_name": client_name,
        "redirect_uris": redirect_uris,
        "grant_types": ["authorization_code", "refresh_token"],
        "response_types": ["code"],
        "token_endpoint_auth_method": auth_method,
    }
    if client_secret is not None:
        payload["client_secret"] = client_secret
        payload["client_secret_expires_at"] = 0
    return payload


def resolve_client(conn: sqlite3.Connection, client_id: str) -> dict[str, Any] | None:
    ensure_schema(conn)
    row = conn.execute(
        "SELECT client_id, client_secret_hash, client_name, redirect_uris, auth_method FROM oauth_clients WHERE client_id = ?",
        ((client_id or "").strip(),),
    ).fetchone()
    if row is None:
        return None
    return {
        "client_id": row["client_id"],
        "client_secret_hash": row["client_secret_hash"],
        "client_name": row["client_name"],
        "redirect_uris": json.loads(row["redirect_uris"]),
        "auth_method": row["auth_method"],
    }


def create_pair_code(conn: sqlite3.Connection, label: str = "AI 授权配对", now: int | None = None) -> dict[str, Any]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    conn.execute("DELETE FROM oauth_pair_codes WHERE expires_at < ?", (moment,))
    code = f"{secrets.randbelow(1_000_000):06d}"
    expires_at = moment + PAIR_CODE_TTL
    conn.execute(
        "INSERT OR REPLACE INTO oauth_pair_codes (code_hash, label, expires_at, consumed_at, created_at) VALUES (?, ?, ?, NULL, ?)",
        (_hash(code), (label or "AI 授权配对")[:48], expires_at, moment),
    )
    conn.commit()
    return {"pair_code": code, "expires_in": PAIR_CODE_TTL, "expires_at": expires_at}


def begin_authorize(conn: sqlite3.Connection, params: dict[str, str], now: int | None = None) -> tuple[int, str]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    client_id = (params.get("client_id") or "").strip()
    redirect_uri = (params.get("redirect_uri") or "").strip()
    if not client_id or not redirect_uri:
        return 400, render_error_html("授权参数不完整", "缺少 client_id 或 redirect_uri，请从 AI 客户端重新发起连接。")
    client = resolve_client(conn, client_id)
    if client is None:
        return 400, render_error_html("未注册的客户端", "找不到对应的 client_id，请让 AI 客户端重新执行动态注册。")
    if redirect_uri not in client["redirect_uris"]:
        return 400, render_error_html("回调地址不匹配", "redirect_uri 不在已登记的允许列表中，已拒绝授权。")
    if (params.get("response_type") or "").strip() != "code":
        return 400, render_error_html("不支持的授权方式", "仅支持 OAuth 2.1 authorization_code 模式。")
    method = (params.get("code_challenge_method") or "").strip()
    challenge = (params.get("code_challenge") or "").strip()
    if method != "S256" or not _PKCE_CHALLENGE_RE.match(challenge):
        return 400, render_error_html("缺少有效的 PKCE 参数", "OAuth 2.1 必须提供 code_challenge_method=S256 与合法 code_challenge。")
    try:
        resource = _normalize_resource(params.get("resource"))
        scope = _normalize_scope(params.get("scope"))
    except OAuthError as exc:
        return exc.status, render_error_html("请求的权限或资源无效", exc.description)

    csrf = _issue_csrf(
        conn,
        client_id=client_id,
        redirect_uri=redirect_uri,
        code_challenge=challenge,
        state=params.get("state"),
        scope=scope,
        resource=resource,
        now=moment,
    )
    return 200, render_authorize_html(client_name=client["client_name"], csrf_nonce=csrf, scope=scope)


def complete_authorize(conn: sqlite3.Connection, form: dict[str, str], now: int | None = None) -> tuple[str, int, str]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    csrf_token = (form.get("csrf_token") or "").strip()
    if not csrf_token:
        return "html", 400, render_error_html("授权会话无效", "缺少表单令牌，请返回 AI 客户端重新发起授权。")
    csrf_hash = _hash(csrf_token)
    row = conn.execute("SELECT * FROM oauth_csrf WHERE nonce_hash = ?", (csrf_hash,)).fetchone()
    if row is None or row["consumed_at"] is not None or row["expires_at"] <= moment:
        return "html", 400, render_error_html("授权页面已过期", "该授权请求已使用或超时失效，请返回 AI 客户端重试。")
    conn.execute("UPDATE oauth_csrf SET consumed_at = ? WHERE nonce_hash = ?", (moment, csrf_hash))
    conn.commit()

    redirect_uri = row["redirect_uri"]
    state = row["state"]
    if (form.get("action") or "").strip() == "deny":
        return "redirect", 302, _build_redirect(redirect_uri, {"error": "access_denied", "state": state})

    client = resolve_client(conn, row["client_id"])
    client_name = client["client_name"] if client else "AI 助手"
    credential = (form.get("credential") or "").strip()
    source_key_id: str | None = None
    err_msg: str | None = None

    if not credential:
        err_msg = "请输入只读 Key（sk-wx-r-...）或 6 位数字配对码。"
    elif credential.startswith(auth.KEY_PREFIX_READ) or credential.startswith(auth.KEY_PREFIX_ADMIN):
        try:
            ctx = auth.authenticate(conn, credential, "read", now=moment)
            source_key_id = ctx["key_id"]
        except auth.AuthError as exc:
            err_msg = {
                "revoked_token": "这把 Key 已被吊销，请重新生成。",
                "expired_token": "这把 Key 已过期，请重新生成。",
                "insufficient_scope": "这把 Key 没有 read 读取权限。",
            }.get(exc.code, "Key 无效，请核对是否完整复制。")
    elif len(credential) == 6 and credential.isdigit():
        ph = _hash(credential)
        prow = conn.execute("SELECT * FROM oauth_pair_codes WHERE code_hash = ?", (ph,)).fetchone()
        if prow is None or prow["consumed_at"] is not None or prow["expires_at"] <= moment:
            err_msg = "配对码无效或已过期，请在桌面助手或管理后台重新生成。"
        else:
            conn.execute("UPDATE oauth_pair_codes SET consumed_at = ? WHERE code_hash = ?", (moment, ph))
            conn.commit()
    else:
        err_msg = "格式不正确：请粘贴 sk-wx-r- 开头的只读 Key 或 6 位数字配对码。"

    if err_msg is not None:
        fresh_csrf = _issue_csrf(
            conn,
            client_id=row["client_id"],
            redirect_uri=redirect_uri,
            code_challenge=row["code_challenge"],
            state=state,
            scope=row["scope"],
            resource=row["resource"],
            now=moment,
        )
        return "html", 400, render_authorize_html(client_name=client_name, csrf_nonce=fresh_csrf, scope=row["scope"], error_message=err_msg)

    code = f"{AUTH_CODE_PREFIX}{secrets.token_urlsafe(24)}"
    conn.execute(
        """
        INSERT INTO oauth_codes (code_hash, client_id, source_key_id, redirect_uri, code_challenge, scope, resource, expires_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (_hash(code), row["client_id"], source_key_id, redirect_uri, row["code_challenge"], row["scope"], row["resource"], moment + AUTH_CODE_TTL),
    )
    conn.commit()
    return "redirect", 302, _build_redirect(redirect_uri, {"code": code, "state": state})


def _parse_basic_auth(header: str | None) -> tuple[str | None, str | None]:
    if not header or not header.strip().lower().startswith("basic "):
        return None, None
    try:
        decoded = base64.b64decode(header.strip()[6:].strip(), validate=True).decode("utf-8")
    except Exception:
        raise OAuthError("invalid_client", "invalid basic auth encoding", 401) from None
    if ":" not in decoded:
        raise OAuthError("invalid_client", "invalid basic auth format", 401)
    cid, secret = decoded.split(":", 1)
    return urllib.parse.unquote_plus(cid), urllib.parse.unquote_plus(secret)


def _auth_client(conn: sqlite3.Connection, params: dict[str, str], authorization_header: str | None) -> dict[str, Any]:
    bid, bsec = _parse_basic_auth(authorization_header)
    pid = (params.get("client_id") or "").strip() or None
    if bid and pid and bid != pid:
        raise OAuthError("invalid_client", "mismatched client_id", 401)
    cid = bid or pid
    if not cid:
        raise OAuthError("invalid_client", "missing client_id", 401)
    client = resolve_client(conn, cid)
    if client is None:
        raise OAuthError("invalid_client", "unknown client_id", 401)
    method = client["auth_method"]
    if method == "none":
        return client
    presented = bsec if method == "client_secret_basic" else params.get("client_secret")
    if not presented or not client["client_secret_hash"] or not hmac.compare_digest(_hash(presented), client["client_secret_hash"]):
        raise OAuthError("invalid_client", "client authentication failed", 401)
    return client


def _mint_pair(
    conn: sqlite3.Connection,
    *,
    auth_code_hash: str,
    client_id: str,
    client_name: str,
    source_key_id: str | None,
    scope: str,
    resource: str,
    now: int,
) -> dict[str, Any]:
    token_id = f"wxot_{secrets.token_urlsafe(10)}"
    access_token = f"{ACCESS_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    refresh_token = f"{REFRESH_TOKEN_PREFIX}{secrets.token_urlsafe(32)}"
    conn.execute(
        """
        INSERT INTO oauth_tokens
          (token_id, access_hash, refresh_hash, auth_code_hash, client_id, client_name, source_key_id,
           scope, resource, access_expires_at, refresh_expires_at, created_at)
        VALUES (?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?, ?)
        """,
        (token_id, _hash(access_token), _hash(refresh_token), auth_code_hash, client_id, client_name, source_key_id, scope, resource, now + ACCESS_TOKEN_TTL, now + REFRESH_TOKEN_TTL, now),
    )
    conn.commit()
    return {
        "access_token": access_token,
        "token_type": "Bearer",
        "expires_in": ACCESS_TOKEN_TTL,
        "refresh_token": refresh_token,
        "scope": scope,
    }


def exchange_token(conn: sqlite3.Connection, params: dict[str, str], authorization_header: str | None = None, now: int | None = None) -> dict[str, Any]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    grant = (params.get("grant_type") or "").strip()
    if grant not in ("authorization_code", "refresh_token"):
        raise OAuthError("unsupported_grant_type", "unsupported grant_type", 400)
    client = _auth_client(conn, params, authorization_header)

    if grant == "authorization_code":
        code = (params.get("code") or "").strip()
        redirect_uri = (params.get("redirect_uri") or "").strip()
        verifier = (params.get("code_verifier") or "").strip()
        if not code or not redirect_uri or not verifier:
            raise OAuthError("invalid_request", "code, redirect_uri, and code_verifier are required", 400)
        if not _PKCE_VERIFIER_RE.match(verifier):
            raise OAuthError("invalid_grant", "invalid code_verifier", 400)
        ch = _hash(code)
        row = conn.execute("SELECT * FROM oauth_codes WHERE code_hash = ?", (ch,)).fetchone()
        if row is None:
            raise OAuthError("invalid_grant", "invalid authorization code", 400)
        if row["consumed_at"] is not None:
            conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE auth_code_hash = ? AND revoked_at IS NULL", (moment, ch))
            conn.commit()
            raise OAuthError("invalid_grant", "authorization code already used", 400)
        if row["expires_at"] <= moment:
            raise OAuthError("invalid_grant", "authorization code expired", 400)
        if row["client_id"] != client["client_id"] or row["redirect_uri"] != redirect_uri:
            raise OAuthError("invalid_grant", "client_id or redirect_uri mismatch", 400)
        if not hmac.compare_digest(_pkce_s256(verifier), row["code_challenge"]):
            raise OAuthError("invalid_grant", "PKCE verification failed", 400)
        if params.get("resource") and _normalize_resource(params.get("resource")) != row["resource"]:
            raise OAuthError("invalid_target", "resource mismatch", 400)
        conn.execute("UPDATE oauth_codes SET consumed_at = ? WHERE code_hash = ?", (moment, ch))
        return _mint_pair(
            conn,
            auth_code_hash=ch,
            client_id=client["client_id"],
            client_name=client["client_name"],
            source_key_id=row["source_key_id"],
            scope=row["scope"],
            resource=row["resource"],
            now=moment,
        )

    rt = (params.get("refresh_token") or "").strip()
    if not rt:
        raise OAuthError("invalid_request", "missing refresh_token", 400)
    row = conn.execute("SELECT * FROM oauth_tokens WHERE refresh_hash = ?", (_hash(rt),)).fetchone()
    if row is None or row["revoked_at"] is not None or row["refresh_expires_at"] <= moment:
        raise OAuthError("invalid_grant", "invalid or expired refresh_token", 400)
    if row["client_id"] != client["client_id"]:
        raise OAuthError("invalid_grant", "refresh_token client mismatch", 400)
    if row["source_key_id"]:
        krow = conn.execute("SELECT revoked_at, expires_at FROM api_keys WHERE key_id = ?", (row["source_key_id"],)).fetchone()
        if krow is None or krow["revoked_at"] is not None or (krow["expires_at"] is not None and krow["expires_at"] <= moment):
            raise OAuthError("invalid_grant", "backing API key revoked or expired", 400)
    conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE token_id = ?", (moment, row["token_id"]))
    return _mint_pair(
        conn,
        auth_code_hash=row["auth_code_hash"],
        client_id=row["client_id"],
        client_name=row["client_name"],
        source_key_id=row["source_key_id"],
        scope=row["scope"],
        resource=row["resource"],
        now=moment,
    )


def revoke_token(conn: sqlite3.Connection, token: str, now: int | None = None) -> None:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    plain = (token or "").strip()
    if not plain:
        return
    dg = _hash(plain)
    conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE (access_hash = ? OR refresh_hash = ?) AND revoked_at IS NULL", (moment, dg, dg))
    conn.commit()


def revoke_token_by_id(conn: sqlite3.Connection, token_id: str, now: int | None = None) -> bool:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    cur = conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE token_id = ? AND revoked_at IS NULL", (moment, token_id))
    conn.commit()
    return cur.rowcount > 0


def revoke_by_source_key(conn: sqlite3.Connection, key_id: str, now: int | None = None) -> int:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    cur = conn.execute("UPDATE oauth_tokens SET revoked_at = ? WHERE source_key_id = ? AND revoked_at IS NULL", (moment, key_id))
    conn.commit()
    return cur.rowcount


def authenticate_access_token(conn: sqlite3.Connection, token: str, now: int | None = None) -> dict[str, Any]:
    ensure_schema(conn)
    moment = int(time.time()) if now is None else int(now)
    plain = (token or "").strip()
    if not plain.startswith(ACCESS_TOKEN_PREFIX):
        raise auth.AuthError("invalid_token", 401)
    row = conn.execute(
        "SELECT token_id, client_id, client_name, source_key_id, scope, access_expires_at, revoked_at FROM oauth_tokens WHERE access_hash = ?",
        (_hash(plain),),
    ).fetchone()
    if row is None:
        raise auth.AuthError("invalid_token", 401)
    if row["revoked_at"] is not None:
        raise auth.AuthError("revoked_token", 401)
    if row["access_expires_at"] <= moment:
        raise auth.AuthError("expired_token", 401)
    if row["source_key_id"]:
        krow = conn.execute("SELECT revoked_at, expires_at FROM api_keys WHERE key_id = ?", (row["source_key_id"],)).fetchone()
        if krow is None or krow["revoked_at"] is not None:
            raise auth.AuthError("revoked_token", 401)
        if krow["expires_at"] is not None and krow["expires_at"] <= moment:
            raise auth.AuthError("expired_token", 401)
    return {
        "key_id": row["token_id"],
        "label": f"OAuth:{row['client_name']}",
        "last4": "oa",
        "scopes": [p for p in (row["scope"] or DEFAULT_SCOPE).split() if p],
        "auth_type": "oauth",
    }


def touch_token(conn: sqlite3.Connection, token_id: str, now: int | None = None) -> None:
    moment = int(time.time()) if now is None else int(now)
    conn.execute("UPDATE oauth_tokens SET last_used_at = ?, use_count = use_count + 1 WHERE token_id = ?", (moment, token_id))
    conn.commit()


def list_clients(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ensure_schema(conn)
    rows = conn.execute(
        "SELECT client_id, client_name, redirect_uris, auth_method, created_at FROM oauth_clients ORDER BY created_at DESC LIMIT 100"
    ).fetchall()
    return [
        {
            "client_id": r["client_id"],
            "client_name": r["client_name"],
            "redirect_uris": json.loads(r["redirect_uris"]),
            "auth_method": r["auth_method"],
            "created_at": r["created_at"],
        }
        for r in rows
    ]


def list_tokens(conn: sqlite3.Connection) -> list[dict[str, Any]]:
    ensure_schema(conn)
    rows = conn.execute(
        """
        SELECT token_id, client_id, client_name, source_key_id, scope, access_expires_at,
               refresh_expires_at, revoked_at, last_used_at, use_count, created_at
        FROM oauth_tokens ORDER BY created_at DESC LIMIT 100
        """
    ).fetchall()
    return [dict(r) for r in rows]


def render_error_html(title: str, detail: str) -> str:
    safe_title = html.escape(title)
    safe_detail = html.escape(detail)
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>{safe_title} · 微信云同步助手</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin:0; font-family:-apple-system,"PingFang SC",sans-serif; background:#f4f0e8; color:#1f1a17; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:20px; box-sizing:border-box; }}
  @media (prefers-color-scheme: dark) {{ body {{ background:#0b0f19; color:#f1f5f9; }} .card {{ background:#111827 !important; border-color:rgba(255,255,255,.12) !important; }} .muted {{ color:#94a3b8 !important; }} }}
  .card {{ width:100%; max-width:430px; background:#fffdf8; border:1px solid #e4d9cc; border-radius:20px; padding:28px 24px; box-shadow:0 12px 32px rgba(0,0,0,.07); }}
  h1 {{ font-size:19px; margin:0 0 10px; }} .muted {{ color:#5e564e; font-size:14px; line-height:1.65; margin:0; }}
</style></head><body><main class="card"><h1>{safe_title}</h1><p class="muted">{safe_detail}</p></main></body></html>"""


def render_authorize_html(*, client_name: str, csrf_nonce: str, scope: str, error_message: str | None = None) -> str:
    safe_client = html.escape(client_name)
    safe_csrf = html.escape(csrf_nonce)
    safe_scope = html.escape(scope)
    err_html = f'<div class="err">{html.escape(error_message)}</div>' if error_message else ""
    action_url = html.escape(f"{public_base()}/oauth/authorize")
    return f"""<!DOCTYPE html>
<html lang="zh-CN"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width,initial-scale=1">
<title>授权接入 · 微信云同步助手 MCP</title>
<style>
  :root {{ color-scheme: light dark; }}
  body {{ margin:0; font-family:-apple-system,"PingFang SC",sans-serif; background:#f4f0e8; color:#1f1a17; min-height:100vh; display:flex; align-items:center; justify-content:center; padding:20px; box-sizing:border-box; }}
  @media (prefers-color-scheme: dark) {{
    body {{ background:#0b0f19; color:#f1f5f9; }}
    .card {{ background:#111827 !important; border-color:rgba(255,255,255,.12) !important; }}
    .scope-box {{ background:rgba(255,255,255,.05) !important; }}
    input {{ background:#070b14 !important; color:#f1f5f9 !important; border-color:rgba(255,255,255,.18) !important; }}
    .btn-cancel {{ background:rgba(255,255,255,.08) !important; color:#f1f5f9 !important; }}
    .muted {{ color:#94a3b8 !important; }}
  }}
  .card {{ width:100%; max-width:450px; background:#fffdf8; border:1px solid #e4d9cc; border-radius:22px; padding:26px 24px; box-shadow:0 14px 36px rgba(0,0,0,.08); }}
  .head {{ display:flex; align-items:center; gap:14px; margin-bottom:16px; }}
  .ico {{ width:48px; height:48px; border-radius:12px; background:linear-gradient(135deg,#0ea5e9,#10b981); display:flex; align-items:center; justify-content:center; font-size:24px; flex-shrink:0; }}
  h1 {{ font-size:19px; line-height:1.3; margin:0; }}
  .sub {{ font-size:13px; color:#5e564e; margin-top:3px; }}
  .scope-box {{ background:#f4f0e8; border-radius:12px; padding:12px 14px; margin:14px 0 18px; font-size:13.5px; line-height:1.55; }}
  .scope-box ul {{ margin:6px 0 0; padding-left:18px; }}
  label {{ display:block; font-size:13.5px; font-weight:600; margin-bottom:8px; }}
  input[type="text"] {{ width:100%; box-sizing:border-box; border-radius:12px; border:1px solid #d5c7b8; padding:11px 13px; font-size:15px; font-family:ui-monospace,Menlo,monospace; outline:none; }}
  input:focus {{ border-color:#8c3d2f; box-shadow:0 0 0 3px rgba(140,61,47,.16); }}
  .muted {{ color:#5e564e; font-size:12.5px; line-height:1.55; margin:8px 0 0; }}
  .err {{ background:rgba(244,63,94,.12); color:#be123c; border-radius:10px; padding:10px 12px; font-size:13px; margin-bottom:14px; }}
  .actions {{ display:flex; gap:10px; margin-top:20px; }}
  button {{ flex:1; border:0; border-radius:12px; padding:12px 14px; font-size:15px; font-weight:600; cursor:pointer; }}
  .btn-ok {{ background:#8c3d2f; color:#fffdf8; }}
  .btn-cancel {{ background:#e8e0d6; color:#1f1a17; }}
</style></head><body>
  <main class="card">
    <div class="head">
      <div class="ico">🛰</div>
      <div>
        <h1>授权「{safe_client}」访问聊天记录</h1>
        <div class="sub">微信云同步助手 MCP · 只读权限：{safe_scope}</div>
      </div>
    </div>
    <div class="scope-box">
      <strong>授权后该 AI 助手可以：</strong>
      <ul>
        <li>仅读取已同步并脱敏的聊天记录与语音转文字，不能修改或删除数据。</li>
        <li>随时可在桌面助手或 <code>/wx-admin/</code> 管理后台一键吊销令牌。</li>
      </ul>
    </div>
    {err_html}
    <form method="post" action="{action_url}" autocomplete="off">
      <input type="hidden" name="csrf_token" value="{safe_csrf}">
      <label for="credential">请输入只读 Key（sk-wx-r-...）或 6 位配对码</label>
      <input id="credential" name="credential" type="text" placeholder="sk-wx-r-... 或 6 位数字配对码" autocapitalize="off" autocorrect="off" spellcheck="false">
      <p class="muted">可在「微信云同步助手 → AI 授权接入」或官网管理后台生成 6 位临时配对码（5 分钟有效），无需暴露长期 Key。</p>
      <div class="actions">
        <button class="btn-cancel" type="submit" name="action" value="deny">取消</button>
        <button class="btn-ok" type="submit" name="action" value="approve">确认授权</button>
      </div>
    </form>
  </main>
</body></html>"""
