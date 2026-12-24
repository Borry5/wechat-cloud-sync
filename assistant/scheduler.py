"""Cross-platform daily user prompt installer (macOS launchd / Windows Task Scheduler / Linux cron).

IMPORTANT: The scheduled job ONLY asks the user for confirmation; it never silently decrypts
or touches the live WeChat client without explicit approval.
"""

from __future__ import annotations

import os
import plistlib
import subprocess
import sys
from pathlib import Path
from typing import Any

PLIST_LABEL = "com.borry.wechat-cloud-sync-prompt"
WIN_TASK_NAME = "WeChatCloudSyncDailyPrompt"


def prompt_user_interactive(cfg: dict[str, Any]) -> str:
    """Show a native OS dialog asking whether to run incremental sync now.

    Returns: 'sync' | 'ui' | 'skip'
    """
    msg = "今天要执行一次脱敏微信聊天记录的增量云同步吗？\n\n（全程仅离线读取本地已解密快照，不会注入或改动微信客户端。）"
    if sys.platform == "darwin":
        script = (
            'try\n'
            f'  set res to display dialog "{msg}" with title "微信云同步助手" '
            'buttons {"跳过", "打开控制台", "立即同步"} default button "立即同步" giving up after 120\n'
            '  if gave up of res then\n'
            '    return "skip"\n'
            '  end if\n'
            '  return button returned of res\n'
            'on error\n'
            '  return "skip"\n'
            'end try'
        )
        proc = subprocess.run(["osascript", "-e", script], capture_output=True, text=True)
        ans = (proc.stdout or "").strip()
        if ans == "立即同步":
            return "sync"
        if ans == "打开控制台":
            return "ui"
        return "skip"
    if os.name == "nt":
        ps = (
            "Add-Type -AssemblyName System.Windows.Forms;"
            f"$r=[System.Windows.Forms.MessageBox]::Show('{msg}','微信云同步助手',[System.Windows.Forms.MessageBoxButtons]::YesNoCancel);"
            "if($r -eq 'Yes'){'sync'}elseif($r -eq 'No'){'skip'}else{'ui'}"
        )
        proc = subprocess.run(["powershell", "-NoProfile", "-Command", ps], capture_output=True, text=True)
        ans = (proc.stdout or "").strip()
        return ans if ans in ("sync", "ui", "skip") else "skip"
    # Linux fallback
    if subprocess.run(["which", "zenity"], capture_output=True).returncode == 0:
        proc = subprocess.run(["zenity", "--question", "--title=微信云同步助手", f"--text={msg}"])
        return "sync" if proc.returncode == 0 else "skip"
    print(f"[微信云同步助手] {msg}")
    ans = input("输入 y 立即同步 / u 打开控制台 / 其他跳过: ").strip().lower()
    if ans == "y":
        return "sync"
    if ans == "u":
        return "ui"
    return "skip"


def _parse_hhmm(val: str) -> tuple[int, int]:
    try:
        parts = val.strip().split(":")
        h = max(0, min(23, int(parts[0])))
        m = max(0, min(59, int(parts[1])))
        return h, m
    except Exception:
        return 21, 30


def install_daily_prompt(prompt_time: str = "21:30") -> dict[str, Any]:
    h, m = _parse_hhmm(prompt_time)
    cli_path = str(Path(__file__).resolve().parent / "cli.py")
    py_exe = sys.executable

    if sys.platform == "darwin":
        agents_dir = Path.home() / "Library" / "LaunchAgents"
        agents_dir.mkdir(parents=True, exist_ok=True)
        plist_path = agents_dir / f"{PLIST_LABEL}.plist"
        plist_data = {
            "Label": PLIST_LABEL,
            "ProgramArguments": [py_exe, cli_path, "prompt-daily"],
            "StartCalendarInterval": {"Hour": h, "Minute": m},
            "RunAtLoad": False,
            "StandardOutPath": str(Path.home() / ".wechat-cloud-sync" / "prompt.log"),
            "StandardErrorPath": str(Path.home() / ".wechat-cloud-sync" / "prompt.err"),
        }
        with open(plist_path, "wb") as f:
            plistlib.dump(plist_data, f)
        subprocess.run(["launchctl", "unload", str(plist_path)], stderr=subprocess.DEVNULL)
        proc = subprocess.run(["launchctl", "load", str(plist_path)], capture_output=True, text=True)
        return {"ok": proc.returncode == 0, "platform": "macos", "path": str(plist_path), "time": f"{h:02d}:{m:02d}", "stderr": proc.stderr}

    if os.name == "nt":
        cmd = f'"{py_exe}" "{cli_path}" prompt-daily'
        proc = subprocess.run(
            ["schtasks", "/Create", "/F", "/SC", "DAILY", "/TN", WIN_TASK_NAME, "/TR", cmd, "/ST", f"{h:02d}:{m:02d}"],
            capture_output=True,
            text=True,
        )
        return {"ok": proc.returncode == 0, "platform": "windows", "task": WIN_TASK_NAME, "time": f"{h:02d}:{m:02d}", "stderr": proc.stderr}

    # Linux hint
    cron_line = f"{m} {h} * * * {py_exe} {cli_path} prompt-daily"
    return {"ok": True, "platform": "linux", "manual_crontab": cron_line}


def remove_daily_prompt() -> dict[str, Any]:
    if sys.platform == "darwin":
        plist_path = Path.home() / "Library" / "LaunchAgents" / f"{PLIST_LABEL}.plist"
        if plist_path.is_file():
            subprocess.run(["launchctl", "unload", str(plist_path)], stderr=subprocess.DEVNULL)
            plist_path.unlink(missing_ok=True)
        return {"ok": True, "platform": "macos", "removed": True}
    if os.name == "nt":
        proc = subprocess.run(["schtasks", "/Delete", "/F", "/TN", WIN_TASK_NAME], capture_output=True, text=True)
        return {"ok": proc.returncode == 0, "platform": "windows", "stderr": proc.stderr}
    return {"ok": True, "platform": "linux", "note": "请从 crontab -e 移除 prompt-daily 行"}
