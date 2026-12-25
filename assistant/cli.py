#!/usr/bin/env python3
"""Cross-platform Agent-friendly CLI entrypoint for WeChat Cloud Sync Assistant.

Designed for both humans and AI agents (Codex, WorkBuddy, Claude Code, Antigravity).
All operational commands emit deterministic JSON with explicit exit codes.
"""

from __future__ import annotations

import argparse
import json
import os
import subprocess
import sys
import time
import urllib.error
import urllib.request
from collections import Counter, deque
from pathlib import Path
from typing import Any

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import backup_restore  # noqa: E402
import config  # noqa: E402
import logger  # noqa: E402
import media_archive  # noqa: E402
import permissions  # noqa: E402
import qq_local  # noqa: E402
import redaction  # noqa: E402
import scheduler  # noqa: E402
import server_control  # noqa: E402
import sync_engine  # noqa: E402
import voice_stt  # noqa: E402
import web_ui  # noqa: E402
import wechat_local  # noqa: E402


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def _coerce_value(raw: str) -> Any:
    s = raw.strip()
    low = s.lower()
    if low in ("true", "on", "yes"):
        return True
    if low in ("false", "off", "no"):
        return False
    if low == "null":
        return None
    if s.startswith("{") or s.startswith("["):
        try:
            return json.loads(s)
        except json.JSONDecodeError:
            pass
    try:
        return int(s)
    except ValueError:
        pass
    try:
        return float(s)
    except ValueError:
        return raw


def _get_dotted(obj: dict[str, Any], key: str) -> tuple[bool, Any]:
    cur: Any = obj
    for part in key.split("."):
        if isinstance(cur, dict) and part in cur:
            cur = cur[part]
        else:
            return False, None
    return True, cur


def _set_dotted(obj: dict[str, Any], key: str, value: Any) -> None:
    parts = [p for p in key.split(".") if p]
    if not parts:
        raise ValueError("empty key")
    cur: Any = obj
    for part in parts[:-1]:
        if part not in cur or not isinstance(cur[part], dict):
            cur[part] = {}
        cur = cur[part]
    cur[parts[-1]] = value


def _app_probe(port: int = 8799) -> dict[str, Any]:
    url = f"http://127.0.0.1:{port}/"
    opener = urllib.request.build_opener(urllib.request.ProxyHandler({}))
    t0 = time.monotonic()
    try:
        with opener.open(url, timeout=2.5) as resp:
            return {"running": resp.status == 200, "http_status": resp.status, "url": url, "latency_ms": int((time.monotonic() - t0) * 1000)}
    except Exception as exc:
        return {"running": False, "url": url, "error": str(exc)}


def _capabilities(cfg: dict[str, Any]) -> dict[str, Any]:
    return {
        "ok": True,
        "cli": "wechat-sync",
        "schema": "wechat-cloud-sync.cli-capabilities.v1",
        "commands": {
            "capabilities": "List CLI commands, OS paths, and active policy (this manifest)",
            "status": "Show local decrypted DBs, STT engine, and server status",
            "permissions": "Check local read/write access (WeChat, QQ, removable volumes) and print macOS Settings guidance",
            "diag": "Run full troubleshooting diagnostics (latency, logs, errors, redacted config)",
            "paths": "Show OS-standard app data & log directories",
            "logs": "Read/filter/clear structured events.jsonl or app.log (--tail, --level, --component, --app-log, --clear)",
            "config": "Get/set configuration safely without printing secrets (get [key] | set key value)",
            "server": "Manage server profiles & test latency (list | select NAME | test)",
            "server-import": "Import server connection profile JSON (--test)",
            "server-export": "Export server connection profile JSON (--name, --include-secrets, --out)",
            "app": "Control desktop app process (status | start | stop)",
            "preview": "Dry-run scan + context/regex sensitive tagging + timing breakdown (uploads nothing)",
            "sync": "Sync text + voice transcripts (--source wechat|qq|all, --mode auto|archive|stream, --text-only, --full, --only-private, --only-groups, --profile)",
            "stt-sync": "Offline SenseVoice/Whisper voice-to-text uploading ONLY transcripts (no audio)",
            "sensitive": "Fast context+regex sensitive detection & local/cloud switches (scan | policy)",
            "decrypt": "Explicitly refresh decrypted WeChat DB (--capture-key)",
            "backup-scan": "Inspect WeChat backup (.xb SQLite or 4.x RMFH xwechat_backup/)",
            "backup-restore": "Restore text/voice metadata from .xb or key-supplied 4.x RMFH backup",
            "export-text": "Export decrypted WeChat/QQ chats to clean JSONL honoring redaction.local_storage_mode",
            "qq-probe": "Inspect local QQ NT installation, DBs & decrypted exports",
            "qq-import": "Import QQ JSON/JSONL export into AppData/decrypted/qq/",
            "qq-decrypt": "Decrypt local QQ NT history via chatlog-keeper (Windows/Linux)",
            "media-extract": "Incrementally archive selected local media categories into AppData/decrypted/",
            "mcp-local": "Run standalone read-only MCP HTTP server locally on 127.0.0.1:8788",
            "control": "Remote server admin ops (status, keys, create-key, revoke-key, apply-redaction, delete-*, wipe-all)",
            "ui": "Launch local desktop console window",
            "schedule-install": "Install daily OS prompt",
            "schedule-remove": "Remove daily OS prompt",
        },
        "paths": {
            "app_data_dir": str(config.default_config_dir()),
            "config_path": str(config.config_path()),
            "decrypted_root": str(config.default_decrypted_root()),
            "qq_decrypted_root": str(config.default_qq_decrypted_root()),
            "decrypted_text_dir": str(config.default_decrypted_text_dir()),
            "events_log": str(logger.events_log_path()),
            "app_log": str(config.app_log_path()),
        },
        "active": {
            "sync_sources": cfg.get("scope", {}).get("sync_sources", "wechat"),
            "media_sync_enabled": bool(cfg.get("scope", {}).get("media_sync", {}).get("enabled", False)),
            "redaction": redaction.normalize_policy(cfg.get("redaction")),
            "server_base_url": cfg.get("server", {}).get("base_url", ""),
            "active_profile": cfg.get("active_profile", ""),
        },
    }


def _sensitive_scan(cfg: dict[str, Any], *, source: str = "all", limit: int = 5000) -> dict[str, Any]:
    t0 = time.monotonic()
    pol = redaction.normalize_policy(cfg.get("redaction"))
    scan_pol = {**pol, "auto_tag": True, "context_detect": True}
    tag_counts: Counter[str] = Counter()
    risk_counts: Counter[str] = Counter()
    scanned = 0
    flagged = 0
    ctx_win: dict[str, deque[str]] = {}

    def _scan_text(sid: str, txt: str) -> None:
        nonlocal scanned, flagged
        if not txt:
            return
        q = ctx_win.setdefault(sid, deque(maxlen=3))
        res = redaction.detect_sensitive(txt, list(q), scan_pol, apply_redact=False)
        q.append(txt[:120])
        scanned += 1
        if res["tags"]:
            flagged += 1
            risk_counts[res["risk"]] += 1
            for tg in res["tags"]:
                tag_counts[tg] += 1

    want_wc = source in ("wechat", "all")
    want_qq = source in ("qq", "all")
    if want_wc:
        idx_dir = config.default_decrypted_text_dir() / "sessions"
        if idx_dir.is_dir():
            for fp in sorted(idx_dir.glob("*.jsonl")):
                if fp.name.startswith("._"):
                    continue
                with open(fp, "r", encoding="utf-8", errors="ignore") as fh:
                    for ln in fh:
                        if not ln.strip():
                            continue
                        try:
                            o = json.loads(ln)
                        except json.JSONDecodeError:
                            continue
                        _scan_text(fp.stem, str(o.get("c") or ""))
                        if o.get("vt"):
                            _scan_text(fp.stem, str(o.get("vt") or ""))
                        if limit > 0 and scanned >= limit:
                            break
                if limit > 0 and scanned >= limit:
                    break
    if want_qq and (limit <= 0 or scanned < limit):
        for qmeta, qmsg in qq_local.iter_qq_messages(cfg):
            _scan_text(str(qmeta.get("username") or "qq"), str(qmsg.get("content") or ""))
            if qmsg.get("voice_transcript"):
                _scan_text(str(qmeta.get("username") or "qq"), str(qmsg.get("voice_transcript") or ""))
            if limit > 0 and scanned >= limit:
                break

    ms = int((time.monotonic() - t0) * 1000)
    return {
        "ok": True,
        "source": source,
        "scanned_fields": scanned,
        "flagged_fields": flagged,
        "elapsed_ms": ms,
        "rate_per_sec": round(scanned / max(0.001, ms / 1000.0), 1),
        "by_risk": dict(risk_counts),
        "by_tag": dict(tag_counts),
        "tag_labels": redaction.TAG_LABELS,
        "policy": redaction.policy_summary(pol),
    }


def _run_diag(cfg: dict[str, Any]) -> dict[str, Any]:
    out: dict[str, Any] = {
        "ok": True,
        "paths": _capabilities(cfg)["paths"],
        "app": _app_probe(),
        "python": sys.executable,
        "permissions": permissions.check_permissions(cfg),
        "local_decrypted_dir": str(wechat_local.find_decrypted_dir(cfg) or ""),
        "qq_probe": qq_local.probe_qq(cfg),
        "stt": voice_stt.stt_status(cfg),
        "config": config.public_config_view(cfg),
    }
    st = config.load_state()
    out["last_sync_at"] = st.get("last_sync_at", 0)
    out["cursors_count"] = len(st.get("cursors") or {})
    out["last_run_summary"] = st.get("last_run_summary") or {}
    if cfg["server"].get("base_url"):
        cli = server_control.ServerClient(cfg)
        h_t0 = time.monotonic()
        try:
            out["server_health"] = {"ok": True, "latency_ms": int((time.monotonic() - h_t0) * 1000), "body": cli.health()}
            out["server_health"]["latency_ms"] = int((time.monotonic() - h_t0) * 1000)
        except Exception as exc:
            out["server_health"] = {"ok": False, "latency_ms": int((time.monotonic() - h_t0) * 1000), "error": str(exc)}
        if cfg["server"].get("admin_key"):
            s_t0 = time.monotonic()
            try:
                out["server_status"] = {"ok": True, "latency_ms": int((time.monotonic() - s_t0) * 1000), "body": cli.status()}
                out["server_status"]["latency_ms"] = int((time.monotonic() - s_t0) * 1000)
            except Exception as exc:
                out["server_status"] = {"ok": False, "latency_ms": int((time.monotonic() - s_t0) * 1000), "error": str(exc)}
    out["recent_errors"] = logger.read_events(tail=20, level="error")
    out["app_log_tail"] = logger.read_app_log_tail(20)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="WeChat & QQ Cloud Sync / MCP Agent-Friendly CLI")
    sub = ap.add_subparsers(dest="cmd", required=True)

    sub.add_parser("capabilities", help="Print JSON manifest of all CLI commands, paths & active settings")
    p_perm = sub.add_parser("permissions", help="Check local WeChat/QQ/volume access permissions & macOS guidance")
    p_perm.add_argument("--open", choices=["files", "fda"], default="", help="Open macOS Privacy settings pane")
    sub.add_parser("diag", help="Run full troubleshooting diagnostics with latency & recent errors")

    p_logs = sub.add_parser("logs", help="Read, filter, or clear structured events.jsonl / app.log")
    p_logs.add_argument("--tail", type=int, default=50)
    p_logs.add_argument("--level", choices=["debug", "info", "warn", "error", ""], default="")
    p_logs.add_argument("--component", default="")
    p_logs.add_argument("--app-log", action="store_true", help="Read app.log instead of events.jsonl")
    p_logs.add_argument("--clear", action="store_true")

    p_cfg = sub.add_parser("config", help="Safely get or set config keys (secrets masked on get)")
    p_cfg.add_argument("action", choices=["get", "set"])
    p_cfg.add_argument("key", nargs="?", default="")
    p_cfg.add_argument("value", nargs="?", default="")

    p_srv = sub.add_parser("server", help="Manage server profiles & probe connectivity")
    p_srv.add_argument("action", choices=["list", "select", "test"])
    p_srv.add_argument("name", nargs="?", default="")

    p_app = sub.add_parser("app", help="Control running WeChatCloudSync desktop app")
    p_app.add_argument("action", choices=["status", "start", "stop"])
    p_app.add_argument("--port", type=int, default=8799)

    p_sens = sub.add_parser("sensitive", help="Fast regex + context sensitive-info scanning & local/cloud switches")
    sens_sub = p_sens.add_subparsers(dest="sens_cmd", required=True)
    p_ss = sens_sub.add_parser("scan", help="Scan decrypted texts for sensitive tags & timing (no raw secrets printed)")
    p_ss.add_argument("--source", choices=["wechat", "qq", "all"], default="all")
    p_ss.add_argument("--limit", type=int, default=5000)
    p_sp = sens_sub.add_parser("policy", help="Inspect or update sensitive-info local/cloud policy switches")
    p_sp.add_argument("--level", choices=["none", "credentials_only", "high_risk", "strict_with_pseudonyms"], default="")
    p_sp.add_argument("--local", choices=["raw", "redact", "drop"], default="")
    p_sp.add_argument("--cloud", choices=["allow", "redact", "drop"], default="")
    p_sp.add_argument("--context", choices=["on", "off"], default="")
    p_sp.add_argument("--auto-tag", choices=["on", "off"], default="")

    p_ui = sub.add_parser("ui", help="Launch local Desktop Console (127.0.0.1)")
    p_ui.add_argument("--port", type=int, default=8799)
    p_ui.add_argument("--no-open", action="store_true")
    p_ui.add_argument("--mode", choices=["auto", "native", "app", "browser", "none"], default="auto")

    p_mcp = sub.add_parser("mcp-local", help="Run the independent wechat-mcp HTTP server locally on 127.0.0.1:8788")
    p_mcp.add_argument("--host", default="127.0.0.1")
    p_mcp.add_argument("--port", type=int, default=8788)
    p_mcp.add_argument("--state-dir", default="")
    p_mcp.add_argument("--show-keys", action="store_true")
    p_mcp.add_argument("--configure-assistant", action="store_true")

    p_prev = sub.add_parser("preview", help="Dry-run scan and redaction preview (uploads nothing)")
    p_prev.add_argument("--full", action="store_true")
    p_prev.add_argument("--limit", type=int, default=0)
    p_prev.add_argument("--source", choices=["wechat", "qq", "all"], default="")

    p_sync = sub.add_parser("sync", help="Run incremental sync to cloud server (auto-decision archive/stream)")
    p_sync.add_argument("--full", action="store_true")
    p_sync.add_argument("--limit", type=int, default=0)
    p_sync.add_argument("--mode", choices=["auto", "archive", "stream"], default="")
    p_sync.add_argument("--source", choices=["wechat", "qq", "all"], default="")
    p_sync.add_argument("--text-only", action="store_true", help="Force text + voice transcripts only (disable media/audio upload)")
    p_sync.add_argument("--only-private", action="store_true")
    p_sync.add_argument("--only-groups", action="store_true")
    p_sync.add_argument("--profile", action="store_true", help="Include per-stage timing breakdown (always emitted in JSON)")

    p_si_prof = sub.add_parser("server-import", help="Import a server connection profile JSON file")
    p_si_prof.add_argument("profile_json", type=Path)
    p_si_prof.add_argument("--test", action="store_true", help="Probe /health after importing")

    p_se_prof = sub.add_parser("server-export", help="Export active server connection profile JSON")
    p_se_prof.add_argument("--name", default="default")
    p_se_prof.add_argument("--include-secrets", action="store_true")
    p_se_prof.add_argument("--out", type=Path, default=None)

    sub.add_parser("qq-probe", help="Inspect local QQ NT installation, databases & decrypted exports")
    p_qi = sub.add_parser("qq-import", help="Import QQ JSON/JSONL export into OS-standard AppData/decrypted/qq/")
    p_qi.add_argument("src_path", type=Path)
    p_qi.add_argument("--account", default="default")
    p_qd = sub.add_parser("qq-decrypt", help="Decrypt local QQ NT history via chatlog-keeper")
    p_qd.add_argument("--full", action="store_true")
    p_me = sub.add_parser("media-extract", help="Incrementally copy selected media categories into AppData/decrypted/")
    p_me.add_argument("src_dir", type=Path)
    p_me.add_argument("--dest", type=Path, required=True)
    p_me.add_argument("--types", default="images,video,audio,documents,archives")
    p_me.add_argument("--full", action="store_true")

    p_stt = sub.add_parser("stt-sync", help="Offline SenseVoice/Whisper voice-to-text from media_*.db, uploading ONLY transcripts (no audio)")
    p_stt.add_argument("--engine", choices=["sensevoice", "whisper"], default="", help="Override STT engine (default from config: sensevoice)")
    p_stt.add_argument("--order", default="private,group", help="Comma order: private,group")
    p_stt.add_argument("--batch-size", type=int, default=64)
    p_stt.add_argument("--upload-every", type=int, default=400)
    p_stt.add_argument("--limit", type=int, default=0)
    p_stt.add_argument("--no-push", action="store_true")

    sub.add_parser("status", help="Show local & cloud status")
    sub.add_parser("paths", help="Show OS-standard application data directories")

    p_bs = sub.add_parser("backup-scan", help="Inspect WeChat backup (.xb SQLite or 4.x RMFH xwechat_backup/)")
    p_bs.add_argument("backup_path", type=str)
    p_bs.add_argument("--after-ts", type=int, default=0)

    p_br = sub.add_parser("backup-restore", help="Restore text/voice metadata from .xb backup (auto key) or 4.x RMFH (with key)")
    p_br.add_argument("backup_path", type=str)
    p_br.add_argument("--out-dir", type=Path, default=None)
    p_br.add_argument("--imei", default="")
    p_br.add_argument("--uin", default="")
    p_br.add_argument("--rmfh-key-hex", default="")
    p_br.add_argument("--after-ts", type=int, default=0)
    p_br.add_argument("--max-packages", type=int, default=0)

    p_et = sub.add_parser("export-text", help="Export decrypted WeChat/QQ to JSONL honoring local_storage_mode")
    p_et.add_argument("--out-dir", type=Path, default=None)
    p_et.add_argument("--source", choices=["wechat", "qq", "all"], default="all")
    p_et.add_argument("--limit", type=int, default=0)

    p_dec = sub.add_parser("decrypt", help="Explicitly refresh decrypted DB (anti-ban opt-in)")
    p_dec.add_argument("--capture-key", action="store_true")

    p_tr = sub.add_parser("transcribe", help="Batch offline Whisper transcription for an export dir")
    p_tr.add_argument("export_dir", type=Path)
    p_tr.add_argument("--limit", type=int, default=0)

    p_ctl = sub.add_parser("control", help="Remote server control operations")
    p_ctl.add_argument("action", choices=["status", "keys", "create-key", "revoke-key", "apply-redaction", "delete-session", "delete-range", "delete-media", "wipe-all"])
    p_ctl.add_argument("--label", default="mcp-key")
    p_ctl.add_argument("--key-id", default="")
    p_ctl.add_argument("--session-id", default="")
    p_ctl.add_argument("--from-day", default="")
    p_ctl.add_argument("--to-day", default="")
    p_ctl.add_argument("--confirm", default="")

    sub.add_parser("prompt-daily", help="Show daily OS confirmation dialog")
    p_si = sub.add_parser("schedule-install", help="Install daily OS prompt")
    p_si.add_argument("--time", default="21:30")
    sub.add_parser("schedule-remove", help="Remove daily OS prompt")

    args = ap.parse_args()
    cfg = config.load_config()

    if args.cmd != "logs":
        logger.log_event("info", "cli", f"cmd={args.cmd}")

    if args.cmd == "capabilities":
        _print_json(_capabilities(cfg))
        return 0
    if args.cmd == "permissions":
        pr = permissions.check_permissions(cfg)
        if args.open:
            pr["opened_pane"] = permissions.open_settings_pane(args.open)
        _print_json(pr)
        return 0 if pr.get("ok") else 2
    if args.cmd == "diag":
        _print_json(_run_diag(cfg))
        return 0
    if args.cmd == "logs":
        if args.clear:
            _print_json(logger.clear_events())
            return 0
        if args.app_log:
            _print_json({"ok": True, "path": str(config.app_log_path()), "lines": logger.read_app_log_tail(args.tail)})
            return 0
        events = logger.read_events(tail=args.tail, level=args.level, component=args.component)
        _print_json({"ok": True, "path": str(logger.events_log_path()), "count": len(events), "events": events})
        return 0
    if args.cmd == "config":
        if args.action == "get":
            pub = config.public_config_view(cfg)
            if not args.key:
                _print_json({"ok": True, "config": pub})
                return 0
            found, val = _get_dotted(pub, args.key)
            if not found:
                _print_json({"ok": False, "error": f"key_not_found: {args.key}"})
                return 1
            _print_json({"ok": True, "key": args.key, "value": val})
            return 0
        if not args.key:
            _print_json({"ok": False, "error": "key_required"})
            return 1
        _set_dotted(cfg, args.key, _coerce_value(args.value))
        config.save_config(cfg)
        pub = config.public_config_view(config.load_config())
        _, new_val = _get_dotted(pub, args.key)
        _print_json({"ok": True, "key": args.key, "value": new_val})
        return 0
    if args.cmd == "server":
        if args.action == "list":
            pub = config.public_config_view(cfg)
            _print_json({"ok": True, "active_profile": pub.get("active_profile", ""), "profiles": pub.get("server_profiles", [])})
            return 0
        if args.action == "select":
            match = next((p for p in (cfg.get("server_profiles") or []) if isinstance(p, dict) and p.get("name") == args.name), None)
            if not match:
                _print_json({"ok": False, "error": f"profile_not_found: {args.name}"})
                return 1
            config.apply_server_profile(cfg, match, keep_existing_secrets=True)
            config.save_config(cfg)
            _print_json({"ok": True, "active_profile": cfg["active_profile"], "base_url": cfg["server"]["base_url"]})
            return 0
        cli = server_control.ServerClient(cfg)
        res_t: dict[str, Any] = {"base_url": cfg["server"].get("base_url", "")}
        t0 = time.monotonic()
        try:
            res_t["health"] = cli.health()
            res_t["health_ms"] = int((time.monotonic() - t0) * 1000)
        except Exception as exc:
            res_t["health_error"] = str(exc)
            res_t["health_ms"] = int((time.monotonic() - t0) * 1000)
            _print_json({"ok": False, **res_t})
            return 1
        if cfg["server"].get("admin_key"):
            t1 = time.monotonic()
            try:
                res_t["status"] = cli.status()
                res_t["status_ms"] = int((time.monotonic() - t1) * 1000)
            except Exception as exc:
                res_t["status_error"] = str(exc)
                res_t["status_ms"] = int((time.monotonic() - t1) * 1000)
        res_t["ok"] = "status_error" not in res_t
        _print_json(res_t)
        return 0 if res_t["ok"] else 1
    if args.cmd == "app":
        if args.action == "status":
            _print_json({"ok": True, **_app_probe(args.port)})
            return 0
        if args.action == "stop":
            if sys.platform == "darwin":
                subprocess.run(["pkill", "-TERM", "-x", "WeChatCloudSync"], check=False)
                time.sleep(1.0)
            _print_json({"ok": True, **_app_probe(args.port)})
            return 0
        if sys.platform == "darwin" and Path("/Applications/WeChatCloudSync.app").exists():
            subprocess.run(["open", "-a", "/Applications/WeChatCloudSync.app"], check=False)
            time.sleep(2.5)
            st_a = _app_probe(args.port)
            _print_json({"ok": bool(st_a.get("running")), **st_a})
            return 0 if st_a.get("running") else 1
        return web_ui.serve_ui(port=args.port, open_browser=True, window_mode="auto")
    if args.cmd == "sensitive":
        if args.sens_cmd == "scan":
            _print_json(_sensitive_scan(cfg, source=args.source, limit=args.limit))
            return 0
        pol = redaction.normalize_policy(cfg.get("redaction"))
        changed = False
        if args.level:
            pol = redaction.normalize_policy({**pol, "level": args.level})
            changed = True
        if args.local:
            pol["local_storage_mode"] = args.local
            changed = True
        if args.cloud:
            pol["cloud_sync_mode"] = args.cloud
            if args.cloud == "allow":
                pol["enabled"] = False
            else:
                pol["enabled"] = True
            changed = True
        if args.context:
            pol["context_detect"] = args.context == "on"
            changed = True
        if args.auto_tag:
            pol["auto_tag"] = args.auto_tag == "on"
            changed = True
        if changed:
            cfg["redaction"] = pol
            config.save_config(cfg)
        _print_json({"ok": True, "updated": changed, "policy": pol, "summary": redaction.policy_summary(pol)})
        return 0
    if args.cmd == "ui":
        mode = "none" if args.no_open else args.mode
        return web_ui.serve_ui(port=args.port, open_browser=(mode != "none"), window_mode=mode)
    if args.cmd == "mcp-local":
        srv_dir = HERE.parent / "server"
        if not (srv_dir / "server.py").is_file():
            print(f"未找到本地 MCP 服务脚本: {srv_dir / 'server.py'}", file=sys.stderr)
            return 1
        if str(srv_dir) not in sys.path:
            sys.path.insert(0, str(srv_dir))
        import importlib.util

        spec = importlib.util.spec_from_file_location("wechat_mcp_local_server", srv_dir / "server.py")
        if spec is None or spec.loader is None:
            return 1
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        srv_args = ["--local", "--host", args.host, "--port", str(args.port)]
        if args.state_dir:
            srv_args.extend(["--state-dir", args.state_dir])
        if args.show_keys:
            srv_args.append("--show-keys")
        if args.configure_assistant:
            srv_args.append("--configure-assistant")
        return int(mod.main(srv_args))
    if args.cmd == "preview":
        if args.source:
            cfg["scope"]["sync_sources"] = args.source
        _print_json(sync_engine.run_sync(cfg, dry_run=True, full_rescan=args.full, max_messages=args.limit))
        return 0
    if args.cmd == "sync":
        if args.mode:
            cfg["server"]["sync_mode"] = args.mode
        if args.source:
            cfg["scope"]["sync_sources"] = args.source
        if args.text_only:
            cfg["scope"]["include_voice_transcripts"] = True
            cfg["scope"].setdefault("media_sync", {})["enabled"] = False
        if args.only_private:
            cfg["scope"]["include_private"] = True
            cfg["scope"]["include_groups"] = False
            cfg["scope"]["include_official"] = False
            cfg["scope"]["include_system"] = False
        elif args.only_groups:
            cfg["scope"]["include_private"] = False
            cfg["scope"]["include_groups"] = True
            cfg["scope"]["include_official"] = False
            cfg["scope"]["include_system"] = False
        res = sync_engine.run_sync(cfg, dry_run=False, full_rescan=args.full, max_messages=args.limit)
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "stt-sync":
        kmap = {"private": "私聊", "group": "群聊", "私聊": "私聊", "群聊": "群聊"}
        kinds = tuple(kmap[x.strip().lower()] for x in args.order.split(",") if x.strip().lower() in kmap) or ("私聊", "群聊")
        res = voice_stt.transcribe_from_media_dbs(
            cfg,
            kinds=kinds,
            engine=args.engine,
            batch_size=args.batch_size,
            limit=args.limit,
            push_to_cloud=not args.no_push,
            upload_every=args.upload_every,
            stdout_progress=True,
        )
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "paths":
        _print_json(_capabilities(cfg)["paths"])
        return 0
    if args.cmd == "backup-scan":
        _print_json(backup_restore.scan_backup(args.backup_path, after_ts=args.after_ts))
        return 0
    if args.cmd == "backup-restore":
        kind = backup_restore.detect_backup(Path(args.backup_path))
        if kind == "xb_sqlite":
            res = backup_restore.restore_xb_backup(args.backup_path, args.out_dir, imei=args.imei, uin=args.uin)
        else:
            res = backup_restore.restore_rmfh_backup(
                args.backup_path,
                args.out_dir,
                key_hex=args.rmfh_key_hex,
                after_ts=args.after_ts,
                max_packages=args.max_packages,
            )
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "export-text":
        res = sync_engine.export_local_text(cfg, args.out_dir, source=args.source, limit=args.limit)
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "server-import":
        raw_obj = json.loads(args.profile_json.read_text(encoding="utf-8"))
        config.apply_server_profile(cfg, raw_obj, keep_existing_secrets=True)
        config.save_config(cfg)
        out_r: dict[str, object] = {"ok": True, "active_profile": cfg["active_profile"], "base_url": cfg["server"]["base_url"]}
        if args.test:
            out_r["health"] = server_control.ServerClient(cfg).health()
        _print_json(out_r)
        return 0
    if args.cmd == "server-export":
        prof = config.export_server_profile(cfg, name=args.name, include_secrets=args.include_secrets)
        txt = json.dumps(prof, ensure_ascii=False, indent=2) + "\n"
        if args.out:
            args.out.write_text(txt, encoding="utf-8")
            print(f"Exported server profile -> {args.out}")
        else:
            print(txt, end="")
        return 0
    if args.cmd == "qq-probe":
        _print_json(qq_local.probe_qq(cfg))
        return 0
    if args.cmd == "qq-import":
        res = qq_local.import_qq_export(args.src_path, account_name=args.account)
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "qq-decrypt":
        res = qq_local.run_qq_decrypt(cfg, full=args.full, media_opts=cfg["local"].get("media_extract"))
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "media-extract":
        cats = {x.strip() for x in args.types.split(",") if x.strip()}
        opts = {"enabled": True, **{c: (c in cats) for c in media_archive.CATEGORY_EXTS}}
        res = media_archive.extract_media_files([args.src_dir], args.dest, opts, full=args.full)
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "status":
        dec = wechat_local.find_decrypted_dir(cfg)
        out = {
            "local_decrypted_dir": str(dec) if dec else None,
            "permissions": permissions.check_permissions(cfg),
            "qq": qq_local.probe_qq(cfg),
            "app": _app_probe(),
            "stt": voice_stt.stt_status(cfg),
        }
        if cfg["server"].get("base_url") and cfg["server"].get("admin_key"):
            try:
                out["server"] = server_control.ServerClient(cfg).status()
            except Exception as exc:
                out["server_error"] = str(exc)
        _print_json(out)
        return 0
    if args.cmd == "decrypt":
        res = wechat_local.run_decrypt_pipeline(cfg, allow_key_capture=args.capture_key)
        if not res.get("ok") and ("Operation not permitted" in str(res.get("stdout") or "") or "PermissionError" in str(res.get("stdout") or "")):
            res["permissions"] = permissions.check_permissions(cfg)
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "transcribe":
        res = voice_stt.transcribe_export_dir(args.export_dir, cfg, limit=args.limit)
        _print_json(res)
        return 0 if res.get("ok") else 1
    if args.cmd == "control":
        cli = server_control.ServerClient(cfg)
        if args.action == "status":
            _print_json(cli.status())
        elif args.action == "keys":
            _print_json(cli.list_keys())
        elif args.action == "create-key":
            _print_json(cli.create_key(args.label, ["read"]))
        elif args.action == "revoke-key":
            _print_json(cli.revoke_key(args.key_id))
        elif args.action == "apply-redaction":
            _print_json(cli.apply_redaction(cfg.get("redaction")))
        elif args.action == "delete-session":
            _print_json(cli.delete_session(args.session_id))
        elif args.action == "delete-range":
            _print_json(cli.delete_range(args.from_day, args.to_day, args.session_id))
        elif args.action == "delete-media":
            _print_json(cli.delete_media())
        elif args.action == "wipe-all":
            _print_json(cli.wipe_all(args.confirm))
        return 0
    if args.cmd == "prompt-daily":
        choice = scheduler.prompt_user_interactive(cfg)
        if choice == "sync":
            res = sync_engine.run_sync(cfg, dry_run=False)
            _print_json(res)
            return 0 if res.get("ok") else 1
        if choice == "ui":
            return web_ui.serve_ui(open_browser=True)
        print("用户已跳过本次同步")
        return 0
    if args.cmd == "schedule-install":
        _print_json(scheduler.install_daily_prompt(args.time))
        return 0
    if args.cmd == "schedule-remove":
        _print_json(scheduler.remove_daily_prompt())
        return 0
    return 1


if __name__ == "__main__":
    raise SystemExit(main())
