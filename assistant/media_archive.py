"""Optional incremental local media extraction into OS-standard app data directory.

Used during the Decrypt/Archive stage to copy selected photos, videos, audio,
documents, archives, and other common files from decrypted/source directories
into `<AppData>/decrypted/<source>/<account>/media/<category>/` without touching
live client locks or duplicating unchanged files.
"""

from __future__ import annotations

import os
import shutil
import time
from pathlib import Path
from typing import Any, Callable

CATEGORY_EXTS: dict[str, frozenset[str]] = {
    "images": frozenset({".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic", ".heif", ".bmp", ".tiff"}),
    "video": frozenset({".mp4", ".mov", ".mkv", ".avi", ".webm", ".m4v", ".flv", ".wmv"}),
    "audio": frozenset({".wav", ".mp3", ".m4a", ".ogg", ".opus", ".aac", ".flac", ".amr", ".silk", ".slk"}),
    "documents": frozenset({".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".csv", ".rtf", ".pages", ".numbers", ".key"}),
    "archives": frozenset({".zip", ".rar", ".7z", ".tar", ".gz", ".bz2", ".xz", ".tgz"}),
    "other_files": frozenset({".json", ".xml", ".html", ".htm", ".log", ".sql", ".py", ".js", ".ts", ".java", ".swift", ".c", ".cpp", ".go", ".rs"}),
}

MIN_FREE_DISK_BYTES = 2 * 1024 * 1024 * 1024  # Keep at least 2 GB free locally


def normalize_media_extract_opts(raw: dict[str, Any] | None) -> dict[str, Any]:
    r = raw or {}
    return {
        "enabled": bool(r.get("enabled", False)),
        "images": bool(r.get("images", False)),
        "video": bool(r.get("video", False)),
        "audio": bool(r.get("audio", False)),
        "documents": bool(r.get("documents", False)),
        "archives": bool(r.get("archives", False)),
        "other_files": bool(r.get("other_files", False)),
        "max_file_mb": max(1, min(int(r.get("max_file_mb") or 50), 2048)),
    }


def _ext_to_category(suffix: str, opts: dict[str, Any]) -> str | None:
    ext = suffix.lower()
    for cat, exts in CATEGORY_EXTS.items():
        if opts.get(cat) and ext in exts:
            return cat
    return None


def extract_media_files(
    source_dirs: list[Path],
    dest_media_root: Path,
    opts: dict[str, Any] | None,
    *,
    full: bool = False,
    log_cb: Callable[[str], None] | None = None,
    cancel_event: Any | None = None,
) -> dict[str, Any]:
    """Incrementally copy matching media categories into `dest_media_root/<category>/`."""
    norm = normalize_media_extract_opts(opts)
    if not norm["enabled"]:
        return {"ok": True, "enabled": False, "copied": 0, "skipped": 0, "bytes": 0, "by_category": {}}

    active_cats = [c for c in CATEGORY_EXTS if norm.get(c)]
    if not active_cats:
        return {"ok": True, "enabled": True, "copied": 0, "skipped": 0, "bytes": 0, "by_category": {}, "note": "未勾选任何文件分类"}

    max_bytes = norm["max_file_mb"] * 1024 * 1024
    dest_media_root.mkdir(parents=True, exist_ok=True)
    copied = 0
    skipped = 0
    oversized = 0
    errors = 0
    bytes_copied = 0
    by_cat: dict[str, int] = {c: 0 for c in active_cats}
    stopped_low_disk = False
    t0 = time.monotonic()

    for sdir in source_dirs:
        if not sdir.is_dir():
            continue
        for fp in sorted(sdir.rglob("*")):
            if cancel_event is not None and cancel_event.is_set():
                return {"ok": False, "cancelled": True, "copied": copied, "skipped": skipped, "bytes": bytes_copied, "by_category": by_cat}
            if not fp.is_file() or fp.name.startswith("._") or fp.name == ".DS_Store":
                continue
            cat = _ext_to_category(fp.suffix, norm)
            if not cat:
                continue
            try:
                st = fp.stat()
            except OSError:
                errors += 1
                continue
            if st.st_size <= 0 or st.st_size > max_bytes:
                oversized += 1
                continue
            # Preserve relative subfolder structure cleanly (sanitized inside dest_cat)
            try:
                rel = fp.relative_to(sdir)
            except ValueError:
                rel = Path(fp.name)
            dest = dest_media_root / cat / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            if not full and dest.is_file():
                try:
                    dst_st = dest.stat()
                    if dst_st.st_size == st.st_size and int(dst_st.st_mtime) >= int(st.st_mtime):
                        skipped += 1
                        continue
                except OSError:
                    pass
            try:
                free_b = shutil.disk_usage(str(dest_media_root)).free
                if free_b - st.st_size < MIN_FREE_DISK_BYTES:
                    stopped_low_disk = True
                    if log_cb:
                        log_cb("本地磁盘剩余不足 2 GB，已自动停止继续复制媒体文件。")
                    break
                shutil.copy2(fp, dest)
                copied += 1
                bytes_copied += st.st_size
                by_cat[cat] = by_cat.get(cat, 0) + 1
            except OSError:
                errors += 1
        if stopped_low_disk:
            break

    return {
        "ok": not stopped_low_disk,
        "enabled": True,
        "dest": str(dest_media_root),
        "copied": copied,
        "skipped": skipped,
        "oversized": oversized,
        "errors": errors,
        "bytes": bytes_copied,
        "low_disk_stopped": stopped_low_disk,
        "by_category": by_cat,
        "elapsed_sec": round(time.monotonic() - t0, 2),
    }
