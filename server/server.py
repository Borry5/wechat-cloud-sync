#!/usr/bin/env python3
"""Independent wechat-mcp HTTP service (pure Python stdlib, 127.0.0.1:8788)."""

from __future__ import annotations

import base64
import json
import os
import sys
import threading
import time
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

HOST = os.environ.get("WX_MCP_HOST", "127.0.0.1")
PORT = int(os.environ.get("WX_MCP_PORT", "8788"))
STATE_DIR = Path(os.environ.get("WX_MCP_STATE_DIR", "/var/lib/wechat-mcp"))
DB_PATH = Path(os.environ.get("WX_MCP_DB_PATH", str(STATE_DIR / "chat.db")))
MEDIA_DIR = Path(os.environ.get("WX_MCP_MEDIA_DIR", str(STATE_DIR / "media")))
MAX_JSON_BODY = 16 * 1024 * 1024
MAX_MEDIA_BODY = 120 * 1024 * 1024


class AppState:
    def __init__(self, db_path: Path, media_dir: Path, admin_key: str = "", read_key: str = "") -> None:
        self.db_path = db_path
        self.media_dir = media_dir
        self.lock = threading.RLock()
        self.conn = db.connect(db_path)
        with self.lock:
            db.ensure_schema(self.conn)
            auth.ensure_schema(self.conn)
            auth.seed_env_keys(self.conn, admin_key=admin_key, read_key=read_key)

    def close(self) -> None:
        with self.lock:
            self.conn.close()


def make_handler(state: AppState):
    class Handler(BaseHTTPRequestHandler):
        protocol_version = "HTTP/1.1"

        def log_message(self, fmt: str, *args: Any) -> None:
            # Suppress raw request paths (may contain ?key=) from stderr journal logs
            return

        def _client_ip(self) -> str:
            xff = (self.headers.get("X-Forwarded-For") or "").split(",")[0].strip()
            return xff or (self.client_address[0] if self.client_address else "")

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

        def _reply_sse(self, frame: bytes, extra: dict[str, str]) -> None:
            self.send_response(200)
            self.send_header("Content-Type", "text/event-stream; charset=utf-8")
            self.send_header("Cache-Control", "no-cache")
            self.send_header("Content-Length", str(len(frame)))
            for k, v in extra.items():
                self.send_header(k, v)
            self.end_headers()
            self.wfile.write(frame)

        def _require_scope(self, scope: str) -> dict[str, Any] | None:
            tok = mcp_gateway.extract_token(
                self.headers.get("Authorization"),
                self.headers.get("X-Api-Key"),
                None,  # admin/ingest never accept URL query tokens
            )
            try:
                with state.lock:
                    ctx = auth.authenticate(state.conn, tok, scope)
                    allowed, retry_after = auth.limiter.check(ctx["key_id"], scope)
                    if not allowed:
                        self._reply_json(429, {"error": "rate_limited"}, {"Retry-After": str(retry_after)})
                        return None
                    return ctx
            except auth.AuthError as exc:
                self._reply_json(exc.status, {"error": exc.code})
                return None

        def _audit(self, ctx: dict[str, Any], channel: str, action: str, args: dict[str, Any] | None, count: int | None, ok: bool, err: str, t0: float) -> None:
            with state.lock:
                auth.record_audit(
                    state.conn,
                    key_id=ctx["key_id"],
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
            self.send_header("Access-Control-Allow-Headers", "Authorization, X-Api-Key, Content-Type, Mcp-Session-Id, Accept")
            self.send_header("Access-Control-Max-Age", "86400")
            self.send_header("Content-Length", "0")
            self.end_headers()

        def do_GET(self) -> None:
            path = self._path()
            if path in ("/", "/health"):
                self._reply_json(200, {"ok": True, "service": "wechat-mcp"})
                return
            if path == "/control/status":
                ctx = self._require_scope("admin")
                if not ctx:
                    return
                t0 = time.time()
                with state.lock:
                    st = db.server_status(state.conn, state.db_path, state.media_dir)
                self._audit(ctx, "control", "status", None, st["messages"], True, "", t0)
                self._reply_json(200, st)
                return
            if path == "/control/keys":
                ctx = self._require_scope("admin")
                if not ctx:
                    return
                with state.lock:
                    keys = auth.list_keys(state.conn)
                self._reply_json(200, {"keys": keys})
                return
            if path == "/control/audit":
                ctx = self._require_scope("admin")
                if not ctx:
                    return
                with state.lock:
                    rows = [
                        dict(r)
                        for r in state.conn.execute(
                            "SELECT id, key_id, channel, action, arg_digest, result_count, ok, error_code, duration_ms, ip_hash, created_at "
                            "FROM audit_log ORDER BY created_at DESC LIMIT 100"
                        ).fetchall()
                    ]
                self._reply_json(200, {"items": rows})
                return
            self._reply_json(404, {"error": "not_found"})

        def do_POST(self) -> None:
            path = self._path()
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

            if path == "/ingest/batch":
                ctx = self._require_scope("ingest")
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
                    self._audit(ctx, "ingest", "batch", None, 0, False, exc.code, t0)
                    self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                    return
                self._audit(ctx, "ingest", "batch", {"n": len(body.get("items") or [])}, res["inserted"] + res["updated"], True, "", t0)
                self._reply_json(200, res)
                return

            if path == "/ingest/media":
                ctx = self._require_scope("ingest")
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
                    self._audit(ctx, "ingest", "media", None, 0, False, exc.code, t0)
                    self._reply_json(exc.status, {"error": exc.code, "message": exc.message})
                    return
                self._audit(ctx, "ingest", "media", {"size": len(blob)}, 1, True, "", t0)
                self._reply_json(200, res)
                return

            if path.startswith("/control/"):
                ctx = self._require_scope("admin")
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
                        if path == "/control/redaction":
                            pol = db.set_redaction_policy(state.conn, body.get("policy") or body)
                            self._audit(ctx, "control", "set_redaction", {"level": pol["level"]}, 1, True, "", t0)
                            self._reply_json(200, {"policy": pol})
                            return
                        if path == "/control/redaction/apply":
                            res = db.apply_redaction_retroactive(state.conn, body.get("policy"))
                            self._audit(ctx, "control", "apply_redaction", {"level": res["policy"]["level"]}, res["updated"], True, "", t0)
                            self._reply_json(200, res)
                            return
                        if path == "/control/media/settings":
                            res = db.set_media_settings(state.conn, body)
                            self._audit(ctx, "control", "media_settings", res, 1, True, "", t0)
                            self._reply_json(200, res)
                            return
                        if path == "/control/delete/session":
                            sid = str(body.get("session_id") or "").strip()
                            if not sid:
                                raise db.StoreError("bad_session", "session_id required", 400)
                            res = db.delete_session(state.conn, state.media_dir, sid)
                            self._audit(ctx, "control", "delete_session", {"sid": sid[:16]}, res["deleted_messages"], True, "", t0)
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
                            self._audit(ctx, "control", "delete_range", {"from": body.get("from_day"), "to": body.get("to_day")}, res["deleted_messages"], True, "", t0)
                            self._reply_json(200, res)
                            return
                        if path == "/control/delete/media":
                            res = db.delete_all_media(state.conn, state.media_dir)
                            self._audit(ctx, "control", "delete_media", None, res["deleted_media"], True, "", t0)
                            self._reply_json(200, res)
                            return
                        if path == "/control/delete/all":
                            res = db.wipe_all_data(state.conn, state.media_dir, str(body.get("confirm") or ""))
                            self._audit(ctx, "control", "wipe_all", None, res["deleted_messages"], True, "", t0)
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
                            self._audit(ctx, "control", "create_key", {"scopes": created["scopes"]}, 1, True, "", t0)
                            self._reply_json(200, {"key": created})
                            return
                        if path == "/control/keys/revoke":
                            kid = str(body.get("key_id") or "").strip()
                            ok = auth.revoke_key(state.conn, kid)
                            self._audit(ctx, "control", "revoke_key", {"key_id": kid}, 1 if ok else 0, ok, "" if ok else "not_found", t0)
                            self._reply_json(200 if ok else 404, {"revoked": ok, "key_id": kid})
                            return
                except (db.StoreError, auth.AuthError) as exc:
                    code = exc.code
                    self._audit(ctx, "control", path, None, 0, False, code, t0)
                    self._reply_json(exc.status, {"error": code, "message": getattr(exc, "message", code)})
                    return

            self._reply_json(404, {"error": "not_found"})

    return Handler


def main() -> int:
    state = AppState(
        DB_PATH,
        MEDIA_DIR,
        admin_key=os.environ.get("WX_MCP_BOOTSTRAP_ADMIN_KEY", ""),
        read_key=os.environ.get("WX_MCP_BOOTSTRAP_READ_KEY", ""),
    )
    server = ThreadingHTTPServer((HOST, PORT), make_handler(state))
    print(f"wechat-mcp listening on http://{HOST}:{PORT} db={DB_PATH}", flush=True)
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
