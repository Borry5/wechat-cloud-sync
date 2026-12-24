"""Unit and HTTP integration tests for wechat-mcp server."""

from __future__ import annotations

import base64
import json
import sys
import tempfile
import threading
import unittest
import urllib.error
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

SERVER_DIR = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(SERVER_DIR))

import auth  # noqa: E402
import db  # noqa: E402
import redaction  # noqa: E402
import server  # noqa: E402


class TestRedaction(unittest.TestCase):
    def test_high_risk_redacts_secrets_and_pii(self) -> None:
        raw = (
            "手机号 13800138000，身份证 11010519491231002X，"
            "邮箱 alice@example.com，密码：superSecret9，"
            "验证码 482910，链接 https://example.com/a?token=abc123&page=2"
        )
        out, hits = redaction.redact_text(raw, redaction.DEFAULT_POLICY)
        self.assertNotIn("13800138000", out)
        self.assertNotIn("11010519491231002X", out)
        self.assertNotIn("alice@example.com", out)
        self.assertNotIn("superSecret9", out)
        self.assertNotIn("482910", out)
        self.assertNotIn("abc123", out)
        self.assertIn("page=2", out)
        self.assertIn("[手机号]", out)
        self.assertIn("[身份证号]", out)
        self.assertIn("[邮箱]", out)
        self.assertGreaterEqual(sum(hits.values()), 6)

    def test_none_level_leaves_text_unchanged(self) -> None:
        raw = "手机 13800138000"
        out, hits = redaction.redact_text(raw, {"level": "none"})
        self.assertEqual(out, raw)
        self.assertEqual(hits, {})

    def test_custom_terms(self) -> None:
        out, hits = redaction.redact_text("明天去秘密基地见面", {"level": "high_risk", "custom_terms": ["秘密基地"]})
        self.assertNotIn("秘密基地", out)
        self.assertEqual(hits.get("custom"), 1)


class TestServerEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "chat.db"
        self.media_dir = Path(self.tmp.name) / "media"
        self.admin_key = "sk-wx-a-test-admin-key-1234567890"
        self.read_key = "sk-wx-r-test-read-key-1234567890"
        self.state = server.AppState(self.db_path, self.media_dir, admin_key=self.admin_key, read_key=self.read_key)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.state))
        self.port = self.httpd.server_address[1]
        self.base = f"http://127.0.0.1:{self.port}"
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.state.close()
        self.tmp.cleanup()

    def _req(self, method: str, path: str, body: dict | None = None, token: str = "") -> tuple[int, dict]:
        headers = {}
        data = None
        if body is not None:
            data = json.dumps(body).encode("utf-8")
            headers["Content-Type"] = "application/json"
        if token:
            headers["Authorization"] = f"Bearer {token}"
        req = urllib.request.Request(self.base + path, data=data, headers=headers, method=method)
        try:
            with urllib.request.urlopen(req, timeout=10) as resp:
                raw = resp.read()
                return resp.status, json.loads(raw.decode("utf-8")) if raw else {}
        except urllib.error.HTTPError as e:
            raw = e.read()
            return e.code, json.loads(raw.decode("utf-8")) if raw else {}

    def test_full_lifecycle(self) -> None:
        # 1. Health & auth enforcement
        code, body = self._req("GET", "/health")
        self.assertEqual(code, 200)
        self.assertTrue(body["ok"])
        code, _ = self._req("GET", "/control/status")
        self.assertEqual(code, 401)
        code, _ = self._req("GET", "/control/status", token=self.read_key)
        self.assertEqual(code, 403)

        # 2. Idempotent ingest + server-side redaction fallback
        batch = {
            "session": {"session_id": "wxid_alice", "display_name": "Alice", "kind": "私聊"},
            "items": [
                {
                    "msg_uid": "srv:101",
                    "local_id": 1,
                    "server_id": 101,
                    "create_time": 1735689600,  # 2025-01-01 08:00 CN
                    "is_send": 1,
                    "local_type": 1,
                    "type_name": "文本消息",
                    "sender_name": "我",
                    "content": "新年快乐，我的手机是 13912345678",
                    "tokens": "新年 快乐 手机",
                },
                {
                    "msg_uid": "srv:102",
                    "local_id": 2,
                    "server_id": 102,
                    "create_time": 1735689660,
                    "is_send": 0,
                    "local_type": 34,
                    "type_name": "语音消息",
                    "sender_name": "Alice",
                    "content": "[语音]",
                    "voice_transcript": "好呀晚上一起吃火锅",
                    "voice_source": "whisper_local",
                    "voice_duration_sec": 3.5,
                    "tokens": "晚上 一起 火锅",
                },
            ],
        }
        code, res = self._req("POST", "/ingest/batch", batch, token=self.admin_key)
        self.assertEqual(code, 200)
        self.assertEqual(res["inserted"], 2)

        # Re-upload exact same batch -> skipped
        code, res2 = self._req("POST", "/ingest/batch", batch, token=self.admin_key)
        self.assertEqual(code, 200)
        self.assertEqual(res2["inserted"], 0)
        self.assertEqual(res2["skipped"], 2)

        # 3. Verify no plaintext API key is stored in SQLite
        rows = self.state.conn.execute("SELECT * FROM api_keys").fetchall()
        for r in rows:
            self.assertNotIn(self.admin_key, str(dict(r)))
            self.assertNotIn(self.read_key, str(dict(r)))

        # 4. MCP initialize, tools/list, chat_search, chat_context, chat_timeline
        code, init_r = self._req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "initialize", "params": {}}, token=self.read_key)
        self.assertEqual(code, 200)
        self.assertEqual(init_r["result"]["serverInfo"]["name"], "wechat-mcp")

        code, sr = self._req(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "chat_search", "arguments": {"keyword": "火锅"}}},
            token=self.read_key,
        )
        self.assertEqual(code, 200)
        sc = sr["result"]["structuredContent"]
        self.assertEqual(sc["count"], 1)
        self.assertEqual(sc["items"][0]["voice_transcript"], "好呀晚上一起吃火锅")

        # Verify phone number was redacted
        code, mr = self._req(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 3, "method": "tools/call", "params": {"name": "chat_messages", "arguments": {"session_id": "wxid_alice", "order": "asc"}}},
            token=self.read_key,
        )
        self.assertEqual(code, 200)
        self.assertNotIn("13912345678", mr["result"]["structuredContent"]["items"][0]["content"])
        self.assertIn("[手机号]", mr["result"]["structuredContent"]["items"][0]["content"])

        # 5. Media disabled by default
        code, merr = self._req(
            "POST",
            "/ingest/media",
            {"session_id": "wxid_alice", "kind": "image", "filename": "a.png", "data_b64": base64.b64encode(b"pngbytes").decode()},
            token=self.admin_key,
        )
        self.assertEqual(code, 403)
        self.assertEqual(merr["error"], "media_disabled")

        # 6. Retroactive redaction via remote control
        code, rres = self._req(
            "POST",
            "/control/redaction/apply",
            {"policy": {"level": "high_risk", "custom_terms": ["火锅"]}},
            token=self.admin_key,
        )
        self.assertEqual(code, 200)
        self.assertEqual(rres["updated"], 1)

        # 7. Create & revoke read key via remote control
        code, kr = self._req("POST", "/control/keys", {"label": "doubao-pc", "scopes": ["read"]}, token=self.admin_key)
        self.assertEqual(code, 200)
        new_kid = kr["key"]["key_id"]
        new_sec = kr["key"]["secret"]
        code, _ = self._req("POST", "/mcp", {"jsonrpc": "2.0", "id": 9, "method": "ping"}, token=new_sec)
        self.assertEqual(code, 200)
        code, _ = self._req("POST", "/control/keys/revoke", {"key_id": new_kid}, token=self.admin_key)
        self.assertEqual(code, 200)
        code, _ = self._req("POST", "/mcp", {"jsonrpc": "2.0", "id": 10, "method": "ping"}, token=new_sec)
        self.assertEqual(code, 401)

        # 8. Delete session & wipe confirmation guard
        code, _ = self._req("POST", "/control/delete/all", {"confirm": "NO"}, token=self.admin_key)
        self.assertEqual(code, 400)
        code, d1 = self._req("POST", "/control/delete/session", {"session_id": "wxid_alice"}, token=self.admin_key)
        self.assertEqual(code, 200)
        self.assertEqual(d1["deleted_messages"], 2)


if __name__ == "__main__":
    unittest.main()
