"""Cross-platform Whisper CLI discovery, SILK-to-WAV decode, and resumable text-only voice STT sync."""

from __future__ import annotations

import hashlib
import io
import json
import os
import platform
import re
import shutil
import sqlite3
import subprocess
import sys
import tarfile
import tempfile
import time
import urllib.request
import wave
from pathlib import Path
from typing import Any, Callable

import config
import redaction
import server_control
import wechat_local

_HALLUCINATION_RE = re.compile(
    r"^(?:\(\s*字幕.*?\)|（\s*字幕.*?）|字幕[製制]作.*|字幕由.*提供.*|请不吝点赞.*|订阅我的频道.*|"
    r"感謝觀看.*|感谢观看.*|謝謝觀看.*|谢谢观看.*|Thank you for watching.*|Thanks for watching.*|"
    r"ご視聴ありがとう.*|\[\s*音樂\s*\]|\[\s*音乐\s*\]|\(\s*音乐\s*\)|♪+)$",
    re.I,
)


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


def stt_cache_path() -> Path:
    return config.default_config_dir() / "voice_transcripts_cache.jsonl"


def _has_pilk() -> bool:
    try:
        import pilk  # type: ignore  # noqa: F401

        return True
    except Exception:
        return False


def find_whisper_model(cfg: dict[str, Any]) -> Path | None:
    local = cfg.get("local") or {}
    cands: list[Path] = []
    conf = str(local.get("whisper_model") or "").strip()
    if conf:
        cands.append(Path(conf).expanduser())
    exp_home = str(local.get("export_home") or "").strip()
    if exp_home:
        cands.append(Path(exp_home).expanduser() / "models" / "ggml-small.bin")
    cands.extend([
        config.default_config_dir() / "models" / "ggml-small.bin",
        Path.home() / ".cache" / "whisper" / "ggml-small.bin",
        Path.home() / "WeChatExport" / "models" / "ggml-small.bin",
    ])
    for p in cands:
        if p.is_file() and p.stat().st_size > 10 * 1024 * 1024:
            return p
    return None


def _auto_find_existing_pilk_site(cfg: dict[str, Any]) -> Path | None:
    """Locate an existing venv containing pilk (compatible Python major.minor only)."""
    cur_mm = f"{sys.version_info.major}.{sys.version_info.minor}"
    local = cfg.get("local") or {}
    roots: list[Path] = []
    if local.get("export_home"):
        roots.append(Path(str(local["export_home"])).expanduser() / ".venv")
    roots.append(Path.home() / ".local" / "share" / "wechat-cloud-sync" / ".venv")
    if sys.platform == "darwin" and Path("/Volumes").is_dir():
        try:
            roots.extend(sorted(Path("/Volumes").glob("*/02-微信工具与数据/WeChatExport/.venv")))
            roots.extend(sorted(Path("/Volumes").glob("*/WeChatExport/.venv")))
        except OSError:
            pass
    for root in roots:
        if os.name == "nt":
            sp = root / "Lib" / "site-packages"
            if (sp / "pilk").is_dir():
                return sp
        else:
            sp = root / "lib" / f"python{cur_mm}" / "site-packages"
            if (sp / "pilk").is_dir():
                return sp
    return None


def _download_whisper_model(dest: Path, log_cb: Callable[[str, str], None] | None = None, progress_cb: Callable[[str], None] | None = None) -> bool:
    urls = (
        "https://hf-mirror.com/ggerganov/whisper.cpp/resolve/main/ggml-small.bin",
        "https://huggingface.co/ggerganov/whisper.cpp/resolve/main/ggml-small.bin",
    )
    dest.parent.mkdir(parents=True, exist_ok=True)
    tmp = dest.with_suffix(".part")
    for url in urls:
        try:
            if log_cb:
                log_cb(f"正在自动下载 Whisper small 模型：{url}", "info")
            req = urllib.request.Request(url, headers={"User-Agent": "WeChatCloudSync/1.4"})
            with urllib.request.urlopen(req, timeout=60) as resp:
                tot = int(resp.headers.get("Content-Length") or 0)
                got = 0
                last_t = 0.0
                with open(tmp, "wb") as wf:
                    while True:
                        buf = resp.read(512 * 1024)
                        if not buf:
                            break
                        wf.write(buf)
                        got += len(buf)
                        now = time.monotonic()
                        if progress_cb and (now - last_t > 0.3 or got == tot):
                            last_t = now
                            pct = f"{got / tot * 100:.1f}%" if tot > 0 else f"{got / 1048576:.1f} MB"
                            progress_cb(f"下载 ggml-small.bin：{got / 1048576:.1f} / {tot / 1048576:.1f} MB（{pct}）" if tot else f"下载 ggml-small.bin：{pct}")
            if tmp.stat().st_size > 100 * 1024 * 1024:
                os.replace(tmp, dest)
                if log_cb:
                    log_cb(f"Whisper 模型下载完成：{dest}", "ok")
                return True
        except Exception as exc:
            if log_cb:
                log_cb(f"镜像下载失败，切换备用源：{exc}", "warn")
            tmp.unlink(missing_ok=True)
    return False


def ensure_stt_dependencies(
    cfg: dict[str, Any],
    *,
    log_cb: Callable[[str, str], None] | None = None,
    detail_cb: Callable[[str], None] | None = None,
) -> dict[str, Any]:
    """Auto-discover missing STT dependencies (`pilk`, `whisper-cli`, `ggml-small.bin`) and auto-install them."""
    def _log(msg: str, lvl: str = "info") -> None:
        if log_cb:
            log_cb(msg, lvl)

    # 1. pilk (SILK decoder)
    if not _has_pilk():
        found_sp = _auto_find_existing_pilk_site(cfg)
        if found_sp is not None:
            sys.path.insert(0, str(found_sp))
            _log(f"自动复用本地已安装的 pilk：{found_sp}", "ok")
    if not _has_pilk():
        _log("未检测到 pilk（SILK 解码库），正在自动执行 pip install pilk…", "info")
        if detail_cb:
            detail_cb("正在自动安装 pilk（SILK 语音解码库）…")
        cmd = [sys.executable, "-m", "pip", "install", "pilk"]
        if sys.prefix == sys.base_prefix and sys.platform != "win32":
            cmd.append("--break-system-packages")
        proc = subprocess.run(cmd, capture_output=True, text=True, timeout=300)
        if proc.returncode == 0:
            import importlib
            importlib.invalidate_caches()
            _log("pilk 自动安装成功", "ok")
        else:
            _log(f"pilk 自动安装失败：{(proc.stderr or proc.stdout)[-300:]}", "err")
            return {"ok": False, "error": "无法自动安装 pilk，请检查网络或编译器环境"}

    # 2. whisper-cli binary
    cli = find_whisper_cli(str((cfg.get("local") or {}).get("whisper_cli") or ""))
    if not cli:
        if sys.platform == "darwin" and shutil.which("brew"):
            _log("未检测到 whisper-cli，正在自动执行 brew install whisper-cpp…", "info")
            if detail_cb:
                detail_cb("正在通过 Homebrew 自动安装 whisper-cpp…")
            proc = subprocess.run(["brew", "install", "whisper-cpp"], capture_output=True, text=True, timeout=600)
            if proc.returncode == 0:
                cli = find_whisper_cli("")
                if cli:
                    _log(f"whisper-cli 自动安装成功：{cli}", "ok")
            else:
                _log(f"brew install whisper-cpp 失败：{(proc.stderr or proc.stdout)[-300:]}", "err")
        elif os.name == "nt" and shutil.which("winget"):
            _log("未检测到 whisper-cli，正在尝试 winget 安装…", "info")
            subprocess.run(["winget", "install", "-e", "--id", "ggml.whisper.cpp"], capture_output=True, text=True, timeout=600)
            cli = find_whisper_cli("")
    if not cli:
        return {"ok": False, "error": "未找到且无法自动安装 whisper-cli（macOS: brew install whisper-cpp；Windows: 下载 whisper-cli.exe 加入 PATH）"}

    # 3. ggml-small.bin model
    model = find_whisper_model(cfg)
    if model is None:
        dest = config.default_config_dir() / "models" / "ggml-small.bin"
        if _download_whisper_model(dest, log_cb=log_cb, progress_cb=detail_cb):
            model = dest
    if model is None:
        return {"ok": False, "error": "未找到且无法自动下载 ggml-small.bin Whisper 模型"}

    return {"ok": True, "whisper_cli": cli, "model_path": str(model)}


def stt_status(cfg: dict[str, Any]) -> dict[str, Any]:
    local = cfg.get("local") or {}
    cli = find_whisper_cli(str(local.get("whisper_cli") or ""))
    model = find_whisper_model(cfg) or Path(str(local.get("whisper_model") or "")).expanduser()
    cp = stt_cache_path()
    cached_n = 0
    if cp.is_file():
        try:
            with open(cp, "r", encoding="utf-8", errors="ignore") as f:
                cached_n = sum(1 for ln in f if ln.strip())
        except OSError:
            pass
    return {
        "whisper_cli": cli or "",
        "cli_available": bool(cli),
        "model_path": str(model),
        "model_available": model.is_file(),
        "pilk_available": _has_pilk(),
        "cache_path": str(cp),
        "cached_entries": cached_n,
    }


def clean_whisper_text(raw: str) -> str:
    txt = (raw or "").strip()
    txt = re.sub(r"\s+", " ", txt)
    if not txt:
        return ""
    if _HALLUCINATION_RE.match(txt):
        return ""
    return txt


def load_global_stt_cache() -> dict[tuple[str, int, int], str]:
    """Load persistent resumable voice transcript cache (text only, never audio)."""
    out: dict[tuple[str, int, int], str] = {}
    cp = stt_cache_path()
    if not cp.is_file():
        return out
    try:
        with open(cp, "r", encoding="utf-8", errors="ignore") as f:
            for ln in f:
                if not ln.strip():
                    continue
                try:
                    obj = json.loads(ln)
                    sid = str(obj.get("session_id") or "")
                    ct = int(obj.get("create_time") or 0)
                    lid = int(obj.get("local_id") or 0)
                    if sid:
                        out[(sid, ct, lid)] = str(obj.get("text") or "")
                except Exception:
                    continue
    except OSError:
        pass
    return out


def _load_media_voice_index(dec_dir: Path) -> dict[tuple[str, int, int], tuple[Path, int, int]]:
    """Map (username, create_time, local_id) -> (media_db_path, chat_name_id, svr_id) without holding blobs in RAM."""
    idx: dict[tuple[str, int, int], tuple[Path, int, int]] = {}
    msg_dir = dec_dir / "message"
    if not msg_dir.is_dir():
        return idx
    for mp in sorted(msg_dir.glob("media_*.db")):
        if mp.name.startswith("._"):
            continue
        conn = wechat_local._open_ro(mp)
        try:
            tabs = {r[0] for r in conn.execute("SELECT name FROM sqlite_master WHERE type='table'")}
            if "VoiceInfo" not in tabs or "Name2Id" not in tabs:
                continue
            cols = [r[1] for r in conn.execute("PRAGMA table_info(Name2Id)")]
            ncol = "user_name" if "user_name" in cols else ("name" if "name" in cols else "")
            if not ncol:
                continue
            id2name = {int(rid): str(u) for rid, u in conn.execute(f"SELECT rowid, {ncol} FROM Name2Id") if u}
            for cnid, ct, lid, svr_id in conn.execute(
                "SELECT chat_name_id, create_time, local_id, svr_id FROM VoiceInfo WHERE voice_data IS NOT NULL AND length(voice_data) > 0"
            ):
                u = id2name.get(int(cnid or 0), "")
                if u:
                    idx[(u, int(ct or 0), int(lid or 0))] = (mp, int(cnid or 0), int(svr_id or 0))
        except sqlite3.Error:
            continue
        finally:
            conn.close()
    return idx


def _decode_silk_to_wav(silk_bytes: bytes, tmp_dir: Path, stem: str) -> Path | None:
    import pilk  # type: ignore

    if not silk_bytes or len(silk_bytes) < 200:
        return None
    silk_p = tmp_dir / f"{stem}.silk"
    pcm_p = tmp_dir / f"{stem}.pcm"
    wav_p = tmp_dir / f"{stem}.wav"
    try:
        silk_p.write_bytes(silk_bytes)
        pilk.decode(str(silk_p), str(pcm_p), pcm_rate=16000)
        pcm = pcm_p.read_bytes()
        if len(pcm) < 6400:  # < 0.2s silent/click noise
            return None
        with wave.open(str(wav_p), "wb") as wf:
            wf.setnchannels(1)
            wf.setsampwidth(2)
            wf.setframerate(16000)
            wf.writeframes(pcm)
        return wav_p
    except Exception:
        return None
    finally:
        silk_p.unlink(missing_ok=True)
        pcm_p.unlink(missing_ok=True)


def _upload_transcript_updates(
    client: server_control.ServerClient,
    session_metas: dict[str, dict[str, Any]],
    rows: list[dict[str, Any]],
    *,
    enforce_server_redaction: bool,
    source_host: str,
) -> dict[str, Any]:
    """Pack ONLY text/voice_transcript rows (NEVER audio bytes) into a tiny tar.gz and upsert."""
    if not rows:
        return {"inserted": 0, "updated": 0, "skipped": 0}
    lines: list[bytes] = []
    seen_sids = {r["session_id"] for r in rows}
    for sid in seen_sids:
        sm = session_metas.get(sid)
        if sm:
            lines.append((json.dumps({"type": "session", **sm}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    for it in rows:
        lines.append((json.dumps({"type": "msg", "item": it}, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    jsonl_bytes = b"".join(lines)
    manifest_bytes = json.dumps({"version": 1, "chunk_index": 0, "messages": len(rows), "text_only": True}).encode("utf-8")
    with tempfile.NamedTemporaryFile(suffix=".tar.gz", delete=False) as tf_out:
        arch_p = Path(tf_out.name)
    try:
        with tarfile.open(arch_p, mode="w:gz", compresslevel=6) as tf:
            ti_m = tarfile.TarInfo("manifest.json")
            ti_m.size = len(manifest_bytes)
            tf.addfile(ti_m, io.BytesIO(manifest_bytes))
            ti_d = tarfile.TarInfo("messages.jsonl")
            ti_d.size = len(jsonl_bytes)
            tf.addfile(ti_d, io.BytesIO(jsonl_bytes))
        return client.upload_archive(arch_p, enforce_server_redaction=enforce_server_redaction, source_host=source_host)
    finally:
        arch_p.unlink(missing_ok=True)


def transcribe_from_media_dbs(
    cfg: dict[str, Any],
    *,
    kinds: tuple[str, ...] = ("私聊", "群聊"),
    batch_size: int = 48,
    limit: int = 0,
    push_to_cloud: bool = True,
    upload_every: int = 400,
    job: Any | None = None,
    stdout_progress: bool = False,
) -> dict[str, Any]:
    """Decode local WeChat SILK voices -> Whisper text -> resumable cache -> optional text-only cloud upsert.

    GUARANTEE: Audio blobs are decoded strictly inside a temporary directory and deleted immediately after
    each batch. ZERO audio files are ever saved permanently or uploaded to object storage.
    """
    import sync_engine

    t0 = time.monotonic()
    def _log(msg: str, level: str = "info") -> None:
        if job is not None:
            job.log(msg, level)
        if stdout_progress:
            print(f"[{time.strftime('%H:%M:%S')}] [{level.upper()}] {msg}", flush=True)

    if job is not None:
        job.set_step("scan", "running", "检查与自动安装依赖", 0.0)
        job.update(phase="scan", phase_label="检查/自动安装 STT 依赖", overall_pct=1.0, detail="自动查找 pilk / whisper-cli / ggml-small.bin，缺失将自动安装…")

    deps = ensure_stt_dependencies(
        cfg,
        log_cb=_log,
        detail_cb=(lambda d: job.update(detail=d)) if job is not None else None,
    )
    if not deps.get("ok"):
        return {"ok": False, "error": str(deps.get("error") or "依赖准备失败")}
    st = {"whisper_cli": deps["whisper_cli"], "model_path": deps["model_path"]}

    dec_dir = wechat_local.find_decrypted_dir(cfg)
    if not dec_dir:
        return {"ok": False, "error": "未找到已解密微信数据库目录"}

    def _check_cancel() -> bool:
        return bool(job is not None and job.is_cancelled)

    if job is not None:
        job.set_step("scan", "running", "扫描待转写语音", 0.0)
        job.update(phase="scan", phase_label="扫描私聊/群聊未转写语音", overall_pct=2.0, detail="正在建立本地 media_*.db 语音索引（仅读取本地，不上传音频）…")

    my_wxid = wechat_local.detect_my_wxid(dec_dir)
    contacts = wechat_local.load_contacts(dec_dir)
    exp_home = Path(str((cfg.get("local") or {}).get("export_home") or "")).expanduser()
    existing_cache = wechat_local.load_whisper_cache(exp_home)
    global_cache = load_global_stt_cache()
    media_idx = _load_media_voice_index(dec_dir)
    _log(f"语音库索引完成：{len(media_idx):,} 条 SILK · 已有缓存 {len(global_cache):,} 条")

    # Collect todo voice messages ordered strictly by `kinds` (e.g. 私聊 first, then 群聊)
    todos: list[dict[str, Any]] = []
    session_metas: dict[str, dict[str, Any]] = {}
    msg_dir = dec_dir / "message"
    dbs = sorted(p for p in msg_dir.glob("message_*.db") if not p.name.startswith("._") and re.match(r"^message_\d+\.db$", p.name))

    by_kind: dict[str, list[dict[str, Any]]] = {k: [] for k in kinds}
    for db_p in dbs:
        conn = wechat_local._open_ro(db_p)
        try:
            cols = [r[1] for r in conn.execute("PRAGMA table_info(Name2Id)")]
            ncol = "user_name" if "user_name" in cols else ("name" if "name" in cols else "")
            if not ncol:
                continue
            n2id = dict(conn.execute(f"SELECT {ncol}, rowid FROM Name2Id"))
            id2name = {v: k for k, v in n2id.items() if k}
            h2u = {hashlib.md5(u.encode()).hexdigest(): u for u in n2id if u}
            my_id = n2id.get(my_wxid)
            for (tbl,) in conn.execute("SELECT name FROM sqlite_master WHERE type='table' AND name LIKE 'Msg_%'"):
                u = h2u.get(tbl[4:])
                if not u or u == my_wxid:
                    continue
                cmeta = contacts.get(u, {"username": u, "display": u, "remark": "", "nick": "", "alias": "", "kind": wechat_local.kind_of_username(u)})
                k = cmeta["kind"]
                if k not in by_kind:
                    continue
                tcols = {r[1] for r in conn.execute(f"PRAGMA table_info([{tbl}])")}
                has_p = "packed_info_data" in tcols
                sel = f"SELECT local_id, server_id, local_type, real_sender_id, create_time, message_content{', packed_info_data' if has_p else ''} FROM [{tbl}] WHERE (local_type & 65535) = 34 ORDER BY create_time ASC"
                for r in conn.execute(sel):
                    lid, srv_id, ct = int(r[0] or 0), int(r[1] or 0), int(r[4] or 0)
                    key = (u, ct, lid)
                    if key in global_cache or key in existing_cache:
                        continue
                    raw_txt = wechat_local._decompress_maybe(r[5])
                    packed = bytes(r[6]) if (has_p and r[6] is not None) else None
                    if wechat_local._extract_voicetrans_xml(raw_txt) or wechat_local.parse_packed_voicetrans(packed):
                        continue
                    if key not in media_idx:
                        continue
                    is_send = 1 if (my_id is not None and int(r[3] or 0) == my_id) else 0
                    sender_wxid = my_wxid if is_send else (id2name.get(int(r[3] or 0), u) if k == "群聊" else u)
                    sender_name = "我" if is_send else contacts.get(sender_wxid, {}).get("display", sender_wxid)
                    session_metas.setdefault(u, {
                        "session_id": u,
                        "display_name": cmeta["display"],
                        "kind": k,
                        "remark": cmeta["remark"],
                        "nick": cmeta["nick"],
                        "is_pseudonym": False,
                    })
                    by_kind[k].append({
                        "session_id": u,
                        "display_name": cmeta["display"],
                        "kind": k,
                        "local_id": lid,
                        "server_id": srv_id,
                        "create_time": ct,
                        "is_send": is_send,
                        "sender_id": sender_wxid,
                        "sender_name": sender_name,
                        "voice_duration_sec": wechat_local._parse_voice_duration(raw_txt),
                        "media_loc": media_idx[key],
                    })
        finally:
            conn.close()

    for k in kinds:
        todos.extend(by_kind[k])
    if limit > 0:
        todos = todos[:limit]

    total = len(todos)
    summary_counts = {k: len(by_kind[k]) for k in kinds}
    _log(f"待转写未转录语音：{total:,} 条（{summary_counts}）；全程仅上传转写文字，绝不上传音频文件", "info")
    if job is not None:
        job.set_step("scan", "done", f"待转 {total:,} 条", 100.0)
        job.set_step("stt", "running", "0%", 0.0)
        job.update(phase="stt", phase_label="离线 Whisper 语音转文字（不上传音频）", overall_pct=5.0, metrics={"messages_total": total, "messages_scanned": 0})

    if total == 0:
        if job is not None:
            job.set_step("stt", "done", "全部已转写", 100.0)
            job.set_step("upload", "skipped", "无新增", 100.0)
            job.update(overall_pct=100.0, detail="没有需要补转的语音条。")
        return {"ok": True, "transcribed": 0, "non_empty": 0, "uploaded": 0, "total_todo": 0, "counts": summary_counts}

    cp = stt_cache_path()
    cp.parent.mkdir(parents=True, exist_ok=True)
    red_pol = redaction.normalize_policy(cfg.get("redaction"))
    srv_cfg = cfg.get("server") or {}
    enforce_srv = bool(srv_cfg.get("enforce_server_redaction", True))
    client = server_control.ServerClient(cfg) if (push_to_cloud and srv_cfg.get("base_url") and srv_cfg.get("admin_key")) else None
    source_host = platform.node()[:64]

    media_conns: dict[Path, sqlite3.Connection] = {}
    pending_upload: list[dict[str, Any]] = []
    done = 0
    non_empty = 0
    halluc_filtered = 0
    uploaded_rows = 0
    upload_errors: list[str] = []
    last_sample = ""
    cancelled = False
    stt_t0 = time.monotonic()

    def _flush_cloud(reason: str) -> None:
        nonlocal uploaded_rows
        if not pending_upload or client is None:
            pending_upload.clear()
            return
        n_rows = len(pending_upload)
        try:
            res = _upload_transcript_updates(
                client, session_metas, pending_upload, enforce_server_redaction=enforce_srv, source_host=source_host
            )
            upd = int(res.get("updated") or 0) + int(res.get("inserted") or 0)
            uploaded_rows += upd
            _log(f"文字回传成功（{reason}）：提交 {n_rows} 条转写文字 → 更新 {upd} 条（未上传任何音频）", "ok")
        except Exception as exc:
            upload_errors.append(str(exc))
            _log(f"文字回传异常（{reason}，已保留本地缓存可重试）：{exc}", "warn")
        finally:
            pending_upload.clear()

    try:
        with open(cp, "a", encoding="utf-8") as cf:
            for start in range(0, total, max(1, batch_size)):
                if _check_cancel():
                    cancelled = True
                    break
                batch = todos[start : start + max(1, batch_size)]
                with tempfile.TemporaryDirectory(prefix="wx_stt_batch_") as td:
                    td_p = Path(td)
                    decoded: list[tuple[dict[str, Any], Path]] = []
                    empty_items: list[dict[str, Any]] = []
                    for idx, it in enumerate(batch):
                        mp, cnid, svr_id = it["media_loc"]
                        if mp not in media_conns:
                            media_conns[mp] = wechat_local._open_ro(mp)
                        row = media_conns[mp].execute(
                            "SELECT voice_data FROM VoiceInfo WHERE chat_name_id = ? AND create_time = ? AND local_id = ? LIMIT 1",
                            (cnid, it["create_time"], it["local_id"]),
                        ).fetchone()
                        wav_p = _decode_silk_to_wav(bytes(row[0]), td_p, f"v{idx}") if (row and row[0]) else None
                        if wav_p is not None:
                            decoded.append((it, wav_p))
                        else:
                            empty_items.append(it)

                    # Record unreadable/too-short clips as empty so resume skips them cleanly
                    for it in empty_items:
                        cf.write(json.dumps({
                            "session_id": it["session_id"], "create_time": it["create_time"], "local_id": it["local_id"],
                            "server_id": it["server_id"], "text": "", "source": "too_short", "ts": int(time.time()),
                        }, ensure_ascii=False) + "\n")
                        done += 1

                    if decoded:
                        cmd = [st["whisper_cli"], "-m", st["model_path"], "-l", "zh", "-nt", "-np", "-otxt", *[str(w) for _, w in decoded]]
                        subprocess.run(cmd, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL, check=False)
                        for it, wav_p in decoded:
                            txt_f = Path(str(wav_p) + ".txt")
                            raw_t = txt_f.read_text(encoding="utf-8", errors="replace").strip() if txt_f.is_file() else ""
                            clean_t = clean_whisper_text(raw_t)
                            if raw_t and not clean_t:
                                halluc_filtered += 1
                            cf.write(json.dumps({
                                "session_id": it["session_id"], "create_time": it["create_time"], "local_id": it["local_id"],
                                "server_id": it["server_id"], "text": clean_t, "source": "whisper_local", "ts": int(time.time()),
                            }, ensure_ascii=False) + "\n")
                            done += 1
                            if clean_t:
                                non_empty += 1
                                last_sample = f"[{it['kind']}] {it['display_name']}: {clean_t[:48]}"
                                c_vt, hits = redaction.redact_text(clean_t, red_pol)
                                toks = sync_engine.tokenize(c_vt)
                                msg_uid = f"srv:{it['server_id']}" if it["server_id"] else f"loc:{it['local_id']}:{it['create_time']}:{it['is_send']}"
                                pending_upload.append({
                                    "session_id": it["session_id"],
                                    "msg_uid": msg_uid,
                                    "local_id": it["local_id"],
                                    "server_id": it["server_id"],
                                    "create_time": it["create_time"],
                                    "is_send": it["is_send"],
                                    "sender_id": it["sender_id"],
                                    "sender_name": it["sender_name"],
                                    "local_type": 34,
                                    "type_name": "语音消息",
                                    "content": "[语音]",
                                    "voice_transcript": c_vt,
                                    "voice_source": "whisper_local",
                                    "voice_duration_sec": it["voice_duration_sec"],
                                    "tokens": toks,
                                    "redaction_level": str(red_pol["level"]),
                                    "redacted_hits": sum(hits.values()),
                                })
                    cf.flush()

                if len(pending_upload) >= upload_every:
                    _flush_cloud(f"进度 {done:,}/{total:,}")

                elapsed = max(0.05, time.monotonic() - stt_t0)
                rate = done / elapsed
                eta = int(max(0.0, (total - done) / rate)) if rate > 0.05 else None
                pct = min(99.9, (done / max(1, total)) * 100.0)
                det = f"已转写 {done:,}/{total:,}（{pct:.1f}%）· 有效文本 {non_empty:,} · 过滤静音/幻觉 {halluc_filtered:,} · 已回传更新 {uploaded_rows:,} · {rate:.2f} 条/秒"
                if last_sample:
                    det += f" | 最新：{last_sample}"
                if job is not None:
                    job.set_step("stt", "running", f"{pct:.1f}%", pct)
                    job.update(
                        overall_pct=5.0 + pct * 0.9,
                        phase_pct=pct,
                        current_item=batch[-1]["display_name"],
                        detail=det,
                        metrics={
                            "messages_scanned": done,
                            "messages_total": total,
                            "voice_transcripts": non_empty,
                            "updated": uploaded_rows,
                            "rate_msg_per_sec": round(rate, 2),
                            "eta_sec": eta,
                        },
                    )
                if stdout_progress and (done <= batch_size or done % (batch_size * 4) == 0 or done == total):
                    eta_s = f"{eta // 60}m{eta % 60:02d}s" if eta is not None else "-"
                    print(f"[{time.strftime('%H:%M:%S')}] STT {done:,}/{total:,} ({pct:.1f}%) non_empty={non_empty:,} uploaded={uploaded_rows:,} rate={rate:.2f}/s eta={eta_s} | {last_sample}", flush=True)

        if pending_upload and not cancelled:
            _flush_cloud("收尾批次")
        elif pending_upload and cancelled:
            _flush_cloud("停止前保存已转文本")
    finally:
        for mc in media_conns.values():
            try:
                mc.close()
            except Exception:
                pass

    elapsed_all = round(time.monotonic() - t0, 1)
    if job is not None:
        job.set_step("stt", "skipped" if cancelled else "done", f"{done:,}/{total:,}", 100.0 if not cancelled else (done / max(1, total)) * 100.0)
        job.set_step("upload", "done" if push_to_cloud else "skipped", f"更新 {uploaded_rows:,} 条文字", 100.0)
    return {
        "ok": not cancelled and len(upload_errors) == 0,
        "cancelled": cancelled,
        "transcribed": done,
        "non_empty": non_empty,
        "hallucinations_filtered": halluc_filtered,
        "uploaded_text_rows": uploaded_rows,
        "total_todo": total,
        "counts": summary_counts,
        "elapsed_sec": elapsed_all,
        "upload_errors": upload_errors[:10],
        "cache_path": str(cp),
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
                text = clean_whisper_text(txt_file.read_text(encoding="utf-8", errors="replace")) if txt_file.is_file() else ""
                if txt_file.is_file():
                    txt_file.unlink(missing_ok=True)
                rel = str(wp.relative_to(export_dir)).replace("\\", "/")
                cached[rel] = text
                cf.write(json.dumps({"mediaFile": rel, "text": text}, ensure_ascii=False) + "\n")
                done += 1
            cf.flush()

    return {"ok": True, "transcribed": done, "cached_total": len(cached), "cache_path": str(cache_path)}
