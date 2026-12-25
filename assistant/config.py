"""Cross-platform OS-standard application data directory, config & sync-state storage.

Standard directories:
- macOS:   ~/Library/Application Support/WeChatCloudSync   (logs: ~/Library/Logs/WeChatCloudSync)
- Windows: %LOCALAPPDATA%\\WeChatCloudSync
- Linux:   ${XDG_DATA_HOME:-~/.local/share}/wechat-cloud-sync
Override anytime with the `WX_SYNC_HOME` environment variable.
"""

from __future__ import annotations

import copy
import json
import os
import shutil
import sys
from pathlib import Path
from typing import Any

import redaction

APP_NAME_DIR = "WeChatCloudSync"


def legacy_config_dirs() -> list[Path]:
    out: list[Path] = []
    if os.name == "nt":
        roaming = os.environ.get("APPDATA", "").strip()
        if roaming:
            out.append(Path(roaming) / APP_NAME_DIR)
    else:
        out.append(Path.home() / ".wechat-cloud-sync")
    return out


def default_config_dir() -> Path:
    if os.environ.get("WX_SYNC_HOME"):
        return Path(os.environ["WX_SYNC_HOME"]).expanduser()
    if sys.platform == "darwin":
        return Path.home() / "Library" / "Application Support" / APP_NAME_DIR
    if os.name == "nt":
        base = os.environ.get("LOCALAPPDATA") or os.environ.get("APPDATA") or str(Path.home())
        return Path(base) / APP_NAME_DIR
    xdg = os.environ.get("XDG_DATA_HOME", "").strip()
    return (Path(xdg).expanduser() if xdg else Path.home() / ".local" / "share") / "wechat-cloud-sync"


def default_decrypted_root() -> Path:
    return default_config_dir() / "decrypted"


def default_decrypted_text_dir() -> Path:
    return default_config_dir() / "decrypted_text"


def default_qq_decrypted_root() -> Path:
    return default_decrypted_root() / "qq"


def app_log_path() -> Path:
    if sys.platform == "darwin" and not os.environ.get("WX_SYNC_HOME"):
        return Path.home() / "Library" / "Logs" / APP_NAME_DIR / "app.log"
    return default_config_dir() / "logs" / "app.log"


def migrate_legacy_data() -> list[str]:
    """Non-destructively copy legacy config/state/cache into OS-standard app data dir if missing."""
    if os.environ.get("WX_SYNC_HOME"):
        return []
    dst = default_config_dir()
    migrated: list[str] = []
    for leg in legacy_config_dirs():
        if not leg.is_dir() or leg.resolve() == dst.resolve():
            continue
        dst.mkdir(parents=True, exist_ok=True)
        for name in ("config.json", "sync_state.json", "voice_transcripts_cache.jsonl"):
            s, t = leg / name, dst / name
            if s.is_file() and not t.exists():
                shutil.copy2(s, t)
                if os.name != "nt":
                    try:
                        os.chmod(t, 0o600 if name.endswith(".json") else 0o644)
                    except OSError:
                        pass
                migrated.append(name)
        for dname in ("models", "mcp-local"):
            sd, td = leg / dname, dst / dname
            if sd.is_dir() and not td.exists():
                try:
                    shutil.copytree(sd, td)
                    migrated.append(f"{dname}/")
                except OSError:
                    pass
    return migrated


def default_wechat_data_root() -> str:
    if sys.platform == "darwin":
        return str(Path.home() / "Library/Containers/com.tencent.xinWeChat/Data/Documents/xwechat_files")
    if os.name == "nt":
        for cand in (Path.home() / "Documents/xwechat_files", Path.home() / "xwechat_files"):
            if cand.is_dir():
                return str(cand)
        return str(Path.home() / "Documents/xwechat_files")
    for cand in (
        Path.home() / "Documents/xwechat_files",
        Path.home() / ".xwechat_files",
        Path.home() / ".local/share/xwechat_files",
    ):
        if cand.is_dir():
            return str(cand)
    return str(Path.home() / "Documents/xwechat_files")


def default_export_home() -> str:
    env_home = os.environ.get("WECHAT_EXPORT_HOME", "").strip()
    if env_home:
        return env_home
    if sys.platform == "darwin":
        cands: list[Path] = []
        vols = Path("/Volumes")
        if vols.is_dir():
            try:
                cands.extend(sorted(vols.glob("*/02-微信工具与数据/WeChatExport")))
                cands.extend(sorted(vols.glob("*/WeChatExport")))
            except OSError:
                pass
        cands.append(Path.home() / "WeChatExport")
        for cand in cands:
            if cand.exists():
                return str(cand)
    if os.name == "nt":
        for drive in ("D:\\WeChatExport", "E:\\WeChatExport", str(Path.home() / "WeChatExport")):
            if Path(drive).exists():
                return drive
    return str(Path.home() / "WeChatExport")


def default_config() -> dict[str, Any]:
    exp_home = Path(default_export_home())
    return {
        "server": {
            "base_url": "",
            "admin_key": "",
            "comm_key": "",
            "read_key_hint": "",
            "verify_tls": True,
            "timeout_sec": 30,
            "batch_size": 300,
            "throttle_ms": 50,
            "enforce_server_redaction": True,
            "sync_mode": "auto",  # auto | archive | stream
            "archive_threshold": 2000,
            "archive_chunk_messages": 25000,
        },
        "server_profiles": [],  # Saved reusable server endpoints (name/base_url/admin_key/comm_key/...)
        "active_profile": "",
        "local": {
            "wechat_data_root": default_wechat_data_root(),
            "qq_data_root": (
                str(Path.home() / "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ")
                if sys.platform == "darwin"
                else (str(Path.home() / "Documents/Tencent Files") if os.name == "nt" else str(Path.home() / ".config/QQ"))
            ),
            "export_home": str(exp_home),
            "decrypted_dir": "",  # auto-detected under OS-standard app_data_dir/decrypted/<account> if blank
            "account_name": "",
            "backup_path": "",    # optional WeChat backup dir (xwechat_backup/) or .xb file
            "key_hex": "",
            "key_file": "",
            "custom_decrypt_cmd": "",  # optional external tool template e.g. "pywxdump ..."
            "whisper_cli": "",         # auto-detected on PATH / Homebrew
            "whisper_model": str(exp_home / "models" / "ggml-small.bin"),
            "stt_engine": "sensevoice",  # sensevoice (fast multi-worker sherpa-onnx) | whisper
            "auto_stt_on_sync": False, # Whisper STT can be heavy; toggleable
            "snapshot_before_read": True,  # Anti-ban: copy DB files read-only before reading
            "skill_dir": str(Path.home() / ".gemini/config/skills/wechat-chat-export"),
            "media_extract": {
                "enabled": False,
                "images": False,
                "video": False,
                "audio": False,
                "documents": False,
                "archives": False,
                "other_files": False,
                "max_file_mb": 50,
            },
        },
        "scope": {
            "sync_sources": "wechat",  # wechat | qq | all
            "include_private": True,
            "include_groups": False,
            "include_official": False,
            "include_system": False,
            "whitelist": [],  # wxid or remark substring; empty = all matching kinds
            "blacklist": [],  # wxid or remark substring to always exclude
            "date_from": "",  # YYYY-MM-DD optional
            "include_voice_transcripts": True,
            "media_sync": {
                "enabled": False,  # DEFAULT OFF to protect server disk
                "images": False,
                "files": False,
                "archives": False,
                "video": False,
                "audio": False,
                "max_file_mb": 10,
                "total_quota_mb": 500,
            },
        },
        "redaction": copy.deepcopy(redaction.DEFAULT_POLICY),
        "schedule": {
            "daily_prompt_enabled": False,
            "prompt_time": "21:30",
        },
    }


def _deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = copy.deepcopy(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def config_path() -> Path:
    return default_config_dir() / "config.json"


def state_path() -> Path:
    return default_config_dir() / "sync_state.json"


def load_config() -> dict[str, Any]:
    migrate_legacy_data()
    cfg = default_config()
    p = config_path()
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                cfg = _deep_merge(cfg, raw)
        except (OSError, json.JSONDecodeError):
            pass
    cfg["redaction"] = redaction.normalize_policy(cfg.get("redaction"))
    return cfg


def save_config(cfg: dict[str, Any]) -> Path:
    p = config_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    merged = _deep_merge(default_config(), cfg)
    merged["redaction"] = redaction.normalize_policy(merged.get("redaction"))
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(merged, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    if os.name != "nt":
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return p


def load_state() -> dict[str, Any]:
    p = state_path()
    if p.is_file():
        try:
            raw = json.loads(p.read_text(encoding="utf-8"))
            if isinstance(raw, dict):
                return raw
        except (OSError, json.JSONDecodeError):
            pass
    return {"cursors": {}, "pseudonyms": {}, "last_sync_at": 0, "last_run_summary": {}}


def save_state(st: dict[str, Any]) -> Path:
    p = state_path()
    p.parent.mkdir(parents=True, exist_ok=True)
    tmp = p.with_suffix(".tmp")
    tmp.write_text(json.dumps(st, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    os.replace(tmp, p)
    if os.name != "nt":
        try:
            os.chmod(p, 0o600)
        except OSError:
            pass
    return p


def export_server_profile(cfg: dict[str, Any], *, name: str = "default", include_secrets: bool = False) -> dict[str, Any]:
    sv = cfg.get("server") or {}
    return {
        "schema": "wechat-cloud-sync.server-profile.v1",
        "name": (name or cfg.get("active_profile") or "default").strip()[:64],
        "base_url": str(sv.get("base_url") or "").rstrip("/"),
        "admin_key": str(sv.get("admin_key") or "") if include_secrets else "",
        "comm_key": str(sv.get("comm_key") or "") if include_secrets else "",
        "verify_tls": bool(sv.get("verify_tls", True)),
        "enforce_server_redaction": bool(sv.get("enforce_server_redaction", True)),
        "sync_mode": str(sv.get("sync_mode") or "auto"),
        "archive_threshold": int(sv.get("archive_threshold") or 2000),
        "archive_chunk_messages": int(sv.get("archive_chunk_messages") or 25000),
        "batch_size": int(sv.get("batch_size") or 300),
        "throttle_ms": int(sv.get("throttle_ms") or 50),
        "timeout_sec": int(sv.get("timeout_sec") or 30),
    }


def parse_server_profile(raw: dict[str, Any]) -> dict[str, Any]:
    """Validate & normalize an imported server profile JSON (supports nested `server` or flat fields)."""
    src = raw.get("server") if isinstance(raw.get("server"), dict) else raw
    url = str(src.get("base_url") or src.get("url") or src.get("server_url") or "").strip().rstrip("/")
    if not url or not (url.startswith("http://") or url.startswith("https://")):
        raise ValueError("配置文件缺少有效的 base_url（必须以 http:// 或 https:// 开头）")
    # Strip trailing /mcp if user pasted an MCP endpoint URL
    if url.endswith("/mcp"):
        url = url[:-4]
    mode = str(src.get("sync_mode") or "auto").strip().lower()
    if mode not in ("auto", "archive", "stream"):
        mode = "auto"
    return {
        "name": str(raw.get("name") or src.get("name") or url).strip()[:64],
        "base_url": url,
        "admin_key": str(src.get("admin_key") or src.get("key") or src.get("api_key") or "").strip(),
        "comm_key": str(src.get("comm_key") or src.get("x_comm_key") or "").strip(),
        "verify_tls": bool(src.get("verify_tls", True)),
        "enforce_server_redaction": bool(src.get("enforce_server_redaction", True)),
        "sync_mode": mode,
        "archive_threshold": max(100, int(src.get("archive_threshold") or 2000)),
        "archive_chunk_messages": max(1000, min(int(src.get("archive_chunk_messages") or 25000), 40000)),
        "batch_size": max(50, min(int(src.get("batch_size") or 300), 500)),
        "throttle_ms": max(0, int(src.get("throttle_ms") or 50)),
        "timeout_sec": max(5, min(int(src.get("timeout_sec") or 30), 180)),
    }


def apply_server_profile(cfg: dict[str, Any], profile: dict[str, Any], *, keep_existing_secrets: bool = True) -> dict[str, Any]:
    norm = parse_server_profile(profile)
    sv = cfg.setdefault("server", {})
    sv["base_url"] = norm["base_url"]
    if norm["admin_key"] or not keep_existing_secrets:
        sv["admin_key"] = norm["admin_key"]
    if norm["comm_key"] or not keep_existing_secrets:
        sv["comm_key"] = norm["comm_key"]
    for k in ("verify_tls", "enforce_server_redaction", "sync_mode", "archive_threshold", "archive_chunk_messages", "batch_size", "throttle_ms", "timeout_sec"):
        sv[k] = norm[k]
    profs = [p for p in (cfg.get("server_profiles") or []) if isinstance(p, dict) and p.get("name") != norm["name"]]
    profs.insert(0, norm)
    cfg["server_profiles"] = profs[:20]
    cfg["active_profile"] = norm["name"]
    return cfg


def public_config_view(cfg: dict[str, Any]) -> dict[str, Any]:
    """Mask admin key for display in Web UI payloads."""
    view = copy.deepcopy(cfg)
    ak = str(view["server"].get("admin_key") or "")
    view["server"]["has_admin_key"] = bool(ak)
    view["server"]["admin_key_masked"] = (ak[:10] + "…" + ak[-4:]) if len(ak) > 16 else ("***" if ak else "")
    view["server"]["admin_key"] = ""
    ck = str(view["server"].get("comm_key") or "")
    view["server"]["has_comm_key"] = bool(ck)
    view["server"]["comm_key_masked"] = (ck[:10] + "…" + ck[-4:]) if len(ck) > 16 else ("***" if ck else "")
    view["server"]["comm_key"] = ""
    kh = str(view["local"].get("key_hex") or "")
    view["local"]["has_key_hex"] = bool(kh)
    view["local"]["key_hex"] = ""
    view["paths"] = {
        "app_data_dir": str(default_config_dir()),
        "decrypted_root": str(default_decrypted_root()),
        "qq_decrypted_root": str(default_qq_decrypted_root()),
        "decrypted_text_dir": str(default_decrypted_text_dir()),
        "log_path": str(app_log_path()),
    }
    safe_profs = []
    for p in view.get("server_profiles") or []:
        if isinstance(p, dict):
            safe_profs.append({
                "name": str(p.get("name") or ""),
                "base_url": str(p.get("base_url") or ""),
                "has_admin_key": bool(p.get("admin_key")),
                "has_comm_key": bool(p.get("comm_key")),
                "verify_tls": bool(p.get("verify_tls", True)),
                "sync_mode": str(p.get("sync_mode") or "auto"),
            })
    view["server_profiles"] = safe_profs
    return view
