"""Streamable HTTP + JSON-RPC MCP gateway for wechat-mcp (mirrors cashflow-mcp)."""

from __future__ import annotations

import json
import time
import uuid
from typing import Any

import auth
import mcp_tools
import oauth

SERVER_NAME = "wechat-mcp"
SERVER_TITLE = "微信聊天记录 MCP"
SERVER_VERSION = "1.2.0"
SUPPORTED_VERSIONS = ("2026-07-28", "2025-11-25", "2025-06-18")
DEFAULT_VERSION = SUPPORTED_VERSIONS[0]
TOKEN_QUERY_KEYS = ("key", "token", "api_key", "apikey")

INSTRUCTIONS = (
    "这是个人脱敏微信聊天记录的只读查询服务（不含原始音频/图片本体，仅含正文与语音转文字）。\n"
    "建议先调 chat_whoami 或 chat_overview 查看时间跨度与脱敏档位，"
    "再用 chat_timeline / chat_stats 看趋势，或用 chat_search / chat_messages / chat_context 查具体片段。"
)

CORS_HEADERS = {
    "Access-Control-Allow-Origin": "*",
    "Access-Control-Expose-Headers": "Mcp-Session-Id, MCP-Protocol-Version, WWW-Authenticate",
}

_sessions: dict[str, float] = {}
SESSION_TTL = 30 * 60


def _purge_sessions(now: float) -> None:
    expired = [k for k, ts in _sessions.items() if now - ts > SESSION_TTL]
    for k in expired:
        _sessions.pop(k, None)


def extract_token(authorization: str | None, api_key: str | None, url_token: str | None) -> str:
    if authorization:
        val = authorization.strip()
        if val.lower().startswith("bearer "):
            tok = val[7:].strip()
            if tok:
                return tok
    for cand in (api_key, url_token):
        if cand and cand.strip():
            return cand.strip()
    return ""


def _rpc_result(req_id: Any, result: dict[str, Any]) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "result": result}


def _rpc_error(req_id: Any, code: int, message: str) -> dict[str, Any]:
    return {"jsonrpc": "2.0", "id": req_id, "error": {"code": code, "message": message}}


def _tool_success(result: Any) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": json.dumps(result, ensure_ascii=False)}],
        "structuredContent": result if isinstance(result, dict) else {"value": result},
        "isError": False,
    }


def _tool_error(message: str, code: str) -> dict[str, Any]:
    return {
        "content": [{"type": "text", "text": message}],
        "structuredContent": {"error": code, "message": message},
        "isError": True,
    }


def handle_request(
    conn: Any,
    raw_body: bytes,
    *,
    authorization: str | None,
    api_key: str | None,
    url_token: str | None,
    session_id: str | None,
    client_ip: str = "",
    now: int | None = None,
) -> tuple[int, dict[str, Any] | None, dict[str, str]]:
    moment = int(time.time()) if now is None else now
    headers = dict(CORS_HEADERS)
    token = extract_token(authorization, api_key, url_token)
    is_oauth = False
    try:
        if token and token.startswith(oauth.ACCESS_TOKEN_PREFIX):
            ctx = oauth.authenticate_access_token(conn, token, now=moment)
            is_oauth = True
        else:
            ctx = auth.authenticate(conn, token, "read", now=moment)
    except auth.AuthError as exc:
        meta_url = oauth.resource_metadata_url()
        headers["WWW-Authenticate"] = f'Bearer realm="wechat-mcp", resource_metadata="{meta_url}", error="{exc.code}"'
        return exc.status, {"error": exc.code}, headers

    def _touch() -> None:
        if is_oauth:
            oauth.touch_token(conn, ctx["key_id"], now=moment)
        else:
            auth.touch_key(conn, ctx["key_id"], now=moment)

    allowed, retry_after = auth.limiter.check(ctx["key_id"], "mcp", now=moment)
    if not allowed:
        headers["Retry-After"] = str(retry_after)
        return 429, {"error": "rate_limited"}, headers

    try:
        doc = json.loads(raw_body.decode("utf-8"))
    except (UnicodeDecodeError, json.JSONDecodeError):
        return 400, _rpc_error(None, -32700, "invalid JSON"), headers
    if not isinstance(doc, dict):
        return 400, _rpc_error(None, -32600, "request must be JSON object"), headers

    method = doc.get("method")
    req_id = doc.get("id")
    params = doc.get("params") if isinstance(doc.get("params"), dict) else {}
    if not isinstance(method, str) or not method:
        return 400, _rpc_error(req_id, -32600, "missing method"), headers

    started = time.time()
    hashed_ip = auth.ip_hash(client_ip)

    if method == "initialize":
        requested = params.get("protocolVersion")
        version = requested if requested in SUPPORTED_VERSIONS else DEFAULT_VERSION
        new_sid = session_id or uuid.uuid4().hex
        _sessions[new_sid] = time.time()
        _purge_sessions(time.time())
        headers["Mcp-Session-Id"] = new_sid
        headers["MCP-Protocol-Version"] = version
        _touch()
        return 200, _rpc_result(req_id, {
            "protocolVersion": version,
            "capabilities": {"tools": {"listChanged": False}},
            "serverInfo": {"name": SERVER_NAME, "title": SERVER_TITLE, "version": SERVER_VERSION},
            "instructions": INSTRUCTIONS,
        }), headers

    if method.startswith("notifications/"):
        return 202, None, headers

    if method == "ping":
        return 200, _rpc_result(req_id, {}), headers

    if method == "tools/list":
        _touch()
        return 200, _rpc_result(req_id, {"tools": mcp_tools.definitions()}), headers

    if method == "tools/call":
        name = params.get("name")
        arguments = params.get("arguments") or {}
        if not isinstance(name, str):
            return 400, _rpc_error(req_id, -32602, "missing tool name"), headers
        tctx = mcp_tools.ToolContext(conn=conn, key_id=ctx["key_id"], scopes=ctx["scopes"], now=moment)
        try:
            result = mcp_tools.call(name, arguments, tctx)
        except mcp_tools.ToolError as exc:
            auth.record_audit(
                conn,
                key_id=ctx["key_id"],
                channel="mcp",
                action=name,
                args=arguments if isinstance(arguments, dict) else None,
                result_count=0,
                ok=False,
                error_code=exc.code,
                duration_ms=int((time.time() - started) * 1000),
                hashed_ip=hashed_ip,
                now=moment,
            )
            return 200, _rpc_result(req_id, _tool_error(exc.message, exc.code)), headers
        except Exception:
            auth.record_audit(
                conn,
                key_id=ctx["key_id"],
                channel="mcp",
                action=name,
                args=None,
                result_count=0,
                ok=False,
                error_code="server_error",
                duration_ms=int((time.time() - started) * 1000),
                hashed_ip=hashed_ip,
                now=moment,
            )
            return 200, _rpc_result(req_id, _tool_error("server error", "server_error")), headers

        cnt = result.get("count") if isinstance(result, dict) else None
        auth.record_audit(
            conn,
            key_id=ctx["key_id"],
            channel="oauth" if is_oauth else "mcp",
            action=name,
            args=arguments if isinstance(arguments, dict) else None,
            result_count=cnt if isinstance(cnt, int) else None,
            ok=True,
            duration_ms=int((time.time() - started) * 1000),
            hashed_ip=hashed_ip,
            now=moment,
        )
        _touch()
        return 200, _rpc_result(req_id, _tool_success(result)), headers

    return 200, _rpc_error(req_id, -32601, f"unsupported method: {method}"), headers


def wants_sse(accept: str | None) -> bool:
    return bool(accept) and "text/event-stream" in accept.lower()


def sse_frame(payload: dict[str, Any]) -> bytes:
    body = json.dumps(payload, ensure_ascii=False)
    return f"event: message\ndata: {body}\n\n".encode("utf-8")
