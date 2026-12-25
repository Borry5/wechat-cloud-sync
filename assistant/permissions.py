"""Cross-platform local access & macOS TCC permission self-check helper.

Detects whether this process (GUI app or CLI) can actually read WeChat / QQ /
removable-volume paths and provides exact, actionable OS guidance — including
the macOS 「隐私与安全性 → 文件与文件夹」 app-container toggles and
「完全磁盘访问权限」 fallback, plus one-click Settings pane launch.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import config

MACOS_SETTINGS_URLS = {
    "files": "x-apple.systempreferences:com.apple.preference.security?Privacy_FilesAndFolders",
    "fda": "x-apple.systempreferences:com.apple.preference.security?Privacy_AllFiles",
}


def _probe_dir(path_str: str, *, require_write: bool = False) -> dict[str, Any]:
    p = Path(path_str).expanduser()
    exists = False
    try:
        exists = p.exists()
    except PermissionError as exc:
        return {"path": str(p), "exists": True, "readable": False, "writable": False, "status": "denied", "error": f"PermissionError: {exc}"}
    except OSError as exc:
        return {"path": str(p), "exists": False, "readable": False, "writable": False, "status": "error", "error": str(exc)}
    if not exists:
        return {"path": str(p), "exists": False, "readable": False, "writable": False, "status": "missing", "error": ""}
    try:
        with os.scandir(p) as it:
            next(it, None)
        readable = True
        err = ""
    except PermissionError as exc:
        return {"path": str(p), "exists": True, "readable": False, "writable": False, "status": "denied", "error": f"Operation not permitted: {exc.filename or p}"}
    except OSError as exc:
        readable = False
        err = str(exc)
    writable = os.access(p, os.W_OK)
    ok = readable and (writable if require_write else True)
    return {
        "path": str(p),
        "exists": True,
        "readable": readable,
        "writable": writable,
        "status": "ok" if ok else "denied",
        "error": err,
    }


def _probe_removable_volumes() -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"path": "", "exists": False, "readable": True, "status": "not_applicable", "volumes": [], "denied_volumes": []}
    vols_root = Path("/Volumes")
    readable_vols: list[str] = []
    denied_vols: list[str] = []
    try:
        entries = sorted(vols_root.iterdir())
    except PermissionError as exc:
        return {"path": str(vols_root), "exists": True, "readable": False, "status": "denied", "volumes": [], "denied_volumes": [str(vols_root)], "error": str(exc)}
    for entry in entries:
        if entry.name.startswith(".") or entry.name == "Macintosh HD":
            continue
        if not entry.is_dir():
            continue
        pr = _probe_dir(str(entry))
        if pr["status"] == "denied":
            denied_vols.append(str(entry))
        elif pr["status"] == "ok":
            readable_vols.append(str(entry))
    status = "denied" if denied_vols else ("ok" if readable_vols else "missing")
    return {
        "path": str(vols_root),
        "exists": bool(readable_vols or denied_vols),
        "readable": not denied_vols,
        "status": status,
        "volumes": readable_vols,
        "denied_volumes": denied_vols,
        "error": f"无权访问宗卷：{', '.join(denied_vols)}" if denied_vols else "",
    }


def check_permissions(cfg: dict[str, Any] | None = None) -> dict[str, Any]:
    """Probe local data access for WeChat, QQ, removable volumes, and AppData dir."""
    c = cfg if isinstance(cfg, dict) else config.load_config()
    loc = c.get("local") or {}
    wc_root = str(loc.get("wechat_data_root") or config.default_wechat_data_root())
    qq_root = str(loc.get("qq_data_root") or "")
    if not qq_root:
        if sys.platform == "darwin":
            qq_root = str(Path.home() / "Library/Containers/com.tencent.qq/Data/Library/Application Support/QQ")
        elif os.name == "nt":
            qq_root = str(Path.home() / "Documents/Tencent Files")
        else:
            qq_root = str(Path.home() / ".config/QQ")

    app_data = config.default_config_dir()
    wc = _probe_dir(wc_root)
    qq = _probe_dir(qq_root)
    vols = _probe_removable_volumes()
    ad = _probe_dir(str(app_data), require_write=True)

    missing_items: list[str] = []
    if wc["status"] == "denied":
        missing_items.append("微信")
    if qq["status"] == "denied":
        missing_items.append("QQ")
    if vols["status"] == "denied":
        missing_items.append("可移除的宗卷")
    if ad["status"] == "denied":
        missing_items.append("应用数据目录")

    all_ok = len(missing_items) == 0
    if sys.platform == "darwin":
        if all_ok:
            summary = "本机数据访问权限正常"
            guidance = "若升级或重装 WeChatCloudSync.app 后出现 Operation not permitted，请到「系统设置 → 隐私与安全性 → 文件与文件夹 → WeChatCloudSync」重新打开对应开关并重启助手。"
        else:
            need = "、".join(missing_items)
            summary = f"缺少 macOS 访问权限：{need}"
            guidance = (
                f"请前往「系统设置 → 隐私与安全性 → 文件与文件夹」，找到当前运行的「WeChatCloudSync」（或在终端运行 CLI 时找「终端 / Terminal」），"
                f"打开【{need}】开关后完全退出并重启应用。若列表未出现开关，也可在「完全磁盘访问权限」中勾选。"
                f"提示：ad-hoc 重建覆盖安装包后 macOS 会重置授权，需重新打开一次。"
            )
    elif os.name == "nt":
        summary = "本机数据访问权限正常" if all_ok else f"无法访问：{', '.join(missing_items)}"
        guidance = "" if all_ok else "请确认当前 Windows 账户有权读取对应目录，并关闭占用文件或以常规用户目录运行。"
    else:
        summary = "本机数据访问权限正常" if all_ok else f"无法访问：{', '.join(missing_items)}"
        guidance = "" if all_ok else "请检查对应目录的 POSIX 读写权限（chmod/chown）。"

    return {
        "ok": all_ok,
        "platform": sys.platform,
        "executable": sys.executable,
        "missing": missing_items,
        "summary": summary,
        "guidance": guidance,
        "settings_urls": MACOS_SETTINGS_URLS if sys.platform == "darwin" else {},
        "items": {
            "wechat": wc,
            "qq": qq,
            "removable_volumes": vols,
            "app_data": ad,
        },
    }


def open_settings_pane(pane: str = "files") -> dict[str, Any]:
    if sys.platform != "darwin":
        return {"ok": False, "error": "only_supported_on_macos"}
    url = MACOS_SETTINGS_URLS.get(pane)
    if not url:
        return {"ok": False, "error": f"unknown_pane: {pane}"}
    try:
        subprocess.run(["open", url], check=True)
        return {"ok": True, "pane": pane, "url": url}
    except Exception as exc:
        return {"ok": False, "error": str(exc)}
