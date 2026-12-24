#!/usr/bin/env python3
"""Prepare an unsandboxed debug copy of WeChat.app and capture the 32-byte master key.

On macOS 26/27+, an ad-hoc sandboxed copy of WeChat.app without Tencent's team ID is
blocked by the file system sandbox from opening ~/Library/Containers/com.tencent.xinWeChat/Data/.
Removing App Sandbox on a private debug copy and launching it directly from an
FDA-authorized Terminal lets it read the WeChat container while keeping SIP enabled
and /Applications/WeChat.app completely untouched.
"""
from __future__ import annotations

import argparse
import os
import plistlib
import shutil
import struct
import subprocess
import sys
import tempfile
import time
from pathlib import Path

BASE_DIR = Path(os.environ.get("WECHAT_EXPORT_HOME", Path(__file__).resolve().parent.parent))
if not (BASE_DIR / "chatlog-keeper").is_dir() and (Path(__file__).resolve().parent / "chatlog-keeper").is_dir():
    BASE_DIR = Path(__file__).resolve().parent
CK_DIR = BASE_DIR / "chatlog-keeper"
sys.path.insert(0, str(CK_DIR))

from chatlog_keeper import wechat_db, wechat_key_identity  # noqa: E402

SOURCE_APP = Path("/Applications/WeChat.app")
DEBUG_ROOT = Path.home() / "Library/Application Support/chatlog-keeper/debug-apps"
UNSANDBOXED_APP = DEBUG_ROOT / "WeChat-unsandboxed.app"
DYLIB_SRC = Path(__file__).resolve().parent / "wechat_capture_macos27.m"
DYLIB_BIN = Path.home() / "Library/Application Support/chatlog-keeper/bin/wechat_capture_macos27.dylib"
DEFAULT_CONTAINER = Path.home() / "Library/Containers/com.tencent.xinWeChat/Data"


def _ensure_dylib() -> Path:
    DYLIB_BIN.parent.mkdir(parents=True, exist_ok=True)
    if not DYLIB_BIN.is_file() or DYLIB_BIN.stat().st_mtime < DYLIB_SRC.stat().st_mtime:
        subprocess.run(
            [
                "xcrun", "clang", "-dynamiclib", "-arch", "arm64",
                "-mmacosx-version-min=11.0", "-O2", "-fobjc-arc",
                "-framework", "Foundation",
                str(DYLIB_SRC),
                "-Wl,-install_name,@rpath/wechat_capture_macos27.dylib",
                "-o", str(DYLIB_BIN),
            ],
            check=True,
        )
        DYLIB_BIN.chmod(0o755)
        subprocess.run(["codesign", "--force", "--sign", "-", str(DYLIB_BIN)], check=True)
    return DYLIB_BIN


def _resign_unsandboxed_app() -> Path:
    DEBUG_ROOT.mkdir(parents=True, exist_ok=True)
    if not (UNSANDBOXED_APP / "Contents/MacOS/WeChat").is_file():
        if UNSANDBOXED_APP.exists():
            shutil.rmtree(UNSANDBOXED_APP)
        subprocess.run(["ditto", str(SOURCE_APP), str(UNSANDBOXED_APP)], check=True)
        ent = {
            "com.apple.security.get-task-allow": True,
            "com.apple.security.cs.allow-jit": True,
        }
        with tempfile.NamedTemporaryFile(suffix=".plist", delete=False) as tf:
            plistlib.dump(ent, tf)
            plist_path = Path(tf.name)
        try:
            for na in [
                UNSANDBOXED_APP / "Contents/MacOS/XPlayer.app",
                UNSANDBOXED_APP / "Contents/MacOS/WeChatHelper.app",
                UNSANDBOXED_APP / "Contents/MacOS/WeChatAppEx.app",
            ]:
                if na.exists():
                    subprocess.run(
                        ["codesign", "--force", "--deep", "--sign", "-", "--entitlements", str(plist_path), str(na)],
                        check=True,
                    )
            subprocess.run(
                ["codesign", "--force", "--sign", "-", "--entitlements", str(plist_path), str(UNSANDBOXED_APP)],
                check=True,
            )
        finally:
            plist_path.unlink(missing_ok=True)
    return UNSANDBOXED_APP


def capture_key(container_data: Path, account: str, timeout_s: float = 60.0) -> str:
    data_root = container_data / "Documents/xwechat_files"
    db_path = data_root / account / "db_storage/message/message_0.db"
    if not db_path.is_file():
        raise FileNotFoundError(f"Database not found: {db_path}")

    page1 = db_path.read_bytes()[:4096]
    dylib = _ensure_dylib()
    app = _resign_unsandboxed_app()
    exe = app / "Contents/MacOS/WeChat"

    with tempfile.TemporaryDirectory(prefix="wx_cap_") as td:
        fifo_path = Path(td) / "key.fifo"
        os.mkfifo(fifo_path, 0o600)
        os.chmod(fifo_path, 0o600)
        read_fd = os.open(fifo_path, os.O_RDONLY | os.O_NONBLOCK)
        env = dict(os.environ)
        env["DYLD_INSERT_LIBRARIES"] = str(dylib)
        env["CHATLOG_KEEPER_WECHAT_KEY_FIFO"] = str(fifo_path)
        env["CHATLOG_WECHAT_CONTAINER"] = str(container_data)

        print("Launching private debug copy (click Enter WeChat if prompted; closes automatically)...")
        proc = subprocess.Popen([str(exe)], env=env, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)
        buf = bytearray()
        events: list[tuple[int, int]] = []
        matched_key: bytes | None = None
        deadline = time.time() + timeout_s
        try:
            while time.time() < deadline:
                while True:
                    try:
                        chunk = os.read(read_fd, 4096)
                    except BlockingIOError:
                        break
                    if not chunk:
                        break
                    buf.extend(chunk)
                while len(buf) >= 4:
                    if buf.startswith(b"WXK1"):
                        if len(buf) < 36:
                            break
                        cand = bytes(buf[4:36])
                        del buf[:36]
                        if wechat_db._verify_key_v4(cand, page1):
                            matched_key = cand
                            break
                    elif buf.startswith(b"WXS1"):
                        if len(buf) < 16:
                            break
                        code = buf[4]
                        detail = struct.unpack_from("<I", buf, 5)[0]
                        events.append((code, detail))
                        del buf[:16]
                    else:
                        del buf[:1]
                if matched_key is not None or proc.poll() is not None:
                    break
                time.sleep(0.1)
        finally:
            os.close(read_fd)
            if proc.poll() is None:
                proc.terminate()
                try:
                    proc.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    proc.kill()

        if matched_key is None:
            raise RuntimeError(f"Failed to capture verified key (events={events}, rc={proc.poll()})")

        snapshots = wechat_key_identity.target_snapshots([db_path])
        target = wechat_key_identity.matching_target(matched_key, snapshots)
        status, saved_path = wechat_key_identity.save_for_target(matched_key, target, snapshots)
        print(f"[key] Captured & verified! status={status} saved={saved_path}")
        return matched_key.hex()


def main() -> int:
    ap = argparse.ArgumentParser()
    ap.add_argument("--container", type=Path, default=DEFAULT_CONTAINER)
    ap.add_argument("--account", required=True)
    ap.add_argument("--timeout", type=float, default=60.0)
    args = ap.parse_args()
    capture_key(args.container, args.account, args.timeout)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
