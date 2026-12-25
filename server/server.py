#!/usr/bin/env python3
"""Independent wechat-mcp HTTP service (pure Python stdlib, 127.0.0.1:8788).

Supports:
- Streamable HTTP JSON-RPC MCP (/mcp) with API Key + OAuth 2.1 Bearer token + ?key= URL token
- RFC 9728 / RFC 8414 / RFC 7591 OAuth 2.1 discovery, DCR, PKCE S256 authorize, token & revoke
- Incremental ingest (/ingest/batch, /ingest/media)
- Remote control API (/control/*) for desktop sync assistant
- Web Admin API (/admin/*) with initial password setup, PBKDF2, TOTP 2FA, and communication keys
"""

from __future__ import annotations

import base64
import hmac
import json
import os
import sys
import threading
import time
from http.cookies import SimpleCookie
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
from typing import Any
from urllib.parse import parse_qs, urlsplit

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import auth  # noqa: E402
import db  # noqa: E402
import mcp_gateway  # noqa: E402
import oauth  # noqa: E402
import panel_auth  # noqa: E402
import redaction  # noqa: E402

HOST = os.environ.get("WX_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("WX_MCP_PORT", "8788"))
STATE_DIR = Path(os.environ.get("WX_MCP_STATE_DIR", "/var/lib/wechat-mcp"))
DB_PATH = Path(os.environ.get("WX_MCP_DB_PATH", str(STATE_DIR / "chat.db")))
MEDIA_DIR = Path(os.environ.get("WX_MCP_MEDIA_DIR", str(STATE_DIR / "media")))
MAX_JSON_BODY = 16 * 1024 * 1024
MAX_ARCHIVE_BODY = 32 * 1024 * 1024
MAX_MEDIA_BODY = 120 * 1024 * 1024
ADMIN_COOKIE = "wx_admin_session"


class AppState:
    def __init__(self, db_path: Path, media_dir: Path, admin_key: str = "", read_key: str = "") -> None:
        self.db_path = db_path
        self.media_dir = media_dir
        self.lock = threading.RLock()
        self.conn = db.connect(db_path)
        with self.lock:
            db.ensure_schema(self.conn)
            auth.ensure_schema(self.conn)
            oauth.ensure_schema(self.conn)
            panel_auth.ensure_schema(self.conn)
            auth.seed_env_keys(self.conn, admin_key=admin_key, read_key=read_key)

    def close(self) -> None:
        with self.lock:
            self.conn.close()


def _auth_bundle(conn: Any) -> dict[str, Any]:
    base = oauth.public_base()
    mcp_url = f"{base}/mcp"
    return {
        "base_url": base,
        "mcp_url": mcp_url,
        "docs_url": oauth.docs_url(),
        "protected_resource_metadata": oauth.resource_metadata_url(),
        "authorization_server_metadata": f"{base}/.well-known/oauth-authorization-server",
        "authorization_endpoint": f"{base}/oauth/authorize",
        "token_endpoint": f"{base}/oauth/token",
        "registration_endpoint": f"{base}/oauth/register",
        "revocation_endpoint": f"{base}/oauth/revoke",
        "scopes_supported": list(oauth.SUPPORTED_SCOPES),
        "mcp_json_template": {
            "mcpServers": {
                "wechat": {
                    "type": "http",
                    "url": mcp_url,
                    "headers": {"Authorization": "Bearer YOUR_SK_WX_R_KEY"},
                }
            }
        },
        "require_comm_key": panel_auth.is_comm_key_required(conn),
    }


def _list_sessions_summary(conn: Any, query: str = "", limit: int = 100) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit or 100), 300))
    q = (query or "").strip()
    if q:
        like = f"%{q}%"
        rows = conn.execute(
            """
            SELECT session_id, display_name, kind, remark, nick, is_pseudonym,
                   msg_count, me_count, voice_count, first_ts, last_ts, updated_at
            FROM sessions
            WHERE display_name LIKE ? OR session_id LIKE ? OR remark LIKE ? OR nick LIKE ?
            ORDER BY msg_count DESC LIMIT ?
            """,
            (like, like, like, like, lim),
        ).fetchall()
    else:
        rows = conn.execute(
            """
            SELECT session_id, display_name, kind, remark, nick, is_pseudonym,
                   msg_count, me_count, voice_count, first_ts, last_ts, updated_at
            FROM sessions ORDER BY msg_count DESC LIMIT ?
            """,
            (lim,),
        ).fetchall()
    return [dict(r) for r in rows]


def _list_session_messages(conn: Any, session_id: str, limit: int = 40) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit or 40), 150))
    rows = conn.execute(
        """
        SELECT id, msg_uid, create_time, day, sender_name, is_send, type_name,
               content, voice_transcript, voice_source, redaction_level, redacted_hits
        FROM messages WHERE session_id = ?
        ORDER BY create_time DESC, id DESC LIMIT ?
        """,
        (session_id, lim),
    ).fetchall()
    return [dict(r) for r in rows]


def _list_audit(conn: Any, channel: str = "", limit: int = 120) -> list[dict[str, Any]]:
    lim = max(1, min(int(limit or 120), 300))
    ch = (channel or "").strip()
    if ch:
        rows = conn.execute(
            "SELECT id, key_id, channel, action, arg_digest, result_count, ok, error_code, duration_ms, ip_hash, created_at "
            "FROM audit_log WHERE channel = ? ORDER BY created_at DESC LIMIT ?",
            (ch, lim),
        ).fetchall()
    else:
        rows = conn.execute(
            "SELECT id, key_id, channel, action, arg_digest, result_count, ok, error_code, duration_ms, ip_hash, created_at "
            "FROM audit_log ORDER BY created_at DESC LIMIT ?",
            (lim,),
        ).fetchall()
    return [dict(r) for r in rows]


def make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            return

        def _client_ip(self) -> str:
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            return xff or (self.client_address[0] if self.client_address else "")

        def _is_https(self) -> bool:
            proto = (self.headers.get("X-Forwarded-Proto") or "").lower()
            return proto == "https"

        def _url_token(self) -> str:
            qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            for k in mcp_gateway.TOKEN_QUERY_KEYS:
                vals = qs.get(k)
                if vals and vals[0].strip():
                    return vals[0].strip()
            return ""

        def _path(self) -> str:
            p = urlsplit(self.path).path.rstrip("/")
            return p or "/"

        def _query(self) -> dict[str, str]:
            qs = parse_qs(urlsplit(self.path).query, keep_blank_values=True)
            return {k: (v[0] if v else "") for k, v in qs.items()}

        def _admin_cookie_token(self) -> str:
            raw_cookie = self.headers.get("Cookie") or ""
            if raw_cookie:
                c = SimpleCookie()
                try:
                    c.load(raw_cookie)
                    if ADMIN_COOKIE in c:
                        return c[ADMIN_COOKIE].value
                except Exception:
                    pass
            hdr = self.headers.get("Authorization") or ""
            if hdr.lower().startswith("bearer wx_adm_"):
                return hdr[7:].strip()
            return ""

        def _cookie_header(self, token: str, clear: bool = False) -> str:
            sec = "; Secure" if self._is_https() else ""
            if clear:
                return f"{ADMIN_COOKIE}=; Path=/; HttpOnly; SameSite=Lax; Max-Age=0{sec}"
            return f"{ADMIN_COOKIE}={token}; Path=/; HttpOnly; SameSite=Lax; Max-Age={panel_auth.SESSION_TTL}{sec}"

        def _read_body(self, max_bytes: int) -> tuple[bytes | None, int | None]:
            te = (self.headers.get("Transfer-Encoding") or "").lower()
            if "chunked" in te:
                chunks: list[bytes] = []
                total = 0
                while True:
                    line = self.rfile.readline(128)
                    if not line:
                        return None, 400
                    try:
                        sz = int(line.split(b";", 1)[0].strip(), 16)
                    except ValueError:
                        return None, 400
                    if sz < 0 or total + sz > max_bytes:
                        return None, 413
                    if sz == 0:
                        while self.rfile.readline(1024) not in (b"\r\n", b"\n", b""):
                            pass
                        break
                    chunk = self.rfile.read(sz)
                    if len(chunk) != sz:
                        return None, 400
                    chunks.append(chunk)
                    total += sz
                    crlf = self.rfile.read(2)
                    if crlf not in (b"\r\n", b"\n\r", b"\n"):
                        return None, 400
                return b"".join(chunks), None
            try:
                length = int(self.headers.get("Content-Length", "0") or 0)
            except ValueError:
                return None, 400
            if length < 0 or length > max_bytes:
                return None, 413
            if length == 0:
                return b"", None
            raw = self.rfile.read(length)
            if len(raw) != length:
                return None, 400
            return raw, None

        def _reply_json(self, status: int, payload: dict[str, Any], extra: dict[str, str] | None = None) -> None:
            raw = json.dumps(payload, ensure_ascii=False).encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "application/json; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _reply_html(self, status: int, html_body: str, extra: dict[str, str] | None = None) -> None:
            raw = html_body.encode("utf-8")
            self.send_response(status)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(raw)))
            self.send_header("Cache-Control", "no-store")
            for k, v in (extra or {}).items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(raw)

        def _reply_sse(self, frame: bytes, extra: dict[str, str]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(frame)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(frame)

        def _require_scope(self, scope: str, comm_scope: str = "") -> dict[str, Any] | None:
            tok = mcp_gateway.extract_token(
                self.headers.get("Authorization"),
                self.headers.get("X-Api-Key"),
                None,
            )
            comm_tok = (self.headers.get("X-Comm-Key") or "").strip()
            try:
                with state.lock:
                    ctx = auth.authenticate(state.conn, tok, scope)
                    if comm_scope and panel_auth.is_comm_key_required(state.conn):
                        panel_auth.verify_comm_key(state.conn, comm_tok, comm_scope)
                    allowed, retry_after = auth.limiter.check(ctx["key_id"], scope)
                    if not allowed:
                        self._reply_json(429, {"error": "rate_limited"}, {"Retry-After": str(retry_after)})
                        return None
                    return ctx
            except auth.AuthError as exc:
                self._reply_json(exc.status, {"error": exc.code})
                return None
            except panel_auth.PanelAuthError as exc:
                self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                return None

        def _require_admin_session(self, check_csrf: bool = False) -> tuple[dict[str, Any], str] | None:
            tok = self._admin_cookie_token()
            with state.lock:
                sess = panel_auth.session_from_token(state.conn, tok)
            if sess is None:
                self._reply_json(401, {"error": "sign_in_required", "message": "请先登录管理后台"})
                return None
            if check_csrf:
                hdr = (self.headers.get("X-WX-CSRF") or "").strip()
                if not hdr or not hmac.compare_digest(hdr, str(sess["csrf_token"])):
                    self._reply_json(403, {"error": "csrf_denied", "message": "CSRF 令牌无效，请刷新页面重试"})
                    return None
            return sess, tok

        def _parse_form_or_json(self, raw: bytes) -> dict[str, Any]:
            ctype = (self.headers.get("Content-Type") or "").lower()
            text = raw.decode("utf-8", "ignore") if raw else ""
            if "application/x-www-form-urlencoded" in ctype:
                return {k: (v[0] if v else "") for k, v in parse_qs(text, keep_blank_values=True).items()}
            if not text.strip():
                return {}
            return json.loads(text)

        def _audit(self, ctx_key_id: str, channel: str, action: str, args: dict[str, Any] | None, count: int | None, ok: bool, err: str, t0: float) -> None:
            with state.lock:
                auth.record_audit(
                    state.conn,
                    key_id=ctx_key_id,
                    channel=channel,
                    action=action,
                    args=args,
                    result_count=count,
                    ok=ok,
                    error_code=err,
                    duration_ms=int((time.time() - t0) * 1000),
                    hashed_ip=auth.ip_hash(self._client_ip()),
                )

        def do_OPTIONS(self) -> None:
            self.send_response(204)
            self.send_header("Access-Control-Allow-Origin", "*")
            self.send_header("Access-Control-Allow-Methods", "GET, POST, OPTIONS")
            self.send_header("Access-Control-Allow-Headers", "Authorization, X-Api-Key, X-Comm-Key, X-WX-CSRF, Content-Type, Mcp-Session-Id, Accept")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = self._path()
            if path in ("/", "/health"):
                self._reply_json(200, {"ok": True, "service": "wechat-mcp"})
                return

            # RFC 9728 / RFC 8414 OAuth 2.1 Discovery
            if path in (
                "/.well-known/oauth-protected-resource",
                "/.well-known/oauth-protected-resource/wx-mcp",
                "/.well-known/oauth-protected-resource/wx-mcp/mcp",
                "/.well-known/oauth-protected-resource/mcp",
            ):
                self._reply_json(200, oauth.protected_resource_metadata(), oauth.OAUTH_CORS_HEADERS)
                return
            if path in ("/.well-known/oauth-authorization-server", "/.well-known/openid-configuration"):
                self._reply_json(200, oauth.authorization_server_metadata(), oauth.OAUTH_CORS_HEADERS)
                return

            if path == "/oauth/authorize":
                with state.lock:
                    status, html_body = oauth.begin_authorize(state.conn, self._query())
                self._reply_html(status, html_body)
                return

            # Web Admin Panel GET endpoints
            if path == "/admin/session":
                tok = self._admin_cookie_token()
                with state.lock:
                    setup_req = panel_auth.is_setup_required(state.conn)
                    sess = None if setup_req else panel_auth.session_from_token(state.conn, tok)
                if sess:
                    self._reply_json(200, {
                        "setup_required": False,
                        "signed_in": True,
                        "username": sess["username"],
                        "csrf_token": sess["csrf_token"],
                        "totp_enabled": bool(sess["totp_enabled"]),
                    })
                else:
                    self._reply_json(200, {"setup_required": setup_req, "signed_in": False})
                return

            if path == "/admin/overview":
                got = self._require_admin_session()
                if not got:
                    return
                with state.lock:
                    st = db.server_status(state.conn, state.db_path, state.media_dir)
                    bundle = _auth_bundle(state.conn)
                    keys = auth.list_keys(state.conn)
                    comm_keys = panel_auth.list_comm_keys(state.conn)
                    clients = oauth.list_clients(state.conn)
                    tokens = oauth.list_tokens(state.conn)
                self._reply_json(200, {
                    "status": st,
                    "auth_bundle": bundle,
                    "keys": keys,
                    "comm_keys": comm_keys,
                    "oauth_clients": clients,
                    "oauth_tokens": tokens,
                })
                return

            if path == "/admin/sessions":
                got = self._require_admin_session()
                if not got:
                    return
                qs = self._query()
                with state.lock:
                    items = _list_sessions_summary(state.conn, qs.get("q", ""), int(qs.get("limit") or 100))
                self._reply_json(200, {"items": items})
                return

            if path == "/admin/sessions/messages":
                got = self._require_admin_session()
                if not got:
                    return
                qs = self._query()
                sid = (qs.get("session_id") or "").strip()
                if not sid:
                    self._reply_json(400, {"error": "missing_session_id"})
                    return
                with state.lock:
                    items = _list_session_messages(state.conn, sid, int(qs.get("limit") or 40))
                self._reply_json(200, {"items": items})
                return

            if path == "/admin/audit":
                got = self._require_admin_session()
                if not got:
                    return
                qs = self._query()
                with state.lock:
                    items = _list_audit(state.conn, qs.get("channel", ""), int(qs.get("limit") or 120))
                self._reply_json(200, {"items": items})
                return

            # Desktop Assistant Control API GET endpoints
            if path == "/control/status":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                t0 = time.time()
                qs = self._query()
                refresh = qs.get("refresh") in ("1", "true", "yes")
                with state.lock:
                    st = db.server_status(state.conn, state.db_path, state.media_dir, refresh=refresh)
                    st["require_comm_key"] = panel_auth.is_comm_key_required(state.conn)
                self._audit(ctx["key_id"], "control", "status", None, st["messages"], True, "", t0)
                self._reply_json(200, st)
                return
            if path == "/control/auth-bundle":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                with state.lock:
                    bundle = _auth_bundle(state.conn)
                self._reply_json(200, bundle)
                return
            if path == "/control/keys":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                with state.lock:
                    keys = auth.list_keys(state.conn)
                self._reply_json(200, {"keys": keys})
                return
            if path == "/control/oauth/clients":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                with state.lock:
                    items = oauth.list_clients(state.conn)
                self._reply_json(200, {"clients": items})
                return
            if path == "/control/oauth/tokens":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                with state.lock:
                    items = oauth.list_tokens(state.conn)
                self._reply_json(200, {"tokens": items})
                return
            if path == "/control/comm-keys":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                with state.lock:
                    items = panel_auth.list_comm_keys(state.conn)
                    req = panel_auth.is_comm_key_required(state.conn)
                self._reply_json(200, {"keys": items, "require_comm_key": req})
                return
            if path == "/control/sessions":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                qs = self._query()
                with state.lock:
                    items = _list_sessions_summary(state.conn, qs.get("q", ""), int(qs.get("limit") or 100))
                self._reply_json(200, {"items": items})
                return
            if path == "/control/sessions/messages":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                qs = self._query()
                with state.lock:
                    items = _list_session_messages(state.conn, qs.get("session_id", ""), int(qs.get("limit") or 40))
                self._reply_json(200, {"items": items})
                return
            if path == "/control/audit":
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                qs = self._query()
                with state.lock:
                    items = _list_audit(state.conn, qs.get("channel", ""), int(qs.get("limit") or 120))
                self._reply_json(200, {"items": items})
                return

            self._reply_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self._path()

            # OAuth 2.1 endpoints
            if path == "/oauth/register":
                raw, err = self._read_body(64 * 1024)
                if err is not None or raw is None:
                    self._reply_json(err or 400, {"error": "invalid_request"}, oauth.OAUTH_CORS_HEADERS)
                    return
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                    with state.lock:
                        payload = oauth.register_client(state.conn, body, ip_hash=auth.ip_hash(self._client_ip()))
                    self._reply_json(201, payload, oauth.OAUTH_CORS_HEADERS)
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._reply_json(400, {"error": "invalid_client_metadata"}, oauth.OAUTH_CORS_HEADERS)
                except oauth.OAuthError as exc:
                    self._reply_json(exc.status, {"error": exc.error, "error_description": exc.description}, oauth.OAUTH_CORS_HEADERS)
                return

            if path == "/oauth/authorize":
                raw, err = self._read_body(64 * 1024)
                if err is not None or raw is None:
                    self._reply_html(400, oauth.render_error_html("请求无效", "表单数据无效或超限。"))
                    return
                try:
                    form = self._parse_form_or_json(raw)
                except Exception:
                    self._reply_html(400, oauth.render_error_html("请求无效", "无法解析表单数据。"))
                    return
                with state.lock:
                    mode, status, payload_s = oauth.complete_authorize(state.conn, form)
                if mode == "redirect":
                    self.send_response(status)
                    self.send_header("Location", payload_s)
                    self.send_header("Cache-Control", "no-store")
                    self.send_header("Content-Length", "0")
                    self.end_headers()
                    return
                self._reply_html(status, payload_s)
                return

            if path == "/oauth/token":
                raw, err = self._read_body(64 * 1024)
                if err is not None or raw is None:
                    self._reply_json(err or 400, {"error": "invalid_request"}, oauth.OAUTH_CORS_HEADERS)
                    return
                try:
                    params = self._parse_form_or_json(raw)
                    with state.lock:
                        tok_res = oauth.exchange_token(state.conn, params, authorization_header=self.headers.get("Authorization"))
                    self._reply_json(200, tok_res, oauth.OAUTH_CORS_HEADERS)
                except oauth.OAuthError as exc:
                    self._reply_json(exc.status, {"error": exc.error, "error_description": exc.description}, oauth.OAUTH_CORS_HEADERS)
                except Exception:
                    self._reply_json(400, {"error": "invalid_request"}, oauth.OAUTH_CORS_HEADERS)
                return

            if path == "/oauth/revoke":
                raw, err = self._read_body(64 * 1024)
                if err is not None or raw is None:
                    self._reply_json(400, {"error": "invalid_request"}, oauth.OAUTH_CORS_HEADERS)
                    return
                try:
                    params = self._parse_form_or_json(raw)
                    with state.lock:
                        oauth.revoke_token(state.conn, str(params.get("token") or ""))
                except Exception:
                    pass
                self._reply_json(200, {"ok": True}, oauth.OAUTH_CORS_HEADERS)
                return

            # MCP JSON-RPC endpoint
            if path == "/mcp":
                raw, err = self._read_body(MAX_JSON_BODY)
                if err is not None or raw is None:
                    self._reply_json(err or 400, {"error": "invalid_body"})
                    return
                with state.lock:
                    status, payload, extra = mcp_gateway.handle_request(
                        state.conn,
                        raw,
                        authorization=self.headers.get("Authorization"),
                        api_key=self.headers.get("X-Api-Key"),
                        url_token=self._url_token(),
                        session_id=self.headers.get("Mcp-Session-Id"),
                        client_ip=self._client_ip(),
                    )
                if payload is None:
                    self.send_response(status)
                    self.send_header("Content-Length", "0")
                    for k, v in extra.items():
                        self.send_header(k, v)
                    self.end_headers()
                    return
                if status == 200 and mcp_gateway.wants_sse(self.headers.get("Accept")):
                    self._reply_sse(mcp_gateway.sse_frame(payload), extra)
                    return
                self._reply_json(status, payload, extra)
                return

            # Ingest endpoints
            if path == "/ingest/batch":
                ctx = self._require_scope("ingest", "ingest")
                if not ctx:
                    return
                t0 = time.time()
                raw, err = self._read_body(MAX_JSON_BODY)
                if err is not None or raw is None:
                    self._reply_json(err or 400, {"error": "invalid_body"})
                    return
                try:
                    body = json.loads(raw.decode("utf-8"))
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._reply_json(400, {"error": "bad_json"})
                    return
                try:
                    with state.lock:
                        res = db.upsert_batch(
                            state.conn,
                            session=body.get("session"),
                            items=body.get("items") or [],
                            enforce_server_redaction=bool(body.get("enforce_server_redaction", True)),
                            source_host=str(body.get("source_host") or ""),
                        )
                        auth.touch_key(state.conn, ctx["key_id"])
                except db.StoreError as exc:
                    self._audit(ctx["key_id"], "ingest", "batch", None, 0, False, exc.code, t0)
                    self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                    return
                self._audit(ctx["key_id"], "ingest", "batch", {"n": len(body.get("items") or [])}, res["inserted"] + res["updated"], True, "", t0)
                self._reply_json(200, res)
                return

            if path == "/ingest/archive":
                ctx = self._require_scope("ingest", "ingest")
                if not ctx:
                    return
                t0 = time.time()
                raw, err = self._read_body(MAX_ARCHIVE_BODY)
                if err is not None or not raw:
                    self._reply_json(err or 400, {"error": "invalid_archive_body"})
                    return
                enforce_red = (self.headers.get("X-Enforce-Redaction") or "1").strip() != "0"
                src_host = (self.headers.get("X-Source-Host") or "").strip()[:64]
                try:
                    with state.lock:
                        res = db.upsert_archive(
                            state.conn,
                            raw,
                            enforce_server_redaction=enforce_red,
                            source_host=src_host,
                        )
                        auth.touch_key(state.conn, ctx["key_id"])
                except db.StoreError as exc:
                    self._audit(ctx["key_id"], "ingest", "archive", {"bytes": len(raw)}, 0, False, exc.code, t0)
                    self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                    return
                self._audit(ctx["key_id"], "ingest", "archive", {"bytes": len(raw), "unpacked": res["unpacked_bytes"]}, res["inserted"] + res["updated"], True, "", t0)
                self._reply_json(200, res)
                return

            if path == "/ingest/media":
                ctx = self._require_scope("ingest", "ingest")
                if not ctx:
                    return
                t0 = time.time()
                raw, err = self._read_body(MAX_MEDIA_BODY)
                if err is not None or raw is None:
                    self._reply_json(err or 400, {"error": "invalid_body"})
                    return
                try:
                    body = json.loads(raw.decode("utf-8"))
                    blob = base64.b64decode(body.get("data_b64") or "", validate=True)
                except Exception:
                    self._reply_json(400, {"error": "bad_media_payload"})
                    return
                try:
                    with state.lock:
                        res = db.store_media(
                            state.conn,
                            state.media_dir,
                            data=blob,
                            session_id=str(body.get("session_id") or ""),
                            msg_uid=str(body.get("msg_uid") or ""),
                            kind=str(body.get("kind") or "file"),
                            filename=str(body.get("filename") or ""),
                            mime=str(body.get("mime") or "application/octet-stream"),
                        )
                except db.StoreError as exc:
                    self._audit(ctx["key_id"], "ingest", "media", None, 0, False, exc.code, t0)
                    self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                    return
                self._audit(ctx["key_id"], "ingest", "media", {"size": len(blob)}, 1, True, "", t0)
                self._reply_json(200, res)
                return

            # Web Admin Panel POST endpoints
            if path.startswith("/admin/"):
                raw, err = self._read_body(MAX_JSON_BODY)
                if err is not None or raw is None:
                    self._reply_json(err or 400, {"error": "invalid_body"})
                    return
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._reply_json(400, {"error": "bad_json"})
                    return

                if path == "/admin/setup":
                    try:
                        with state.lock:
                            res, tok = panel_auth.setup_initial_password(
                                state.conn,
                                username=str(body.get("username") or ""),
                                password=str(body.get("password") or ""),
                                bootstrap_key=str(body.get("bootstrap_key") or ""),
                                ip=self._client_ip(),
                            )
                        self._reply_json(200, res, {"Set-Cookie": self._cookie_header(tok)})
                    except panel_auth.PanelAuthError as exc:
                        self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                    return

                if path == "/admin/login":
                    try:
                        with state.lock:
                            res, tok = panel_auth.login(
                                state.conn,
                                username=str(body.get("username") or ""),
                                password=str(body.get("password") or ""),
                                totp=str(body.get("totp") or ""),
                                ip=self._client_ip(),
                            )
                        self._reply_json(200, res, {"Set-Cookie": self._cookie_header(tok)})
                    except panel_auth.PanelAuthError as exc:
                        self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                    return

                if path == "/admin/logout":
                    tok = self._admin_cookie_token()
                    with state.lock:
                        panel_auth.logout(state.conn, tok)
                    self._reply_json(200, {"ok": True}, {"Set-Cookie": self._cookie_header("", clear=True)})
                    return

                got = self._require_admin_session(check_csrf=True)
                if not got:
                    return
                sess, tok = got
                t0 = time.time()
                actor = f"admin:{sess['username']}"

                try:
                    with state.lock:
                        if path == "/admin/password":
                            panel_auth.change_password(state.conn, sess["user_id"], str(body.get("old_password") or ""), str(body.get("new_password") or ""))
                            self._audit(actor, "admin", "change_password", None, 1, True, "", t0)
                            self._reply_json(200, {"ok": True})
                            return
                        if path == "/admin/sessions/revoke-others":
                            n = panel_auth.revoke_other_sessions(state.conn, sess["user_id"], tok)
                            self._audit(actor, "admin", "revoke_other_sessions", None, n, True, "", t0)
                            self._reply_json(200, {"ok": True, "revoked": n})
                            return
                        if path == "/admin/totp/begin":
                            out = panel_auth.totp_begin(state.conn, sess["user_id"], sess["username"])
                            self._reply_json(200, out)
                            return
                        if path == "/admin/totp/confirm":
                            panel_auth.totp_confirm(state.conn, sess["user_id"], str(body.get("code") or ""))
                            self._audit(actor, "admin", "totp_enable", None, 1, True, "", t0)
                            self._reply_json(200, {"ok": True, "totp_enabled": True})
                            return
                        if path == "/admin/totp/disable":
                            panel_auth.totp_disable(state.conn, sess["user_id"], str(body.get("password") or ""))
                            self._audit(actor, "admin", "totp_disable", None, 1, True, "", t0)
                            self._reply_json(200, {"ok": True, "totp_enabled": False})
                            return
                        if path == "/admin/redact-test":
                            out_t, hits = redaction.redact_text(str(body.get("text") or ""), body.get("policy"))
                            self._reply_json(200, {"output": out_t, "hits": hits})
                            return
                        self._dispatch_control_action(path.replace("/admin/", "/control/", 1), body, actor, "admin", t0)
                        return
                except (db.StoreError, auth.AuthError, panel_auth.PanelAuthError) as exc:
                    code = exc.code
                    self._audit(actor, "admin", path, None, 0, False, code, t0)
                    self._reply_json(exc.status, {"error": code, "message": getattr(exc, "message", code)})
                    return

            # Desktop Assistant Control API POST endpoints
            if path.startswith("/control/"):
                ctx = self._require_scope("admin", "control")
                if not ctx:
                    return
                t0 = time.time()
                raw, err = self._read_body(MAX_JSON_BODY)
                if err is not None or raw is None:
                    self._reply_json(err or 400, {"error": "invalid_body"})
                    return
                try:
                    body = json.loads(raw.decode("utf-8")) if raw else {}
                except (UnicodeDecodeError, json.JSONDecodeError):
                    self._reply_json(400, {"error": "bad_json"})
                    return
                try:
                    with state.lock:
                        self._dispatch_control_action(path, body, ctx["key_id"], "control", t0)
                        return
                except (db.StoreError, auth.AuthError, panel_auth.PanelAuthError) as exc:
                    code = exc.code
                    self._audit(ctx["key_id"], "control", path, None, 0, False, code, t0)
                    self._reply_json(exc.status, {"error": code, "message": getattr(exc, "message", code)})
                    return

            self._reply_json(404, {"error": "not_found"})

        def _dispatch_control_action(self, path: str, body: dict[str, Any], actor: str, channel: str, t0: float) -> None:
            if path == "/control/redaction":
                pol = db.set_redaction_policy(state.conn, body.get("policy") or body)
                self._audit(actor, channel, "set_redaction", {"level": pol["level"]}, 1, True, "", t0)
                self._reply_json(200, {"policy": pol})
                return
            if path == "/control/redaction/apply":
                res = db.apply_redaction_retroactive(state.conn, body.get("policy"))
                self._audit(actor, channel, "apply_redaction", {"level": res["policy"]["level"]}, res["updated"], True, "", t0)
                self._reply_json(200, res)
                return
            if path == "/control/media/settings":
                res = db.set_media_settings(state.conn, body)
                self._audit(actor, channel, "media_settings", res, 1, True, "", t0)
                self._reply_json(200, res)
                return
            if path == "/control/delete/session":
                sid = str(body.get("session_id") or "").strip()
                if not sid:
                    raise db.StoreError("bad_session", "session_id required", 400)
                res = db.delete_session(state.conn, state.media_dir, sid)
                self._audit(actor, channel, "delete_session", {"sid": sid[:16]}, res["deleted_messages"], True, "", t0)
                self._reply_json(200, res)
                return
            if path == "/control/delete/range":
                res = db.delete_by_range(
                    state.conn,
                    state.media_dir,
                    str(body.get("from_day") or ""),
                    str(body.get("to_day") or ""),
                    str(body.get("session_id") or ""),
                )
                self._audit(actor, channel, "delete_range", {"from": body.get("from_day"), "to": body.get("to_day")}, res["deleted_messages"], True, "", t0)
                self._reply_json(200, res)
                return
            if path == "/control/delete/media":
                res = db.delete_all_media(state.conn, state.media_dir)
                self._audit(actor, channel, "delete_media", None, res["deleted_media"], True, "", t0)
                self._reply_json(200, res)
                return
            if path == "/control/delete/all":
                res = db.wipe_all_data(state.conn, state.media_dir, str(body.get("confirm") or ""))
                self._audit(actor, channel, "wipe_all", None, res["deleted_messages"], True, "", t0)
                self._reply_json(200, res)
                return
            if path == "/control/keys":
                scopes = body.get("scopes") or ["read"]
                if not isinstance(scopes, list):
                    raise auth.AuthError("bad_scopes", 400)
                created = auth.create_key(
                    state.conn,
                    label=str(body.get("label") or "mcp-key"),
                    scopes=[str(s) for s in scopes],
                    ttl_days=int(body.get("ttl_days") or 0),
                )
                self._audit(actor, channel, "create_key", {"scopes": created["scopes"]}, 1, True, "", t0)
                self._reply_json(200, {"key": created})
                return
            if path == "/control/keys/revoke":
                kid = str(body.get("key_id") or "").strip()
                ok = auth.revoke_key(state.conn, kid)
                cascaded = oauth.revoke_by_source_key(state.conn, kid) if ok else 0
                self._audit(actor, channel, "revoke_key", {"key_id": kid, "cascaded_oauth": cascaded}, 1 if ok else 0, ok, "" if ok else "not_found", t0)
                self._reply_json(200 if ok else 404, {"revoked": ok, "key_id": kid, "cascaded_oauth": cascaded})
                return
            if path == "/control/oauth/pair-code":
                res = oauth.create_pair_code(state.conn, str(body.get("label") or "AI 授权配对"))
                self._audit(actor, channel, "create_pair_code", None, 1, True, "", t0)
                self._reply_json(200, res)
                return
            if path == "/control/oauth/tokens/revoke":
                tid = str(body.get("token_id") or "").strip()
                ok = oauth.revoke_token_by_id(state.conn, tid)
                self._audit(actor, channel, "revoke_oauth_token", {"token_id": tid}, 1 if ok else 0, ok, "" if ok else "not_found", t0)
                self._reply_json(200 if ok else 404, {"revoked": ok, "token_id": tid})
                return
            if path == "/control/comm-keys":
                created = panel_auth.create_comm_key(
                    state.conn,
                    label=str(body.get("label") or "comm-key"),
                    scope=str(body.get("scope") or "all"),
                    ttl_days=int(body.get("ttl_days") or 0),
                )
                self._audit(actor, channel, "create_comm_key", {"scope": created["scope"]}, 1, True, "", t0)
                self._reply_json(200, {"key": created})
                return
            if path == "/control/comm-keys/revoke":
                kid = str(body.get("key_id") or "").strip()
                ok = panel_auth.revoke_comm_key(state.conn, kid)
                self._audit(actor, channel, "revoke_comm_key", {"key_id": kid}, 1 if ok else 0, ok, "" if ok else "not_found", t0)
                self._reply_json(200 if ok else 404, {"revoked": ok, "key_id": kid})
                return
            if path == "/control/comm-keys/policy":
                req = panel_auth.set_comm_key_required(state.conn, bool(body.get("require_comm_key", False)))
                self._audit(actor, channel, "set_comm_key_policy", {"require": req}, 1, True, "", t0)
                self._reply_json(200, {"require_comm_key": req})
                return
            self._reply_json(404, {"error": "not_found"})

    return Handler


def _default_app_data_dir() -> Path:
    env_home = os.environ.get("WX_SYNC_HOME", "").strip()
    if env_home:
        return Path(env_home).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / "WeChatCloudSync"
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / "WeChatCloudSync"
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share") / "wechat-cloud-sync"


def _default_local_mcp_dir() -> Path:
    return _default_app_data_dir() / "mcp-local"


def _ensure_local_keys(state_dir: Path) -> tuple[str, str, bool]:
    import secrets

    state_dir.mkdir(parents=True, exist_ok=True)
    kp = state_dir / "keys.json"
    if kp.is_file():
        try:
            obj = json.loads(kp.read_text(encoding="utf-8"))
            ak = str(obj.get("admin_key") or "").strip()
            rk = str(obj.get("read_key") or "").strip()
            if ak and rk:
                return ak, rk, False
        except (OSError, json.JSONDecodeError):
            pass
    ak = f"sk-wx-a-{secrets.token_urlsafe(30)}"
    rk = f"sk-wx-r-{secrets.token_urlsafe(30)}"
    tmp = kp.with_suffix(".tmp")
    tmp.write_text(json.dumps({"admin_key": ak, "read_key": rk}, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, kp)
    if os.name != "nt":
        try:
            os.chmod(kp, 0o600)
        except OSError:
            pass
    return ak, rk, True


def _configure_assistant_local(url: str, admin_key: str) -> Path:
    cfg_dir = _default_app_data_dir()
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cp = cfg_dir / "config.json"
    data: dict[str, Any] = {}
    if cp.is_file():
        try:
            loaded = json.loads(cp.read_text(encoding="utf-8"))
            if isinstance(loaded, dict):
                data = loaded
        except (OSError, json.JSONDecodeError):
            pass
    srv_cfg = data.get("server")
    if not isinstance(srv_cfg, dict):
        srv_cfg = {}
        data["server"] = srv_cfg
    srv_cfg["base_url"] = url
    srv_cfg["admin_key"] = admin_key
    srv_cfg["verify_tls"] = False
    tmp = cp.with_suffix(".tmp")
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, cp)
    if os.name != "nt":
        try:
            os.chmod(cp, 0o600)
        except OSError:
            pass
    return cp


def main(argv: list[str] | None = None) -> int:
    import argparse

    ap = argparse.ArgumentParser(description="Independent wechat-mcp HTTP server (pure Python stdlib).")
    ap.add_argument("--local", action="store_true", help="Zero-config local mode (stores DB & 0600 keys in ~/.wechat-cloud-sync/mcp-local/)")
    ap.add_argument("--host", default=HOST, help=f"Bind host (default: {HOST})")
    ap.add_argument("--port", type=int, default=PORT, help=f"Bind port (default: {PORT})")
    ap.add_argument("--state-dir", default="", help="Override state directory")
    ap.add_argument("--db-path", default="", help="Override SQLite database path")
    ap.add_argument("--media-dir", default="", help="Override media storage directory")
    ap.add_argument("--show-keys", action="store_true", help="Print local MCP JSON config and key path on startup")
    ap.add_argument("--configure-assistant", action="store_true", help="Write local URL and admin key into assistant config.json")
    args = ap.parse_args(argv)

    host = str(args.host or HOST)
    port = int(args.port or PORT)
    os.environ["WX_MCP_HOST"] = host
    os.environ["WX_MCP_PORT"] = str(port)

    if args.local:
        state_dir = Path(args.state_dir).expanduser() if args.state_dir else _default_local_mcp_dir()
        if not os.environ.get("WX_MCP_PUBLIC_URL"):
            os.environ["WX_MCP_PUBLIC_URL"] = f"http://{host}:{port}"
        admin_key = os.environ.get("WX_MCP_BOOTSTRAP_ADMIN_KEY", "")
        read_key = os.environ.get("WX_MCP_BOOTSTRAP_READ_KEY", "")
        created = False
        if not admin_key or not read_key:
            lk_admin, lk_read, created = _ensure_local_keys(state_dir)
            admin_key = admin_key or lk_admin
            read_key = read_key or lk_read
        db_path = Path(args.db_path).expanduser() if args.db_path else (state_dir / "chat.db")
        media_dir = Path(args.media_dir).expanduser() if args.media_dir else (state_dir / "media")
    else:
        state_dir = Path(args.state_dir).expanduser() if args.state_dir else STATE_DIR
        db_path = Path(args.db_path).expanduser() if args.db_path else (state_dir / "chat.db" if args.state_dir else DB_PATH)
        media_dir = Path(args.media_dir).expanduser() if args.media_dir else (state_dir / "media" if args.state_dir else MEDIA_DIR)
        admin_key = os.environ.get("WX_MCP_BOOTSTRAP_ADMIN_KEY", "")
        read_key = os.environ.get("WX_MCP_BOOTSTRAP_READ_KEY", "")
        created = False

    state = AppState(db_path, media_dir, admin_key=admin_key, read_key=read_key)
    server = ThreadingHTTPServer((host, port), make_handler(state))
    base_url = f"http://{host}:{port}"
    print(f"wechat-mcp listening on {base_url} db={db_path}", flush=True)

    if args.local:
        if args.configure_assistant:
            cp = _configure_assistant_local(base_url, admin_key)
            print(f"[local] Configured desktop assistant -> {cp}", flush=True)
        print(f"[local] Keys stored in: {state_dir / 'keys.json'} (0600)", flush=True)
        if created or args.show_keys:
            snippet = {
                "mcpServers": {
                    "wechat-local": {
                        "type": "http",
                        "url": f"{base_url}/mcp",
                        "headers": {"Authorization": f"Bearer {read_key}"},
                    }
                }
            }
            print("[local] Ready-to-paste mcp.json:\n" + json.dumps(snippet, ensure_ascii=False, indent=2), flush=True)
        else:
            print(f"[local] MCP endpoint: {base_url}/mcp (run with --show-keys to print mcp.json)", flush=True)

    try:
        server.serve_forever()
    except KeyboardInterrupt:
        pass
    finally:
        server.server_close()
        state.close()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
