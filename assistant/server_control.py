"""HTTPS client for wechat-mcp server ingest & remote control APIs."""

from __future__ import annotations

import base64
import http.client
import json
import ssl
import urllib.error
import urllib.parse
import urllib.request
from pathlib import Path
from typing import Any, Callable


class ServerClientError(Exception):
    def __init__(self, message: str, status: int = 0, code: str = "") -> None:
        self.status = status
        self.code = code
        super().__init__(message)


class ServerClient:
    def __init__(self, cfg: dict[str, Any]) -> None:
        srv = cfg.get("server") or {}
        self.base_url = str(srv.get("base_url") or "").rstrip("/")
        self.admin_key = str(srv.get("admin_key") or "").strip()
        self.comm_key = str(srv.get("comm_key") or "").strip()
        self.timeout = max(5, int(srv.get("timeout_sec") or 30))
        self.verify_tls = bool(srv.get("verify_tls", True))

    def _ssl_ctx(self) -> ssl.SSLContext | None:
        if not self.base_url.startswith("https://"):
            return None
        if self.verify_tls:
            return ssl.create_default_context()
        ctx = ssl.create_default_context()
        ctx.check_hostname = False
        ctx.verify_mode = ssl.CERT_NONE
        return ctx

    def request(self, method: str, path: str, body: dict[str, Any] | None = None, *, auth_required: bool = True) -> dict[str, Any]:
        if not self.base_url:
            raise ServerClientError("请先在高级设置里填写服务器地址")
        url = self.base_url + path
        headers = {"Accept": "application/json"}
        data = None
        if body is not None:
            data = json.dumps(body, ensure_ascii=False).encode("utf-8")
            headers["Content-Type"] = "application/json; charset=utf-8"
        if auth_required:
            if not self.admin_key:
                raise ServerClientError("请先在高级设置里填写管理员/写入 Key (sk-wx-a-...)")
            headers["Authorization"] = f"Bearer {self.admin_key}"
            if self.comm_key:
                headers["X-Comm-Key"] = self.comm_key
        req = urllib.request.Request(url, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=self.timeout, context=self._ssl_ctx()) as resp:
                raw = resp.read()
                return json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as exc:
            raw = exc.read()
            detail = ""
            code = ""
            try:
                parsed = json.loads(raw.decode("utf-8"))
                code = str(parsed.get("error") or "")
                detail = str(parsed.get("message") or code)
            except Exception:
                detail = raw.decode("utf-8", "ignore")[:200]
            raise ServerClientError(f"HTTP {exc.code}: {detail or exc.reason}", status=exc.code, code=code) from exc
        except urllib.error.URLError as exc:
            raise ServerClientError(f"无法连接服务器: {exc.reason}") from exc

    def health(self) -> dict[str, Any]:
        return self.request("GET", "/health", auth_required=False)

    def status(self) -> dict[str, Any]:
        return self.request("GET", "/control/status")

    def list_keys(self) -> dict[str, Any]:
        return self.request("GET", "/control/keys")

    def create_key(self, label: str, scopes: list[str] | None = None, ttl_days: int = 0) -> dict[str, Any]:
        return self.request("POST", "/control/keys", {"label": label, "scopes": scopes or ["read"], "ttl_days": ttl_days})

    def revoke_key(self, key_id: str) -> dict[str, Any]:
        return self.request("POST", "/control/keys/revoke", {"key_id": key_id})

    def auth_bundle(self) -> dict[str, Any]:
        return self.request("GET", "/control/auth-bundle")

    def list_oauth_clients(self) -> dict[str, Any]:
        return self.request("GET", "/control/oauth/clients")

    def list_oauth_tokens(self) -> dict[str, Any]:
        return self.request("GET", "/control/oauth/tokens")

    def revoke_oauth_token(self, token_id: str) -> dict[str, Any]:
        return self.request("POST", "/control/oauth/tokens/revoke", {"token_id": token_id})

    def create_pair_code(self, label: str = "桌面助手配对") -> dict[str, Any]:
        return self.request("POST", "/control/oauth/pair-code", {"label": label})

    def list_comm_keys(self) -> dict[str, Any]:
        return self.request("GET", "/control/comm-keys")

    def create_comm_key(self, label: str, scope: str = "all", ttl_days: int = 0) -> dict[str, Any]:
        return self.request("POST", "/control/comm-keys", {"label": label, "scope": scope, "ttl_days": ttl_days})

    def revoke_comm_key(self, key_id: str) -> dict[str, Any]:
        return self.request("POST", "/control/comm-keys/revoke", {"key_id": key_id})

    def set_comm_key_policy(self, required: bool) -> dict[str, Any]:
        return self.request("POST", "/control/comm-keys/policy", {"require_comm_key": required})

    def get_audit(self) -> dict[str, Any]:
        return self.request("GET", "/control/audit")

    def set_redaction(self, policy: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/control/redaction", {"policy": policy})

    def apply_redaction(self, policy: dict[str, Any] | None = None) -> dict[str, Any]:
        return self.request("POST", "/control/redaction/apply", {"policy": policy} if policy else {})

    def set_media_settings(self, settings: dict[str, Any]) -> dict[str, Any]:
        return self.request("POST", "/control/media/settings", settings)

    def delete_session(self, session_id: str) -> dict[str, Any]:
        return self.request("POST", "/control/delete/session", {"session_id": session_id})

    def delete_range(self, from_day: str, to_day: str, session_id: str = "") -> dict[str, Any]:
        return self.request("POST", "/control/delete/range", {"from_day": from_day, "to_day": to_day, "session_id": session_id})

    def delete_media(self) -> dict[str, Any]:
        return self.request("POST", "/control/delete/media", {})

    def wipe_all(self, confirm: str) -> dict[str, Any]:
        return self.request("POST", "/control/delete/all", {"confirm": confirm})

    def upload_batch(self, session: dict[str, Any] | None, items: list[dict[str, Any]], enforce_server_redaction: bool, source_host: str) -> dict[str, Any]:
        return self.request("POST", "/ingest/batch", {
            "session": session,
            "items": items,
            "enforce_server_redaction": enforce_server_redaction,
            "source_host": source_host,
        })

    def upload_media(self, data: bytes, *, session_id: str, msg_uid: str, kind: str, filename: str, mime: str) -> dict[str, Any]:
        return self.request("POST", "/ingest/media", {
            "session_id": session_id,
            "msg_uid": msg_uid,
            "kind": kind,
            "filename": filename,
            "mime": mime,
            "data_b64": base64.b64encode(data).decode("ascii"),
        })

    def upload_archive(
        self,
        archive_path: Path,
        *,
        enforce_server_redaction: bool = True,
        source_host: str = "",
        progress_cb: Callable[[int, int], None] | None = None,
        timeout_sec: int = 180,
    ) -> dict[str, Any]:
        """Stream a .tar.gz chunk archive to /ingest/archive with byte-level upload progress."""
        if not self.base_url:
            raise ServerClientError("请先在高级设置里填写服务器地址")
        if not self.admin_key:
            raise ServerClientError("请先在高级设置里填写管理员/写入 Key (sk-wx-a-...)")
        parts = urllib.parse.urlsplit(self.base_url.rstrip("/") + "/ingest/archive")
        host = parts.hostname or ""
        port = parts.port or (443 if parts.scheme == "https" else 80)
        path = parts.path + (f"?{parts.query}" if parts.query else "")
        total_bytes = archive_path.stat().st_size
        conn_timeout = max(self.timeout, timeout_sec)
        if parts.scheme == "https":
            conn: http.client.HTTPConnection = http.client.HTTPSConnection(host, port, timeout=conn_timeout, context=self._ssl_ctx())
        else:
            conn = http.client.HTTPConnection(host, port, timeout=conn_timeout)
        headers = {
            "Authorization": f"Bearer {self.admin_key}",
            "Content-Type": "application/gzip",
            "Content-Length": str(total_bytes),
            "Accept": "application/json",
            "X-Enforce-Redaction": "1" if enforce_server_redaction else "0",
            "X-Source-Host": source_host[:64],
        }
        if self.comm_key:
            headers["X-Comm-Key"] = self.comm_key
        try:
            conn.putrequest("POST", path)
            for k, v in headers.items():
                conn.putheader(k, v)
            conn.endheaders()
            sent = 0
            with open(archive_path, "rb") as rf:
                while True:
                    chunk = rf.read(64 * 1024)
                    if not chunk:
                        break
                    conn.send(chunk)
                    sent += len(chunk)
                    if progress_cb:
                        progress_cb(sent, total_bytes)
            resp = conn.getresponse()
            raw = resp.read()
            if resp.status >= 400:
                code = ""
                detail = ""
                try:
                    parsed = json.loads(raw.decode("utf-8"))
                    code = str(parsed.get("error") or "")
                    detail = str(parsed.get("message") or code)
                except Exception:
                    detail = raw.decode("utf-8", "ignore")[:200]
                raise ServerClientError(f"HTTP {resp.status}: {detail or resp.reason}", status=resp.status, code=code)
            return json.loads(raw.decode("utf-8")) if raw else {}
        except ServerClientError:
            raise
        except Exception as exc:
            raise ServerClientError(f"压缩包上传失败: {exc}") from exc
        finally:
            conn.close()
