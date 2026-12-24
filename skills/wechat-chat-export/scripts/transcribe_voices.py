#!/usr/bin/env python3
"""Cross-platform batch offline voice transcription for exported WeChat WAV files.

Supports:
- Default: `sensevoice` (FunAudioLLM SenseVoice Small INT8 via `sherpa-onnx`, parallel multi-worker,
  auto-punctuated, zero subtitle hallucinations, ~64x realtime on Apple M4)
- Fallback: `whisper` (`whisper-cli` / `whisper-cli.exe` + `ggml-small.bin`)
"""
from __future__ import annotations

import argparse
import array
import concurrent.futures
import json
import os
import re
import subprocess
import sys
import tarfile
import threading
import urllib.request
import wave
from pathlib import Path

BASE_DIR = Path(os.environ.get("WECHAT_EXPORT_HOME", Path(__file__).resolve().parent.parent))
if not (BASE_DIR / "SIWX").is_dir() and (Path(__file__).resolve().parent / "SIWX").is_dir():
    BASE_DIR = Path(__file__).resolve().parent
sys.path.insert(0, str(BASE_DIR))
import bridge_export  # noqa: E402

SENSEVOICE_DIR_NAME = "sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17"
SENSEVOICE_URLS = (
    "https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2",
    "https://gh-proxy.com/https://github.com/k2-fsa/sherpa-onnx/releases/download/asr-models/sherpa-onnx-sense-voice-zh-en-ja-ko-yue-int8-2024-07-17.tar.bz2",
)
_HALLUCINATION_RE = re.compile(
    r"^(?:\(\s*字幕.*?\)|（\s*字幕.*?）|字幕[製制]作.*|字幕由.*提供.*|请不吝点赞.*|订阅我的频道.*|"
    r"感謝觀看.*|感谢观看.*|謝謝觀看.*|谢谢观看.*|Thank you for watching.*|Thanks for watching.*|"
    r"ご視聴ありがとう.*|\[\s*音樂\s*\]|\[\s*音乐\s*\]|\(\s*音乐\s*\)|♪+|[\s.。，,！!？?、…—-]+)$",
    re.I,
)


def _clean_text(raw: str) -> str:
    txt = re.sub(r"\s+", " ", (raw or "").strip())
    return "" if (not txt or _HALLUCINATION_RE.match(txt)) else txt


def _find_sensevoice_dir() -> Path | None:
    cands = [
        BASE_DIR / "models" / SENSEVOICE_DIR_NAME,
        Path.home() / ".wechat-cloud-sync" / "models" / SENSEVOICE_DIR_NAME,
        Path.home() / "WeChatExport" / "models" / SENSEVOICE_DIR_NAME,
    ]
    for d in cands:
        if (d / "model.int8.onnx").is_file() and (d / "tokens.txt").is_file():
            return d
    return None


def _ensure_sensevoice_model() -> Path | None:
    found = _find_sensevoice_dir()
    if found is not None:
        return found
    models_root = BASE_DIR / "models"
    models_root.mkdir(parents=True, exist_ok=True)
    arch = models_root / f"{SENSEVOICE_DIR_NAME}.tar.bz2"
    for url in SENSEVOICE_URLS:
        try:
            print(f"Downloading SenseVoice INT8 model: {url}", flush=True)
            req = urllib.request.Request(url, headers={"User-Agent": "wechat-chat-export/1.5"})
            with urllib.request.urlopen(req, timeout=60) as resp, open(arch, "wb") as wf:
                while True:
                    chunk = resp.read(512 * 1024)
                    if not chunk:
                        break
                    wf.write(chunk)
            if arch.stat().st_size > 80 * 1024 * 1024:
                root_resolved = models_root.resolve()
                with tarfile.open(arch, mode="r:bz2") as tf:
                    for m in tf.getmembers():
                        if m.issym() or m.islnk():
                            continue
                        target = (models_root / m.name).resolve()
                        if target == root_resolved or root_resolved in target.parents:
                            tf.extract(m, models_root)
                arch.unlink(missing_ok=True)
                return _find_sensevoice_dir()
        except Exception as exc:
            print(f"Download failed ({exc}), trying fallback...", file=sys.stderr)
            arch.unlink(missing_ok=True)
    return None


def _read_wav_float32(wp: Path) -> list[float] | None:
    try:
        with wave.open(str(wp), "rb") as wf:
            if wf.getsampwidth() != 2 or wf.getnchannels() != 1:
                return None
            frames = wf.readframes(wf.getnframes())
        arr = array.array("h")
        arr.frombytes(frames[: len(frames) // 2 * 2])
        return [x / 32768.0 for x in arr]
    except Exception:
        return None


def _transcribe_sensevoice(todo: list[Path], model_dir: Path, batch_size: int) -> list[tuple[Path, str]]:
    import sherpa_onnx  # type: ignore

    n_workers = min(4, max(1, (os.cpu_count() or 4) // 2))
    thr_per_worker = max(1, min(2, (os.cpu_count() or 4) // n_workers))
    model_p = str(model_dir / "model.int8.onnx")
    tokens_p = str(model_dir / "tokens.txt")
    tls = threading.local()

    def _decode(wp: Path) -> str:
        samples = _read_wav_float32(wp)
        if not samples:
            return ""
        rec = getattr(tls, "rec", None)
        if rec is None:
            rec = sherpa_onnx.OfflineRecognizer.from_sense_voice(
                model=model_p, tokens=tokens_p, num_threads=thr_per_worker,
                sample_rate=16000, feature_dim=80, decoding_method="greedy_search",
                use_itn=True, language="auto", provider="cpu", debug=False,
            )
            tls.rec = rec
        stream = rec.create_stream()
        stream.accept_waveform(16000, samples)
        rec.decode_stream(stream)
        return _clean_text(stream.result.text)

    out: list[tuple[Path, str]] = []
    with concurrent.futures.ThreadPoolExecutor(max_workers=n_workers) as pool:
        for i in range(0, len(todo), max(1, batch_size)):
            batch = sorted(todo[i : i + max(1, batch_size)], key=lambda p: p.stat().st_size if p.is_file() else 0)
            texts = list(pool.map(_decode, batch))
            out.extend(zip(batch, texts))
            print(f"  Progress (SenseVoice {n_workers}x{thr_per_worker}): {min(i + len(batch), len(todo))}/{len(todo)}", flush=True)
    return out


def main() -> int:
    ap = argparse.ArgumentParser(description="Batch-transcribe missing WeChat voice WAVs (SenseVoice INT8 default, Whisper fallback).")
    ap.add_argument("export_dir", type=Path, help="Export directory containing media/ and *.json")
    ap.add_argument("--engine", choices=["sensevoice", "whisper"], default="sensevoice")
    ap.add_argument("--model", type=Path, default=BASE_DIR / "models/ggml-small.bin", help="Whisper ggml model path (fallback)")
    ap.add_argument("--batch-size", type=int, default=64)
    ap.add_argument("--limit", type=int, default=0, help="Optional cap on WAVs to transcribe")
    args = ap.parse_args()

    export_dir: Path = args.export_dir
    json_files = [p for p in export_dir.glob("*.json") if p.name != "manifest.json" and not p.name.startswith("._")]
    if not json_files:
        print(f"Export JSON not found in {export_dir}", file=sys.stderr)
        return 1
    jf = json_files[0]
    data = json.loads(jf.read_text(encoding="utf-8"))
    messages = data.get("messages", [])
    session = data.get("session", {})

    dec_root = BASE_DIR / "decrypted"
    dec_dir = next((d for d in dec_root.iterdir() if d.is_dir() and (d / "message").is_dir()), None) if dec_root.is_dir() else None
    packed_map = (
        bridge_export._load_packed_voicetrans_map(dec_dir, session.get("wxid", ""))
        if dec_dir and session.get("wxid")
        else {}
    )

    cache_path = export_dir / "ai_ready" / "whisper_cache.jsonl"
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    cached: dict[str, str] = {}
    if cache_path.is_file():
        for ln in cache_path.read_text(encoding="utf-8").splitlines():
            if ln.strip():
                obj = json.loads(ln)
                cached[obj["mediaFile"]] = obj["text"]

    todo: list[Path] = []
    for msg in messages:
        if int(msg.get("localType") or 0) != 34:
            continue
        mf = msg.get("mediaFile") or ""
        if not mf.lower().endswith(".wav") or mf in cached:
            continue
        builtin = bridge_export._extract_builtin_voicetrans(msg.get("rawContent") or "") or packed_map.get(
            (int(msg.get("createTime") or 0), int(msg.get("localId") or 0)), ""
        )
        if builtin:
            continue
        wp = export_dir / mf
        if wp.is_file():
            todo.append(wp)

    if args.limit > 0:
        todo = todo[: args.limit]
    print(f"WAVs to transcribe: {len(todo)} (cached: {len(cached)}, engine: {args.engine})")

    engine = args.engine
    if engine == "sensevoice":
        try:
            import sherpa_onnx  # noqa: F401

            sv_dir = _ensure_sensevoice_model()
            if sv_dir is None:
                raise RuntimeError("SenseVoice model unavailable")
            with open(cache_path, "a", encoding="utf-8") as cf:
                for wp, text in _transcribe_sensevoice(todo, sv_dir, args.batch_size):
                    rel = str(wp.relative_to(export_dir))
                    cached[rel] = text
                    cf.write(json.dumps({"mediaFile": rel, "text": text, "engine": "sensevoice"}, ensure_ascii=False) + "\n")
                cf.flush()
        except Exception as exc:
            print(f"SenseVoice unavailable ({exc}); falling back to whisper-cli...", file=sys.stderr)
            engine = "whisper"

    if engine == "whisper" and todo:
        whisper_cli = bridge_export._find_whisper_cli()
        if not whisper_cli:
            print("Neither sherpa-onnx/SenseVoice nor whisper-cli is available.", file=sys.stderr)
            return 1
        if not args.model.is_file():
            print(f"Whisper model not found: {args.model}", file=sys.stderr)
            return 1
        with open(cache_path, "a", encoding="utf-8") as cf:
            for i in range(0, len(todo), max(1, args.batch_size)):
                batch = todo[i : i + max(1, args.batch_size)]
                cmd = [whisper_cli, "-m", str(args.model), "-l", "zh", "-nt", "-np", "-otxt", *[str(p) for p in batch]]
                subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                for wp in batch:
                    txt_file = Path(str(wp) + ".txt")
                    text = _clean_text(txt_file.read_text(encoding="utf-8", errors="replace")) if txt_file.is_file() else ""
                    txt_file.unlink(missing_ok=True)
                    rel = str(wp.relative_to(export_dir))
                    cached[rel] = text
                    cf.write(json.dumps({"mediaFile": rel, "text": text, "engine": "whisper"}, ensure_ascii=False) + "\n")
                cf.flush()
                print(f"  Progress (Whisper): {min(i + len(batch), len(todo))}/{len(todo)}", flush=True)

    orig_runner = bridge_export._run_whisper_cli
    bridge_export._run_whisper_cli = lambda _cli, _m, wp: cached.get(str(wp.relative_to(export_dir)), "")
    try:
        md_p, jl_p, st = bridge_export._enrich_ai_export(
            jf, export_dir, whisper_cli="cached", whisper_model=args.model, stt_missing=True, dec_dir=dec_dir
        )
    finally:
        bridge_export._run_whisper_cli = orig_runner
    print("Rebuilt:", st, md_p, jl_p)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
