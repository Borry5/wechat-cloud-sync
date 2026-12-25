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

    def test_upsert_updates_is_send_and_preserves_voice_source(self) -> None:
        # Simulate prior wrong ingest (is_send=0 on both srv: and loc:...:0 rows)
        st, _ = self._req("POST", "/ingest/batch", {
            "session": {"session_id": "wxid_bob", "display_name": "Bob", "kind": "私聊"},
            "items": [
                {
                    "msg_uid": "srv:9001", "local_id": 1, "server_id": 9001, "create_time": 1735689600,
                    "is_send": 0, "sender_id": "wxid_bob", "sender_name": "Bob",
                    "local_type": 34, "content": "[语音]", "voice_transcript": "你好呀", "voice_source": "sensevoice_local",
                },
                {
                    "msg_uid": "loc:2:1735689660:0", "local_id": 2, "server_id": 0, "create_time": 1735689660,
                    "is_send": 0, "sender_id": "wxid_bob", "sender_name": "Bob",
                    "local_type": 1, "content": "本地发送",
                },
            ],
        }, self.admin_key)
        self.assertEqual(st, 200)
        # Re-upsert corrected is_send=1 (voice_source passed as whisper_local should NOT clobber sensevoice_local)
        st, res = self._req("POST", "/ingest/batch", {
            "session": {"session_id": "wxid_bob", "display_name": "Bob", "kind": "私聊"},
            "items": [
                {
                    "msg_uid": "srv:9001", "local_id": 1, "server_id": 9001, "create_time": 1735689600,
                    "is_send": 1, "sender_id": "wxid_me", "sender_name": "我",
                    "local_type": 34, "content": "[语音]", "voice_transcript": "你好呀", "voice_source": "whisper_local",
                },
                {
                    "msg_uid": "loc:2:1735689660:1", "local_id": 2, "server_id": 0, "create_time": 1735689660,
                    "is_send": 1, "sender_id": "wxid_me", "sender_name": "我",
                    "local_type": 1, "content": "本地发送",
                },
            ],
        }, self.admin_key)
        self.assertEqual(st, 200)
        self.assertEqual(res["inserted"], 0)
        self.assertEqual(res["updated"], 2)
        rows = self.state.conn.execute(
            "SELECT msg_uid, is_send, sender_name, voice_source FROM messages WHERE session_id='wxid_bob' ORDER BY create_time ASC"
        ).fetchall()
        self.assertEqual(len(rows), 2)
        self.assertEqual((rows[0]["is_send"], rows[0]["sender_name"], rows[0]["voice_source"]), (1, "我", "sensevoice_local"))
        self.assertEqual((rows[1]["msg_uid"], rows[1]["is_send"], rows[1]["sender_name"]), ("loc:2:1735689660:1", 1, "我"))
        sess = self.state.conn.execute("SELECT msg_count, me_count FROM sessions WHERE session_id='wxid_bob'").fetchone()
        self.assertEqual((sess["msg_count"], sess["me_count"]), (2, 2))

    def test_archive_ingest_and_path_traversal_guard(self) -> None:
        import io
        import tarfile

        def _make_tar(entries: list[tuple[str, bytes]]) -> bytes:
            buf = io.BytesIO()
            with tarfile.open(fileobj=buf, mode="w:gz") as tf:
                for name, data in entries:
                    ti = tarfile.TarInfo(name)
                    ti.size = len(data)
                    tf.addfile(ti, io.BytesIO(data))
            return buf.getvalue()

        jsonl = "\n".join([
            json.dumps({"type": "session", "session_id": "wxid_arch", "display_name": "ArchiveTest", "kind": "私聊"}),
            json.dumps({"type": "msg", "item": {
                "session_id": "wxid_arch", "msg_uid": "srv:501", "create_time": 1735690000,
                "is_send": 1, "local_type": 1, "content": "我的手机 13800138000", "tokens": "手机",
            }}),
            json.dumps({"type": "msg", "item": {
                "session_id": "wxid_arch", "msg_uid": "srv:502", "create_time": 1735690060,
                "is_send": 0, "local_type": 34, "content": "[语音]", "voice_transcript": "打包测试成功", "tokens": "打包 测试",
            }}),
        ]).encode("utf-8")
        manifest = json.dumps({"version": 1, "chunk_index": 1, "messages": 2}).encode("utf-8")
        good_tar = _make_tar([("manifest.json", manifest), ("messages.jsonl", jsonl)])

        req = urllib.request.Request(
            self.base + "/ingest/archive",
            data=good_tar,
            headers={"Authorization": f"Bearer {self.admin_key}", "Content-Type": "application/gzip", "X-Source-Host": "test-mac"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=10) as resp:
            res = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(res["inserted"], 2)
        self.assertGreater(res["unpacked_bytes"], 0)

        # Re-upload -> idempotently skipped
        with urllib.request.urlopen(req, timeout=10) as resp:
            res2 = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(res2["inserted"], 0)
        self.assertEqual(res2["skipped"], 2)

        # Reject path traversal entry
        bad_tar = _make_tar([("../evil.txt", b"boom"), ("messages.jsonl", jsonl)])
        bad_req = urllib.request.Request(
            self.base + "/ingest/archive",
            data=bad_tar,
            headers={"Authorization": f"Bearer {self.admin_key}", "Content-Type": "application/gzip"},
            method="POST",
        )
        with self.assertRaises(urllib.error.HTTPError) as ctx:
            urllib.request.urlopen(bad_req, timeout=10)
        self.assertEqual(ctx.exception.code, 400)


class TestOAuthAndAdminPanel(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.db_path = Path(self.tmp.name) / "chat.db"
        self.media_dir = Path(self.tmp.name) / "media"
        self.admin_key = "sk-wx-a-oauth-admin-key-1234567890"
        self.read_key = "sk-wx-r-oauth-read-key-1234567890"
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

    def _raw_req(self, method: str, path: str, body: bytes | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], bytes]:
        hdrs = dict(headers or {})
        req = urllib.request.Request(self.base + path, data=body, headers=hdrs, method=method)

        class _NoRedir(urllib.request.HTTPRedirectHandler):
            def redirect_request(self, req, fp, code, msg, headers, newurl):
                return None

        opener = urllib.request.build_opener(_NoRedir)
        try:
            with opener.open(req, timeout=10) as resp:
                return resp.status, {k.lower(): v for k, v in resp.headers.items()}, resp.read()
        except urllib.error.HTTPError as e:
            return e.code, {k.lower(): v for k, v in e.headers.items()}, e.read()

    def _json_req(self, method: str, path: str, body: dict | None = None, headers: dict[str, str] | None = None) -> tuple[int, dict[str, str], dict]:
        hdrs = dict(headers or {})
        raw = None
        if body is not None:
            raw = json.dumps(body).encode("utf-8")
            hdrs["Content-Type"] = "application/json"
        st, rh, data = self._raw_req(method, path, raw, hdrs)
        return st, rh, json.loads(data.decode("utf-8")) if data else {}

    def test_oauth_dcr_pkce_pair_code_and_mcp(self) -> None:
        import hashlib
        import re
        import urllib.parse

        # 1. Discovery metadata endpoints
        st, _, prm = self._json_req("GET", "/.well-known/oauth-protected-resource")
        self.assertEqual(st, 200)
        self.assertIn("resource", prm)
        st, _, prm2 = self._json_req("GET", "/.well-known/oauth-protected-resource/wx-mcp/mcp")
        self.assertEqual(st, 200)
        st, _, asm = self._json_req("GET", "/.well-known/oauth-authorization-server")
        self.assertEqual(st, 200)
        self.assertIn("S256", asm["code_challenge_methods_supported"])

        # 2. Unauthorized /mcp emits RFC 9728 WWW-Authenticate resource_metadata
        st, rh, _ = self._json_req("POST", "/mcp", {"jsonrpc": "2.0", "id": 1, "method": "ping"})
        self.assertEqual(st, 401)
        self.assertIn("resource_metadata=", rh.get("www-authenticate", ""))

        # 3. Dynamic Client Registration
        redir = "http://127.0.0.1:43210/callback"
        st, _, reg = self._json_req("POST", "/oauth/register", {"client_name": "Cursor Test", "redirect_uris": [redir]})
        self.assertEqual(st, 201)
        cid = reg["client_id"]

        # 4. Generate 6-digit pairing code via control API
        st, _, pair = self._json_req("POST", "/control/oauth/pair-code", {"label": "Cursor"}, {"Authorization": f"Bearer {self.admin_key}"})
        self.assertEqual(st, 200)
        pair_code = pair["pair_code"]
        self.assertEqual(len(pair_code), 6)

        # 5. Begin authorize with PKCE S256
        verifier = "v" * 48
        challenge = base64.urlsafe_b64encode(hashlib.sha256(verifier.encode("ascii")).digest()).rstrip(b"=").decode("ascii")
        qs = urllib.parse.urlencode({
            "client_id": cid,
            "redirect_uri": redir,
            "response_type": "code",
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "xyz123",
        })
        st, _, html_b = self._raw_req("GET", f"/oauth/authorize?{qs}")
        self.assertEqual(st, 200)
        m = re.search(r'name="csrf_token" value="([^"]+)"', html_b.decode("utf-8"))
        self.assertIsNotNone(m)
        csrf = m.group(1)

        # 6. Approve using pairing code
        form = urllib.parse.urlencode({"csrf_token": csrf, "credential": pair_code, "action": "approve"}).encode("utf-8")
        st, rh, _ = self._raw_req("POST", "/oauth/authorize", form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 302)
        loc = urllib.parse.urlsplit(rh["location"])
        params = urllib.parse.parse_qs(loc.query)
        self.assertEqual(params["state"][0], "xyz123")
        auth_code = params["code"][0]

        # 7. Exchange code -> token pair
        tok_form = urllib.parse.urlencode({
            "grant_type": "authorization_code",
            "code": auth_code,
            "redirect_uri": redir,
            "code_verifier": verifier,
            "client_id": cid,
        }).encode("utf-8")
        st, _, raw_tok = self._raw_req("POST", "/oauth/token", tok_form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 200)
        toks = json.loads(raw_tok.decode("utf-8"))
        self.assertTrue(toks["access_token"].startswith("wx_oa_"))

        # 8. Call MCP with OAuth access token
        st, _, mcp_r = self._json_req(
            "POST",
            "/mcp",
            {"jsonrpc": "2.0", "id": 2, "method": "tools/call", "params": {"name": "chat_whoami", "arguments": {}}},
            {"Authorization": f"Bearer {toks['access_token']}"},
        )
        self.assertEqual(st, 200)
        self.assertFalse(mcp_r["result"]["isError"])

        # 9. Rotate refresh token
        rt_form = urllib.parse.urlencode({
            "grant_type": "refresh_token",
            "refresh_token": toks["refresh_token"],
            "client_id": cid,
        }).encode("utf-8")
        st, _, raw_rt = self._raw_req("POST", "/oauth/token", rt_form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 200)
        toks2 = json.loads(raw_rt.decode("utf-8"))
        self.assertNotEqual(toks2["access_token"], toks["access_token"])

        # 10. Replay original auth code -> revokes tokens minted from that auth code
        st, _, _ = self._raw_req("POST", "/oauth/token", tok_form, {"Content-Type": "application/x-www-form-urlencoded"})
        self.assertEqual(st, 400)
        st, _, _ = self._json_req("POST", "/mcp", {"jsonrpc": "2.0", "id": 3, "method": "ping"}, {"Authorization": f"Bearer {toks2['access_token']}"})
        self.assertEqual(st, 401)

    def test_admin_setup_login_totp_and_comm_key(self) -> None:
        import panel_auth

        # 1. Initially requires setup
        st, _, sess = self._json_req("GET", "/admin/session")
        self.assertEqual(st, 200)
        self.assertTrue(sess["setup_required"])

        # 2. Setup rejected without valid bootstrap key
        st, _, _ = self._json_req("POST", "/admin/setup", {"username": "borry", "password": "StrongPassword!123", "bootstrap_key": "wrong"})
        self.assertEqual(st, 403)

        # 3. Setup succeeds with admin key
        st, rh, setup_r = self._json_req("POST", "/admin/setup", {"username": "borry", "password": "StrongPassword!123", "bootstrap_key": self.admin_key})
        self.assertEqual(st, 200)
        cookie = rh["set-cookie"].split(";", 1)[0]
        csrf = setup_r["csrf_token"]

        # 4. Second setup blocked
        st, _, _ = self._json_req("POST", "/admin/setup", {"username": "other", "password": "StrongPassword!123", "bootstrap_key": self.admin_key})
        self.assertEqual(st, 409)

        # 5. CSRF required for POST /admin/*
        st, _, _ = self._json_req("POST", "/admin/comm-keys", {"label": "mac", "scope": "all"}, {"Cookie": cookie})
        self.assertEqual(st, 403)

        # 6. Create communication key and enable enforcement
        st, _, ck = self._json_req(
            "POST",
            "/admin/comm-keys",
            {"label": "mac", "scope": "all"},
            {"Cookie": cookie, "X-WX-CSRF": csrf},
        )
        self.assertEqual(st, 200)
        comm_secret = ck["key"]["secret"]
        self.assertTrue(comm_secret.startswith("wx_comm_"))

        st, _, _ = self._json_req(
            "POST",
            "/admin/comm-keys/policy",
            {"require_comm_key": True},
            {"Cookie": cookie, "X-WX-CSRF": csrf},
        )
        self.assertEqual(st, 200)

        # 7. /control/status now requires X-Comm-Key
        st, _, _ = self._json_req("GET", "/control/status", headers={"Authorization": f"Bearer {self.admin_key}"})
        self.assertEqual(st, 401)
        st, _, _ = self._json_req("GET", "/control/status", headers={"Authorization": f"Bearer {self.admin_key}", "X-Comm-Key": comm_secret})
        self.assertEqual(st, 200)

        # 8. TOTP enable + login check
        st, _, tb = self._json_req("POST", "/admin/totp/begin", {}, {"Cookie": cookie, "X-WX-CSRF": csrf})
        self.assertEqual(st, 200)
        import base64 as b64
        import time as tm
        sec_b32 = tb["secret"]
        pad = "=" * (-len(sec_b32) % 8)
        code6 = panel_auth._hotp(b64.b32decode(sec_b32 + pad, casefold=True), int(tm.time() // 30))
        st, _, _ = self._json_req("POST", "/admin/totp/confirm", {"code": code6}, {"Cookie": cookie, "X-WX-CSRF": csrf})
        self.assertEqual(st, 200)
        st, _, _ = self._json_req("POST", "/admin/login", {"username": "borry", "password": "StrongPassword!123"})
        self.assertEqual(st, 401)
        st, _, _ = self._json_req("POST", "/admin/login", {"username": "borry", "password": "StrongPassword!123", "totp": code6})
        self.assertEqual(st, 200)

    def test_local_mode_keys_and_oauth_default(self) -> None:
        import os
        import oauth

        with tempfile.TemporaryDirectory() as td:
            old_home = os.environ.get("WX_SYNC_HOME")
            old_pub = os.environ.get("WX_MCP_PUBLIC_URL")
            old_host = os.environ.get("WX_MCP_HOST")
            old_port = os.environ.get("WX_MCP_PORT")
            try:
                os.environ["WX_SYNC_HOME"] = td
                os.environ.pop("WX_MCP_PUBLIC_URL", None)
                os.environ["WX_MCP_HOST"] = "127.0.0.1"
                os.environ["WX_MCP_PORT"] = "19876"
                self.assertEqual(oauth.public_base(), "http://127.0.0.1:19876")
                st_dir = Path(td) / "mcp-local"
                ak1, rk1, created1 = server._ensure_local_keys(st_dir)
                self.assertTrue(created1)
                self.assertTrue(ak1.startswith("sk-wx-a-"))
                self.assertTrue(rk1.startswith("sk-wx-r-"))
                ak2, rk2, created2 = server._ensure_local_keys(st_dir)
                self.assertFalse(created2)
                self.assertEqual((ak1, rk1), (ak2, rk2))
                cp = server._configure_assistant_local("http://127.0.0.1:19876", ak1)
                cfg_obj = json.loads(cp.read_text(encoding="utf-8"))
                self.assertEqual(cfg_obj["server"]["base_url"], "http://127.0.0.1:19876")
                self.assertEqual(cfg_obj["server"]["admin_key"], ak1)
            finally:
                for k, v in (
                    ("WX_SYNC_HOME", old_home),
                    ("WX_MCP_PUBLIC_URL", old_pub),
                    ("WX_MCP_HOST", old_host),
                    ("WX_MCP_PORT", old_port),
                ):
                    if v is None:
                        os.environ.pop(k, None)
                    else:
                        os.environ[k] = v

    def test_same_read_key_queries_wechat_and_qq_with_source_filter(self) -> None:
        import mcp_tools
        with tempfile.TemporaryDirectory() as td:
            p = Path(td) / "t.db"
            conn = db.connect(p)
            try:
                db.ensure_schema(conn)
                db.upsert_batch(
                    conn,
                    session={"session_id": "wxid_abc", "display_name": "微信好友", "kind": "私聊"},
                    items=[{"msg_uid": "w1", "create_time": 1735689600, "is_send": 1, "content": "微信测试"}],
                )
                db.upsert_batch(
                    conn,
                    session={"session_id": "qq:12345", "display_name": "[QQ] QQ好友", "kind": "私聊"},
                    items=[{"msg_uid": "q1", "create_time": 1735689660, "is_send": 0, "content": "QQ测试"}],
                )
                ctx = mcp_tools.ToolContext(conn=conn, key_id="k1", scopes=["read"], now=1735689700)
                ov = mcp_tools.call("chat_overview", {}, ctx)
                self.assertEqual(ov["messages"], 2)
                self.assertEqual({x["source"]: x["sessions"] for x in ov["by_source"]}, {"wechat": 1, "qq": 1})
                all_s = mcp_tools.call("chat_list_sessions", {}, ctx)
                self.assertEqual(all_s["total"], 2)
                qq_s = mcp_tools.call("chat_list_sessions", {"source": "qq"}, ctx)
                self.assertEqual([x["session_id"] for x in qq_s["items"]], ["qq:12345"])
                wc_s = mcp_tools.call("chat_list_sessions", {"source": "wechat"}, ctx)
                self.assertEqual([x["session_id"] for x in wc_s["items"]], ["wxid_abc"])
                st = db.server_status(conn, p, Path(td) / "media")
                self.assertEqual(st["messages"], 2)
                self.assertTrue(st["stats_exact"])

                # v1.8.1: resolve_session, chat_day_log(md), sensitivity_tags persistence & tag filter
                db.upsert_batch(
                    conn,
                    session={"session_id": "wxid_tag", "display_name": "财务测试", "kind": "私聊"},
                    items=[{"msg_uid": "t1", "create_time": 1735689690, "is_send": 1, "content": "验证码 [验证码]", "sensitivity_tags": "otp,credential"}],
                )
                md_msg = mcp_tools.call("chat_messages", {"session_id": "QQ好友", "format": "md"}, ctx)
                self.assertEqual(md_msg["session_id"], "qq:12345")
                self.assertIn("QQ测试", md_msg["markdown"])
                with self.assertRaises(mcp_tools.ToolError):
                    mcp_tools.call("chat_messages", {"session_id": "不存在的会话XYZ"}, ctx)
                dlog = mcp_tools.call("chat_day_log", {"from": "2025-01-01", "to": "2025-01-02", "format": "md"}, ctx)
                self.assertEqual(dlog["total"], 3)
                self.assertIn("「[QQ] QQ好友」", dlog["markdown"])
                self.assertIn("otp", dlog["markdown"])
                tagged = mcp_tools.call("chat_search", {"keyword": "验证码", "tag": "otp"}, ctx)
                self.assertEqual(tagged["count"], 1)
                self.assertEqual(tagged["items"][0]["sensitivity_tags"], ["credential", "otp"])
            finally:
                conn.close()


if __name__ == "__main__":
    unittest.main()
