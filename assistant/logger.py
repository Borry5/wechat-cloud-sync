"""Structured, secret-redacting rotating logger for CLI & Desktop Assistant diagnostics."""

from __future__ import annotations

import json
import os
import re
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import config

CN = timezone(timedelta(hours=8))
MAX_LOG_BYTES = 5 * 1024 * 1024
MAX_ROTATED = 3

_SECRET_SCRUB_RE = re.compile(r"(?:sk-wx-[A-Za-z0-9_-]{6,}|wx_comm_[A-Za-z0-9_-]{6,}|Bearer\s+[A-Za-z0-9._~+/-]{8,})", re.I)
_LEVEL_ORDER = {"debug": 10, "info": 20, "ok": 20, "warn": 30, "warning": 30, "err": 40, "error": 40}


def log_dir() -> Path:
    return config.app_log_path().parent


def events_log_path() -> Path:
    return log_dir() / "events.jsonl"


_SENSITIVE_KEY_RE = re.compile(r"(?:^|_)(?:admin_key|comm_key|read_key|api_key|key_hex|password|passwd|secret|token|auth)$")


def _scrub(val: Any) -> Any:
    if isinstance(val, str):
        return _SECRET_SCRUB_RE.sub("[REDACTED]", val)
    if isinstance(val, dict):
        out: dict[str, Any] = {}
        for k, v in val.items():
            kl = str(k).lower()
            if _SENSITIVE_KEY_RE.search(kl):
                out[str(k)] = "***" if v else ""
            else:
                out[str(k)] = _scrub(v)
        return out
    if isinstance(val, list):
        return [_scrub(x) for x in val[:50]]
    return val


def _rotate_if_needed(p: Path) -> None:
    try:
        if not p.is_file() or p.stat().st_size < MAX_LOG_BYTES:
            return
        for idx in range(MAX_ROTATED, 0, -1):
            src = p if idx == 1 else p.with_name(f"{p.name}.{idx - 1}")
            dst = p.with_name(f"{p.name}.{idx}")
            if src.is_file():
                os.replace(src, dst)
    except OSError:
        pass


def log_event(level: str, component: str, message: str, data: dict[str, Any] | None = None) -> None:
    """Append a single structured JSONL diagnostic line (never raises)."""
    try:
        p = events_log_path()
        p.parent.mkdir(parents=True, exist_ok=True)
        _rotate_if_needed(p)
        now = time.time()
        norm_lvl = level.lower()
        if norm_lvl == "warning":
            norm_lvl = "warn"
        elif norm_lvl == "err":
            norm_lvl = "error"
        rec: dict[str, Any] = {
            "ts": round(now, 3),
            "time": datetime.fromtimestamp(now, tz=CN).strftime("%Y-%m-%d %H:%M:%S"),
            "level": norm_lvl,
            "component": str(component)[:40],
            "msg": _scrub(str(message))[:800],
        }
        if data:
            rec["data"] = _scrub(data)
        line = json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n"
        with open(p, "a", encoding="utf-8") as fh:
            fh.write(line)
        if os.name != "nt":
            try:
                os.chmod(p, 0o600)
            except OSError:
                pass
    except OSError:
        pass


def read_events(
    *,
    tail: int = 50,
    level: str = "",
    component: str = "",
    since_ts: float = 0.0,
) -> list[dict[str, Any]]:
    p = events_log_path()
    if not p.is_file():
        return []
    min_rank = _LEVEL_ORDER.get(level.strip().lower(), 0) if level else 0
    comp = component.strip().lower()
    items: list[dict[str, Any]] = []
    try:
        # Read at most last 1 MB for snappy CLI diagnostics
        sz = p.stat().st_size
        with open(p, "rb") as fh:
            if sz > 1024 * 1024:
                fh.seek(sz - 1024 * 1024)
                fh.readline()  # discard partial line
            raw = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return []
    for ln in raw.splitlines():
        if not ln.strip():
            continue
        try:
            obj = json.loads(ln)
        except json.JSONDecodeError:
            continue
        if since_ts and float(obj.get("ts") or 0) < since_ts:
            continue
        if min_rank and _LEVEL_ORDER.get(str(obj.get("level") or "").lower(), 0) < min_rank:
            continue
        if comp and str(obj.get("component") or "").lower() != comp:
            continue
        items.append(obj)
    lim = max(1, min(int(tail), 1000))
    return items[-lim:]


def read_app_log_tail(lines: int = 80) -> list[str]:
    p = config.app_log_path()
    if not p.is_file():
        return []
    try:
        sz = p.stat().st_size
        with open(p, "rb") as fh:
            if sz > 256 * 1024:
                fh.seek(sz - 256 * 1024)
                fh.readline()
            txt = fh.read().decode("utf-8", errors="ignore")
    except OSError:
        return []
    lim = max(1, min(int(lines), 500))
    return [_scrub(ln) for ln in txt.splitlines()[-lim:]]


def clear_events() -> dict[str, Any]:
    removed = 0
    p = events_log_path()
    for cand in [p, *(p.with_name(f"{p.name}.{i}") for i in range(1, MAX_ROTATED + 1))]:
        try:
            if cand.is_file():
                cand.unlink()
                removed += 1
        except OSError:
            pass
    return {"ok": True, "removed_files": removed, "path": str(p)}
