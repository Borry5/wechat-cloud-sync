"""Cross-platform Whisper CLI discovery & batch transcription helper."""

from __future__ import annotations

import json
import os
import shutil
import subprocess
from pathlib import Path
from typing import Any


def find_whisper_cli(configured: str = "") -> str | None:
    if configured and Path(configured).expanduser().is_file():
        return str(Path(configured).expanduser())
    env_cli = os.environ.get("WHISPER_CLI", "").strip()
    if env_cli and Path(env_cli).is_file():
        return env_cli
    for name in ("whisper-cli", "whisper-cli.exe", "whisper-cpp", "main"):
        hit = shutil.which(name)
        if hit:
            return hit
    for cand in (
        Path("/opt/homebrew/bin/whisper-cli"),
        Path("/usr/local/bin/whisper-cli"),
    ):
        if cand.is_file():
            return str(cand)
    return None


def stt_status(cfg: dict[str, Any]) -> dict[str, Any]:
    local = cfg.get("local") or {}
    cli = find_whisper_cli(str(local.get("whisper_cli") or ""))
    model = Path(str(local.get("whisper_model") or "")).expanduser()
    return {
        "whisper_cli": cli or "",
        "cli_available": bool(cli),
        "model_path": str(model),
        "model_available": model.is_file(),
    }


def transcribe_export_dir(export_dir: Path, cfg: dict[str, Any], *, limit: int = 0, batch_size: int = 32) -> dict[str, Any]:
    """Run resumable offline Whisper transcription for WAV files inside an export folder."""
    st = stt_status(cfg)
    if not st["cli_available"]:
        return {"ok": False, "error": "未找到 whisper-cli（macOS: brew install whisper-cpp；Windows: 下载 whisper-cli.exe 到 PATH）"}
    if not st["model_available"]:
        return {"ok": False, "error": f"未找到 Whisper 模型文件: {st['model_path']}"}

    media_dir = export_dir / "media"
    if not media_dir.is_dir():
        return {"ok": False, "error": f"导出目录无 media/ 子目录: {export_dir}"}

    cache_path = export_dir / "ai_ready" / "whisper_cache.jsonl"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cached: dict[str, str] = {}
    if cache_path.is_file():
        for ln in cache_path.read_text(encoding="utf-8", errors="ignore").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                if obj.get("mediaFile"):
                    cached[str(obj["mediaFile"])] = str(obj.get("text") or "")

    todo = []
    for wp in sorted(media_dir.glob("*.wav")):
        if wp.name.startswith("._"):
            continue
        rel = str(wp.relative_to(export_dir)).replace("\\", "/")
        if rel not in cached:
            todo.append(wp)
    if limit > 0:
        todo = todo[:limit]

    done = 0
    with open(cache_path, "a", encoding="utf-8") as cf:
        for i in range(0, len(todo), batch_size):
            batch = todo[i : i + batch_size]
            cmd = [st["whisper_cli"], "-m", st["model_path"], "-l", "zh", "-nt", "-np", "-otxt", *[str(p) for p in batch]]
            subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
            for wp in batch:
                txt_file = Path(str(wp) + ".txt")
                text = ""
                if txt_file.is_file():
                    text = txt_file.read_text(encoding="utf-8", errors="replace").strip()
                    txt_file.unlink(missing_ok=True)
                rel = str(wp.relative_to(export_dir)).replace("\\", "/")
                cached[rel] = text
                cf.write(json.dumps({"mediaFile": rel, "text": text}, ensure_ascii=False) + "\n")
                done += 1
            cf.flush()

    return {"ok": True, "transcribed": done, "cached_total": len(cached), "cache_path": str(cache_path)}
