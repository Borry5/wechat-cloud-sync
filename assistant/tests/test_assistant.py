"""Integration tests for local sync assistant against a real in-process wechat-mcp server."""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import sys
import tempfile
import threading
import unittest
import urllib.request
from http.server import ThreadingHTTPServer
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent.parent
sys.path.insert(0, str(ROOT / "assistant"))
sys.path.insert(0, str(ROOT / "server"))

import config  # noqa: E402
import jobs  # noqa: E402
import server  # noqa: E402
import sync_engine  # noqa: E402
import wechat_local  # noqa: E402


def _encode_varint(n: int) -> bytes:
    out = bytearray()
    while True:
        b = n & 0x7F
        n >>= 7
        if n:
            out.append(b | 0x80)
        else:
            out.append(b)
            return bytes(out)


def _make_packed_voicetrans(text: str) -> bytes:
    inner_bytes = text.encode("utf-8")
    sub = _encode_varint((2 << 3) | 2) + _encode_varint(len(inner_bytes)) + inner_bytes
    return _encode_varint((5 << 3) | 2) + _encode_varint(len(sub)) + sub


class TestAssistantEndToEnd(unittest.TestCase):
    def setUp(self) -> None:
        self.tmp = tempfile.TemporaryDirectory()
        self.base = Path(self.tmp.name)
        os.environ["WX_SYNC_HOME"] = str(self.base / "sync_home")

        # Build synthetic decrypted WeChat 4.x folder
        self.dec = self.base / "export" / "decrypted" / "wxid_owner_1234"
        (self.dec / "contact").mkdir(parents=True)
        (self.dec / "message").mkdir(parents=True)

        cdb = sqlite3.connect(self.dec / "contact" / "contact.db")
        cdb.execute("CREATE TABLE contact (username TEXT, remark TEXT, nick_name TEXT, alias TEXT)")
        cdb.executemany(
            "INSERT INTO contact VALUES (?, ?, ?, ?)",
            [
                ("wxid_alice", "Alice Remark", "AliceNick", ""),
                ("12345@chatroom", "Test Group", "", ""),
            ],
        )
        cdb.commit()
        cdb.close()

        mdb = sqlite3.connect(self.dec / "message" / "message_0.db")
        mdb.execute("CREATE TABLE Name2Id (user_name TEXT)")
        mdb.executemany("INSERT INTO Name2Id VALUES (?)", [("wxid_owner",), ("wxid_alice",), ("12345@chatroom",)])
        t_alice = "Msg_" + hashlib.md5(b"wxid_alice").hexdigest()
        t_grp = "Msg_" + hashlib.md5(b"12345@chatroom").hexdigest()
        for tbl in (t_alice, t_grp):
            mdb.execute(
                f"CREATE TABLE [{tbl}] (local_id INT, server_id INT, local_type INT, real_sender_id INT, create_time INT, message_content TEXT, packed_info_data BLOB)"
            )
        mdb.executemany(
            f"INSERT INTO [{t_alice}] VALUES (?, ?, ?, ?, ?, ?, ?)",
            [
                (1, 1001, 1, 1, 1735689600, "你好 Alice，我的密码是 TopSecret88，手机 13800138000", None),
                (2, 1002, 34, 2, 1735689660, '<msg><voicemsg voicelength="4200"/></msg>', _make_packed_voicetrans("我们去广州喝早茶吧")),
            ],
        )
        mdb.execute(
            f"INSERT INTO [{t_grp}] VALUES (?, ?, ?, ?, ?, ?, ?)",
            (1, 2001, 1, 2, 1735689700, "wxid_alice:\n群消息不应被默认私聊同步", None),
        )
        mdb.commit()
        mdb.close()

        # Boot in-process server
        self.admin_key = "sk-wx-a-integration-test-admin-key-999"
        self.read_key = "sk-wx-r-integration-test-read-key-999"
        self.state = server.AppState(self.base / "srv.db", self.base / "srv_media", admin_key=self.admin_key, read_key=self.read_key)
        self.httpd = ThreadingHTTPServer(("127.0.0.1", 0), server.make_handler(self.state))
        self.port = self.httpd.server_address[1]
        self.thread = threading.Thread(target=self.httpd.serve_forever, daemon=True)
        self.thread.start()

        cfg = config.default_config()
        cfg["server"]["base_url"] = f"http://127.0.0.1:{self.port}"
        cfg["server"]["admin_key"] = self.admin_key
        cfg["local"]["export_home"] = str(self.base / "export")
        cfg["local"]["decrypted_dir"] = str(self.dec)
        self.cfg = cfg
        config.save_config(cfg)

    def tearDown(self) -> None:
        self.httpd.shutdown()
        self.httpd.server_close()
        self.state.close()
        os.environ.pop("WX_SYNC_HOME", None)
        self.tmp.cleanup()

    def test_preview_then_incremental_sync_and_mcp_query(self) -> None:
        # Protobuf helper sanity
        self.assertEqual(wechat_local.parse_packed_voicetrans(_make_packed_voicetrans("测试语音")), "测试语音")

        # 1. Dry run
        prev = sync_engine.run_sync(self.cfg, dry_run=True)
        self.assertTrue(prev["ok"])
        self.assertEqual(prev["messages_scanned"], 2)  # group excluded by default
        self.assertEqual(prev["voice_transcripts_included"], 1)
        self.assertGreaterEqual(prev["redaction_hits"].get("phone", 0), 1)
        self.assertGreaterEqual(prev["redaction_hits"].get("password", 0), 1)

        # 2. First sync
        res = sync_engine.run_sync(self.cfg, dry_run=False)
        self.assertTrue(res["ok"])
        self.assertEqual(res["inserted"], 2)

        # 3. Second sync (cursor skips already synced older msgs; same ts msg skipped idempotently)
        res2 = sync_engine.run_sync(self.cfg, dry_run=False)
        self.assertTrue(res2["ok"])
        self.assertEqual(res2["inserted"], 0)

        # 4. Query via MCP read key
        req = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp",
            data=json.dumps({
                "jsonrpc": "2.0",
                "id": 1,
                "method": "tools/call",
                "params": {"name": "chat_search", "arguments": {"keyword": "早茶"}},
            }).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.read_key}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req, timeout=5) as resp:
            payload = json.loads(resp.read().decode("utf-8"))
        sc = payload["result"]["structuredContent"]
        self.assertEqual(sc["count"], 1)
        self.assertEqual(sc["items"][0]["voice_transcript"], "我们去广州喝早茶吧")
        self.assertEqual(sc["items"][0]["voice_source"], "wechat_packed")
        self.assertFalse(sc["items"][0]["is_send"])
        self.assertEqual(sc["items"][0]["sender"], "Alice Remark")

        # 5. Verify snapshot_before_read preserved owner is_send=True and sender="我"
        req_msgs = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp",
            data=json.dumps({
                "jsonrpc": "2.0",
                "id": 2,
                "method": "tools/call",
                "params": {"name": "chat_messages", "arguments": {"session_id": "wxid_alice", "order": "asc"}},
            }).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.read_key}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_msgs, timeout=5) as resp:
            msgs_p = json.loads(resp.read().decode("utf-8"))
        items = msgs_p["result"]["structuredContent"]["items"]
        self.assertEqual(len(items), 2)
        self.assertTrue(items[0]["is_send"])
        self.assertEqual(items[0]["sender"], "我")
        self.assertFalse(items[1]["is_send"])
        self.assertEqual(items[1]["sender"], "Alice Remark")

        req_st = urllib.request.Request(
            f"http://127.0.0.1:{self.port}/mcp",
            data=json.dumps({
                "jsonrpc": "2.0",
                "id": 3,
                "method": "tools/call",
                "params": {"name": "chat_stats", "arguments": {"session_id": "wxid_alice"}},
            }).encode("utf-8"),
            headers={"Authorization": f"Bearer {self.read_key}", "Content-Type": "application/json"},
            method="POST",
        )
        with urllib.request.urlopen(req_st, timeout=5) as resp:
            st_p = json.loads(resp.read().decode("utf-8"))
        self.assertEqual(st_p["result"]["structuredContent"]["me_count"], 1)
        self.assertEqual(st_p["result"]["structuredContent"]["other_count"], 1)

    def test_job_manager_progress_and_cancel(self) -> None:
        mgr = jobs.JobManager()
        steps = sync_engine.sync_steps_definition(dry_run=True, use_snapshot=True, media_enabled=False)
        ok, started = mgr.start(
            kind="preview",
            title="Test Preview",
            steps=steps,
            worker=lambda h: sync_engine.run_sync(self.cfg, dry_run=True, job=h),
        )
        self.assertTrue(ok)
        self.assertTrue(started["job_id"])
        snap = None
        for _ in range(100):
            snap = mgr.snapshot(since_seq=0)
            if snap and snap["status"] != "running":
                break
            import time
            time.sleep(0.05)
        self.assertIsNotNone(snap)
        assert snap is not None
        self.assertEqual(snap["status"], "done")
        self.assertEqual(snap["overall_pct"], 100.0)
        self.assertEqual(snap["metrics"]["messages_scanned"], 2)
        self.assertEqual(snap["metrics"]["messages_total"], 2)
        self.assertGreater(len(snap["logs"]), 2)
        step_map = {s["key"]: s["status"] for s in snap["steps"]}
        self.assertEqual(step_map["snapshot"], "done")
        self.assertEqual(step_map["index"], "done")
        self.assertEqual(step_map["process"], "done")
        self.assertEqual(step_map["media"], "skipped")

        # Verify cancel on a slow task
        def _slow(h: jobs.JobHandle) -> dict:
            for _ in range(100):
                h.check_cancelled()
                import time
                time.sleep(0.02)
            return {"ok": True}

        ok2, s2 = mgr.start(kind="sync", title="Slow", steps=[{"key": "a", "label": "A"}], worker=_slow)
        self.assertTrue(ok2)
        c_res = mgr.cancel(s2["job_id"])
        self.assertTrue(c_res["ok"])
        snap2 = None
        for _ in range(50):
            snap2 = mgr.snapshot(since_seq=0)
            if snap2 and snap2["status"] != "running":
                break
            import time
            time.sleep(0.03)
        assert snap2 is not None
        self.assertEqual(snap2["status"], "cancelled")

    def test_archive_sync_mode_end_to_end(self) -> None:
        cfg = json.loads(json.dumps(self.cfg))
        cfg["server"]["sync_mode"] = "archive"
        mgr = jobs.JobManager()
        steps = sync_engine.sync_steps_definition(dry_run=False, use_snapshot=True, media_enabled=False)
        ok, _ = mgr.start(
            kind="sync",
            title="Archive Test",
            steps=steps,
            worker=lambda h: sync_engine.run_sync(cfg, dry_run=False, full_rescan=True, job=h),
        )
        self.assertTrue(ok)
        snap = None
        for _ in range(100):
            snap = mgr.snapshot(since_seq=0)
            if snap and snap["status"] != "running":
                break
            import time
            time.sleep(0.05)
        assert snap is not None
        self.assertEqual(snap["status"], "done", msg=str(snap.get("error")))
        self.assertEqual(snap["result"]["sync_mode"], "archive")
        self.assertEqual(snap["result"]["inserted"], 2)
        self.assertEqual(snap["metrics"]["chosen_mode"], "archive")
        self.assertEqual(snap["metrics"]["chunks_done"], 1)
        ov = self.state.conn.execute("SELECT me_count, msg_count FROM sessions WHERE session_id='wxid_alice'").fetchone()
        self.assertEqual((ov["msg_count"], ov["me_count"]), (2, 1))

    def test_stt_hallucination_filter_and_global_cache(self) -> None:
        import voice_stt

        self.assertEqual(voice_stt.clean_whisper_text("(字幕製作:三馬兄)"), "")
        self.assertEqual(voice_stt.clean_whisper_text("请不吝点赞订阅"), "")
        self.assertEqual(voice_stt.clean_whisper_text("."), "")
        self.assertEqual(voice_stt.clean_whisper_text("。"), "")
        self.assertEqual(voice_stt.clean_whisper_text("  明天下午三点见  "), "明天下午三点见")

        st = voice_stt.stt_status(self.cfg)
        self.assertIn("sensevoice_ready", st)
        self.assertIn("sherpa_available", st)
        self.assertIn("pilk_available", st)
        self.assertEqual(st["engine"], "sensevoice")

        cp = voice_stt.stt_cache_path()
        cp.parent.mkdir(parents=True, exist_ok=True)
        cp.write_text(
            json.dumps({"session_id": "wxid_alice", "create_time": 1735689660, "local_id": 2, "text": "本地缓存转写"}, ensure_ascii=False) + "\n",
            encoding="utf-8",
        )
        merged = wechat_local.load_whisper_cache(self.base / "export")
        self.assertEqual(merged.get(("wxid_alice", 1735689660, 2)), "本地缓存转写")

    def test_app_data_paths_and_backup_restore(self) -> None:
        import backup_restore

        # 1. Standard paths exposed via public_config_view
        view = config.public_config_view(self.cfg)
        self.assertEqual(view["paths"]["app_data_dir"], str(config.default_config_dir()))
        self.assertTrue(view["paths"]["decrypted_root"].endswith("decrypted"))

        # 2. Synthetic .xb SQLite backup (XOR single-byte key = 0x5A)
        xb_path = self.base / "nas_test.xb"
        k = 0x5A
        def _xhex(s: str) -> str:
            return bytes(b ^ k for b in s.encode("utf-8")).hex()
        con = sqlite3.connect(xb_path)
        con.execute("CREATE TABLE wx_friend (userName TEXT, conRemark TEXT, nickname TEXT)")
        con.execute("INSERT INTO wx_friend VALUES ('wxid_f1', '老友', 'OldFriend')")
        con.execute("CREATE TABLE wx_backup_history (display TEXT, talkerId TEXT, endTime INT)")
        con.execute("INSERT INTO wx_backup_history VALUES (?, 'wxid_f1', 1735689600)", ("晚上一起吃火锅吧",))
        con.execute("CREATE TABLE wx_chat (session TEXT, create_time INT, msg_type INT, is_send INT, content TEXT)")
        con.execute("INSERT INTO wx_chat VALUES ('wxid_f1', 1735689600, 1, 0, ?)", (_xhex("晚上一起吃火锅吧"),))
        con.execute("INSERT INTO wx_chat VALUES ('wxid_f1', 1735689660, 1, 1, ?)", (_xhex("好啊七点见"),))
        con.execute("INSERT INTO wx_chat VALUES ('wxid_f1', 1735689700, 34, 0, '')")
        con.commit()
        con.close()

        sc_xb = backup_restore.scan_backup(str(xb_path))
        self.assertTrue(sc_xb["ok"])
        self.assertEqual(sc_xb["format"], "xb_sqlite")
        self.assertTrue(sc_xb["key_auto_recoverable"])
        res_xb = backup_restore.restore_xb_backup(str(xb_path), self.base / "out_xb")
        self.assertTrue(res_xb["ok"])
        self.assertEqual((res_xb["messages"], res_xb["me_messages"], res_xb["voices"]), (3, 1, 1))
        idx_obj = json.loads((self.base / "out_xb" / "index.json").read_text(encoding="utf-8"))
        lines = [json.loads(ln) for ln in (self.base / "out_xb" / idx_obj["items"][0]["file"]).read_text(encoding="utf-8").splitlines()]
        self.assertEqual(lines[0]["c"], "晚上一起吃火锅吧")
        self.assertEqual(lines[1]["c"], "好啊七点见")
        self.assertTrue(lines[1]["me"])

        # 3. Synthetic WeChat 4.x RMFH/RMFT AES-256-GCM ChatPackage
        bk_dir = self.base / "xwechat_backup" / "wxid_owner" / "dev" / "files" / "1" / "abc" / "ChatPackage"
        bk_dir.mkdir(parents=True)
        aes_key = bytes.fromhex("00112233445566778899aabbccddeeff00112233445566778899aabbccddeeff")
        nonce = b"\x01\x02\x03\x04\x05\x06\x07\x08\x09\x0a\x0b\x0c"
        try:
            from Crypto.Cipher import AES  # type: ignore
            has_crypto = True
        except Exception:
            has_crypto = False
        if has_crypto:
            cipher = AES.new(aes_key, AES.MODE_GCM, nonce=nonce)
            ct, tag = cipher.encrypt_and_digest(b"\x0a\x18" + "你好这是备份消息测试".encode("utf-8"))
            rmfh = b"RMFH" + b"\x00" * 15 + nonce + b"\x00" * (128 - 31)
            rmft = b"RMFT" + b"\x00" * 6 + tag + b"\x00" * (128 - 26)
            (bk_dir / "1735689600000-1798122427000").write_bytes(rmfh + ct + rmft)
            sc_r = backup_restore.scan_backup(str(self.base / "xwechat_backup"), after_ts=1735689600)
            self.assertTrue(sc_r["ok"])
            self.assertEqual(sc_r["format"], "rmfh_xwechat")
            self.assertEqual(sc_r["incremental_packages"], 1)
            no_key = backup_restore.restore_rmfh_backup(str(self.base / "xwechat_backup"))
            self.assertFalse(no_key["ok"])
            self.assertEqual(no_key["status"], "key_required")
            with_key = backup_restore.restore_rmfh_backup(str(self.base / "xwechat_backup"), self.base / "out_rmfh", key_hex=aes_key.hex())
            self.assertTrue(with_key["ok"])
            self.assertEqual(with_key["gcm_tag_verified"], 1)
            pkg_json = json.loads((self.base / "out_rmfh" / "packages" / "1735689600000-1798122427000.json").read_text(encoding="utf-8"))
            self.assertTrue(any("你好这是备份消息测试" in s for s in pkg_json["strings"]))

    def test_server_profiles_media_extract_and_qq_sync(self) -> None:
        import media_archive
        import qq_local

        # 1. Server profile export/import/validation
        prof = config.export_server_profile(self.cfg, name="local-test", include_secrets=True)
        self.assertEqual(prof["schema"], "wechat-cloud-sync.server-profile.v1")
        cfg2 = config.default_config()
        config.apply_server_profile(cfg2, {
            "name": "alt-srv",
            "url": f"http://127.0.0.1:{self.port}/mcp",
            "key": self.admin_key,
            "sync_mode": "archive",
        })
        self.assertEqual(cfg2["server"]["base_url"], f"http://127.0.0.1:{self.port}")
        self.assertEqual(cfg2["active_profile"], "alt-srv")
        with self.assertRaises(ValueError):
            config.parse_server_profile({"base_url": "ftp://invalid"})

        # 2. Optional incremental local media extraction
        src_m = self.base / "media_src"
        src_m.mkdir()
        (src_m / "pic.jpg").write_bytes(b"\xff\xd8\xff" + b"0" * 100)
        (src_m / "clip.mp4").write_bytes(b"mp4data")
        (src_m / "doc.pdf").write_bytes(b"%PDF-1.4")
        (src_m / "._pic.jpg").write_bytes(b"junk")
        dst_m = self.base / "media_dst"
        r1 = media_archive.extract_media_files([src_m], dst_m, {"enabled": True, "images": True, "video": True, "documents": False})
        self.assertTrue(r1["ok"])
        self.assertEqual((r1["copied"], r1["skipped"]), (2, 0))
        self.assertTrue((dst_m / "images" / "pic.jpg").is_file())
        self.assertTrue((dst_m / "video" / "clip.mp4").is_file())
        self.assertFalse((dst_m / "documents" / "doc.pdf").exists())
        r2 = media_archive.extract_media_files([src_m], dst_m, {"enabled": True, "images": True, "video": True})
        self.assertEqual((r2["copied"], r2["skipped"]), (0, 2))

        # 3. QQ export import & unified sync to MCP server
        qq_json = self.base / "qq_sample.json"
        qq_json.write_text(json.dumps({
            "conversation": {"id": "123456", "name": "QQ好友", "type": "direct"},
            "messages": [
                {"timestamp": 1735689600, "is_send": True, "sender_name": "我", "content": "QQ 同步测试我方消息"},
                {"timestamp": 1735689660, "is_send": False, "sender_name": "QQ好友", "content": "QQ 收到啦"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        qi = qq_local.import_qq_export(qq_json, account_name="acct1")
        self.assertTrue(qi["ok"])
        self.assertEqual((qi["messages"], qi["me_messages"]), (2, 1))

        qq_cfg = json.loads(json.dumps(self.cfg))
        qq_cfg["scope"]["sync_sources"] = "qq"
        qq_cfg["local"]["decrypted_dir"] = ""
        res_qq = sync_engine.run_sync(qq_cfg, dry_run=False, full_rescan=True)
        self.assertTrue(res_qq["ok"])
        self.assertEqual(res_qq["inserted"], 2)
        row_q = self.state.conn.execute("SELECT msg_count, me_count, display_name FROM sessions WHERE session_id='qq:123456'").fetchone()
        self.assertEqual((row_q["msg_count"], row_q["me_count"], row_q["display_name"]), (2, 1, "[QQ] QQ好友"))

    def test_context_redaction_cloud_drop_and_agent_logs(self) -> None:
        import logger
        import qq_local
        import redaction

        # 1. Context-aware OTP + password follow-up detection
        d1 = redaction.detect_sensitive("482910", ["帮我看下验证码多少"], {"level": "high_risk"}, apply_redact=True)
        self.assertIn("otp", d1["tags"])
        self.assertEqual(d1["risk"], "high")
        self.assertIn("脱敏", d1["text"])
        d2 = redaction.detect_sensitive("普通晚安消息", ["你好"], {"level": "high_risk"}, apply_redact=False)
        self.assertEqual(d2["tags"], [])
        self.assertEqual(d2["risk"], "none")

        # 2. cloud_sync_mode='drop' skips sensitive messages while syncing normal ones
        qq_json = self.base / "qq_sens.json"
        qq_json.write_text(json.dumps({
            "conversation": {"id": "778899", "name": "敏感测试", "type": "direct"},
            "messages": [
                {"timestamp": 1735689700, "is_send": False, "sender_name": "对方", "content": "验证码多少？"},
                {"timestamp": 1735689710, "is_send": True, "sender_name": "我", "content": "482910"},
                {"timestamp": 1735689720, "is_send": True, "sender_name": "我", "content": "明天一起吃饭吧"},
            ],
        }, ensure_ascii=False), encoding="utf-8")
        qi = qq_local.import_qq_export(qq_json, account_name="sensacct")
        self.assertTrue(qi["ok"])
        drop_cfg = json.loads(json.dumps(self.cfg))
        drop_cfg["scope"]["sync_sources"] = "qq"
        drop_cfg["local"]["decrypted_dir"] = ""
        drop_cfg["redaction"] = {**drop_cfg.get("redaction", {}), "enabled": True, "level": "high_risk", "cloud_sync_mode": "drop", "context_detect": True, "auto_tag": True}
        res = sync_engine.run_sync(drop_cfg, dry_run=False, full_rescan=True)
        self.assertTrue(res["ok"])
        self.assertEqual(res["dropped_sensitive"], 1)
        self.assertIn("timing_ms", res)
        self.assertIn("otp", res["sensitive_by_tag"])
        cnt = self.state.conn.execute("SELECT COUNT(*) FROM messages WHERE session_id='qq:778899' AND content='482910'").fetchone()[0]
        self.assertEqual(cnt, 0)

        # 3. Structured logger scrubs API keys & filters by level
        logger.clear_events()
        dummy_a = "sk-wx-" + "a-DUMMYTESTKEY123456"
        dummy_r = "sk-wx-" + "r-DUMMYSECRET123456"
        logger.log_event("info", "cli", "ok message", {"admin_key": dummy_a})
        logger.log_event("error", "sync", f"boom {dummy_r}")
        errs = logger.read_events(tail=10, level="error")
        self.assertEqual(len(errs), 1)
        self.assertNotIn("DUMMYSECRET", errs[0]["msg"])
        infos = logger.read_events(tail=10, component="cli")
        self.assertEqual(infos[0]["data"]["admin_key"], "***")

        # 4. export_local_text honors local_storage_mode='drop' and 'redact'
        exp_drop = self.base / "exp_drop"
        r_drop = sync_engine.export_local_text(
            {**drop_cfg, "redaction": {**drop_cfg["redaction"], "local_storage_mode": "drop"}},
            exp_drop,
            source="qq",
        )
        self.assertTrue(r_drop["ok"])
        self.assertEqual(r_drop["sensitive_dropped"], 1)
        exp_red = self.base / "exp_red"
        r_red = sync_engine.export_local_text(
            {**drop_cfg, "redaction": {**drop_cfg["redaction"], "local_storage_mode": "redact"}},
            exp_red,
            source="qq",
        )
        self.assertTrue(r_red["ok"])
        self.assertEqual(r_red["sensitive_dropped"], 0)
        self.assertEqual(r_red["sensitive_flagged"], 1)
        jtext = next((exp_red / "sessions").glob("*.jsonl")).read_text(encoding="utf-8")
        self.assertNotIn("482910", jtext)
        self.assertIn("otp", jtext)

        # 5. Cloud DB persists sensitivity_tags when cloud_sync_mode='allow' or 'redact'
        tag_cfg = json.loads(json.dumps(self.cfg))
        tag_cfg["scope"]["sync_sources"] = "qq"
        tag_cfg["local"]["decrypted_dir"] = ""
        tag_cfg["redaction"] = {**tag_cfg.get("redaction", {}), "enabled": True, "level": "high_risk", "cloud_sync_mode": "redact", "context_detect": True, "auto_tag": True}
        r_tag = sync_engine.run_sync(tag_cfg, dry_run=False, full_rescan=True)
        self.assertTrue(r_tag["ok"])
        trow = self.state.conn.execute("SELECT sensitivity_tags FROM messages WHERE session_id='qq:778899' AND content LIKE '%脱敏%'").fetchone()
        self.assertIsNotNone(trow)
        self.assertIn("otp", trow["sensitivity_tags"])

    def test_permissions_probe_and_guidance(self) -> None:
        import permissions

        ok_dir = self.base / "wc_ok"
        ok_dir.mkdir(parents=True, exist_ok=True)
        cfg_p = json.loads(json.dumps(self.cfg))
        cfg_p["local"]["wechat_data_root"] = str(ok_dir)
        cfg_p["local"]["qq_data_root"] = str(self.base / "qq_missing")
        res = permissions.check_permissions(cfg_p)
        self.assertTrue(res["ok"])
        self.assertEqual(res["items"]["wechat"]["status"], "ok")
        self.assertEqual(res["items"]["qq"]["status"], "missing")
        self.assertIn("summary", res)
        self.assertIn("guidance", res)


if __name__ == "__main__":
    unittest.main()
