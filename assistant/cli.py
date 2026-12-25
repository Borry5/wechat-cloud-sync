#!/usr/bin/env python3
"""Cross-platform CLI entrypoint for WeChat Cloud Sync Assistant."""

from __future__ import annotations

import argparse
import json
import sys
from pathlib import Path

HERE = Path(__file__).resolve().parent
if str(HERE) not in sys.path:
    sys.path.insert(0, str(HERE))

import backup_restore  # noqa: E402
import config  # noqa: E402
import media_archive  # noqa: E402
import qq_local  # noqa: E402
import scheduler  # noqa: E402
import server_control  # noqa: E402
import sync_engine  # noqa: E402
import voice_stt  # noqa: E402
import web_ui  # noqa: E402
import wechat_local  # noqa: E402


def _print_json(data: object) -> None:
    print(json.dumps(data, ensure_ascii=False, indent=2))


def main() -> int:
    ap = argparse.ArgumentParser(description="WeChat Cloud Sync & MCP Local Assistant")
    sub = ap.add_subparsers(dest="cmd", required=True)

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

    p_sync = sub.add_parser("sync", help="Run incremental sync to cloud server (auto-decision archive/stream)")
    p_sync.add_argument("--full", action="store_true")
    p_sync.add_argument("--limit", type=int, default=0)
    p_sync.add_argument("--mode", choices=["auto", "archive", "stream"], default="")
    p_sync.add_argument("--source", choices=["wechat", "qq", "all"], default="")
    p_sync.add_argument("--only-private", action="store_true")
    p_sync.add_argument("--only-groups", action="store_true")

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
        _print_json(sync_engine.run_sync(cfg, dry_run=True, full_rescan=args.full, max_messages=args.limit))
        return 0
    if args.cmd == "sync":
        if args.mode:
            cfg["server"]["sync_mode"] = args.mode
        if args.source:
            cfg["scope"]["sync_sources"] = args.source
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
        _print_json({
            "app_data_dir": str(config.default_config_dir()),
            "config_path": str(config.config_path()),
            "state_path": str(config.state_path()),
            "decrypted_root": str(config.default_decrypted_root()),
            "decrypted_text_dir": str(config.default_decrypted_text_dir()),
            "log_path": str(config.app_log_path()),
        })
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
        out = {"local_decrypted_dir": str(dec) if dec else None, "stt": voice_stt.stt_status(cfg)}
        if cfg["server"].get("base_url") and cfg["server"].get("admin_key"):
            try:
                out["server"] = server_control.ServerClient(cfg).status()
            except Exception as exc:
                out["server_error"] = str(exc)
        _print_json(out)
        return 0
    if args.cmd == "decrypt":
        res = wechat_local.run_decrypt_pipeline(cfg, allow_key_capture=args.capture_key)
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
