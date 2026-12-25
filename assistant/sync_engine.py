"""Incremental sync engine: scope filtering, local redaction, pre-tokenization, dry-run & upload."""

from __future__ import annotations

import hashlib
import io
import json
import mimetypes
import platform
import re
import tarfile
import tempfile
import time
from collections import Counter, defaultdict, deque
from datetime import datetime
from pathlib import Path
from typing import Any

import config
import logger
import qq_local
import redaction
import server_control
import wechat_local

try:
    import jieba  # type: ignore

    _HAS_JIEBA = True
except Exception:
    jieba = None
    _HAS_JIEBA = False

_WORD_SPLIT_RE = re.compile(r"[A-Za-z0-9_]+|[\u4e00-\u9fa5]{2,}")
_HAS_INDEXABLE_RE = re.compile(r"[A-Za-z0-9\u4e00-\u9fa5]{2,}")
_MEDIA_PLACEHOLDERS = frozenset({"[图片]", "[动画表情]", "[语音]", "[视频]", "[通话]", "[表情]", "[文件]"})


def tokenize(text: str) -> str:
    """Pre-tokenize text locally so the small-RAM ECS FTS5 index stays fast and lightweight."""
    if not text or len(text) < 2 or text in _MEDIA_PLACEHOLDERS or not _HAS_INDEXABLE_RE.search(text):
        return ""
    if len(text) <= 4 and text.isdigit():
        return text
    if _HAS_JIEBA and jieba is not None:
        words = [w.strip() for w in jieba.cut_for_search(text) if len(w.strip()) >= 2]
    else:
        words = []
        for m in _WORD_SPLIT_RE.finditer(text):
            tok = m.group(0)
            if len(tok) >= 2:
                words.append(tok)
                # Add bigrams for pure CJK spans when jieba is unavailable
                if "\u4e00" <= tok[0] <= "\u9fa5" and len(tok) > 2:
                    for i in range(len(tok) - 1):
                        words.append(tok[i : i + 2])
    # Deduplicate preserving order, cap length
    seen = set()
    uniq = []
    for w in words:
        lw = w.lower()
        if lw not in seen:
            seen.add(lw)
            uniq.append(lw)
        if len(uniq) >= 120:
            break
    return " ".join(uniq)


def _match_list(patterns: list[str], cmeta: dict[str, str]) -> bool:
    if not patterns:
        return False
    hay = f"{cmeta.get('username','')} {cmeta.get('display','')} {cmeta.get('remark','')} {cmeta.get('nick','')}".lower()
    for p in patterns:
        ps = str(p or "").strip().lower()
        if ps and ps in hay:
            return True
    return False


def filter_sessions(contacts: dict[str, dict[str, str]], dec_dir: Path, cfg: dict[str, Any]) -> set[str]:
    scope = cfg.get("scope") or {}
    inc_priv = bool(scope.get("include_private", True))
    inc_grp = bool(scope.get("include_groups", False))
    inc_off = bool(scope.get("include_official", False))
    inc_sys = bool(scope.get("include_system", False))
    wl = [str(x).strip() for x in (scope.get("whitelist") or []) if str(x).strip()]
    bl = [str(x).strip() for x in (scope.get("blacklist") or []) if str(x).strip()]

    # Discover all usernames present in message_N.db Name2Id as well
    all_c = dict(contacts)
    msg_dir = dec_dir / "message"
    if msg_dir.is_dir():
        for db_p in sorted(msg_dir.glob("message_*.db")):
            if db_p.name.startswith("._"):
                continue
            conn = wechat_local._open_ro(db_p)
            try:
                cols = [r[1] for r in conn.execute("PRAGMA table_info(Name2Id)")]
                col = "user_name" if "user_name" in cols else ("name" if "name" in cols else "")
                if not col:
                    continue
                for (u,) in conn.execute(f"SELECT {col} FROM Name2Id"):
                    us = str(u or "").strip()
                    if us and us not in all_c:
                        all_c[us] = {
                            "username": us,
                            "display": us,
                            "remark": "",
                            "nick": "",
                            "alias": "",
                            "kind": wechat_local.kind_of_username(us),
                        }
            except Exception:
                pass
            finally:
                conn.close()

    allowed: set[str] = set()
    for u, meta in all_c.items():
        k = meta.get("kind", "私聊")
        if k == "私聊" and not inc_priv:
            continue
        if k == "群聊" and not inc_grp:
            continue
        if k == "公众号" and not inc_off:
            continue
        if k == "系统" and not inc_sys:
            continue
        if bl and _match_list(bl, meta):
            continue
        if wl and not _match_list(wl, meta):
            continue
        allowed.add(u)
    return allowed


def _get_pseudonym(st: dict[str, Any], wxid: str, kind: str) -> str:
    pmap = st.setdefault("pseudonyms", {})
    if wxid in pmap:
        return str(pmap[wxid])
    prefix = "G" if kind == "群聊" else "P"
    idx = sum(1 for v in pmap.values() if str(v).startswith(prefix)) + 1
    alias = f"{prefix}{idx:04d}"
    pmap[wxid] = alias
    return alias


def _date_floor_ts(date_str: str) -> int:
    s = (date_str or "").strip()
    if not s:
        return 0
    try:
        return int(datetime.strptime(s, "%Y-%m-%d").timestamp())
    except ValueError:
        return 0


def _fmt_bytes(num: int) -> str:
    n = float(max(0, num))
    for unit in ("B", "KB", "MB", "GB"):
        if n < 1024 or unit == "GB":
            return f"{n:.0f} {unit}" if unit == "B" else f"{n:.1f} {unit}"
        n /= 1024.0
    return f"{n:.1f} GB"


def sync_steps_definition(*, dry_run: bool, use_snapshot: bool, media_enabled: bool) -> list[dict[str, str]]:
    if dry_run:
        return [
            {"key": "prepare", "label": "准备校验"},
            {"key": "snapshot", "label": "只读快照" if use_snapshot else "直接只读"},
            {"key": "index", "label": "统计会话"},
            {"key": "process", "label": "预演脱敏"},
            {"key": "media", "label": "媒体(跳过)"},
            {"key": "save", "label": "保存汇总"},
        ]
    return [
        {"key": "prepare", "label": "准备校验"},
        {"key": "snapshot", "label": "只读快照" if use_snapshot else "直接只读"},
        {"key": "index", "label": "统计与决策"},
        {"key": "process", "label": "脱敏打包/扫描"},
        {"key": "upload", "label": "上传解压入库"},
        {"key": "media", "label": "媒体对象" if media_enabled else "媒体(跳过)"},
        {"key": "save", "label": "清理与汇总"},
    ]


def _write_archive_chunk(
    arch_dir: Path,
    chunk_index: int,
    sessions_seen: dict[str, dict[str, Any]],
    rows: list[dict[str, Any]],
) -> tuple[Path, int, int]:
    """Pack one chunk of sessions + redacted message rows into chunk_XXXX.tar.gz."""
    arch_path = arch_dir / f"chunk_{chunk_index:04d}.tar.gz"
    lines: list[bytes] = []
    for sm in sessions_seen.values():
        obj = {"type": "session", **sm}
        lines.append((json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    for it in rows:
        obj = {"type": "msg", "item": it}
        lines.append((json.dumps(obj, ensure_ascii=False, separators=(",", ":")) + "\n").encode("utf-8"))
    jsonl_bytes = b"".join(lines)
    manifest_bytes = json.dumps(
        {
            "version": 1,
            "chunk_index": chunk_index,
            "sessions": len(sessions_seen),
            "messages": len(rows),
            "raw_bytes": len(jsonl_bytes),
        },
        ensure_ascii=False,
    ).encode("utf-8")
    with tarfile.open(arch_path, mode="w:gz", compresslevel=6) as tf:
        ti_m = tarfile.TarInfo("manifest.json")
        ti_m.size = len(manifest_bytes)
        tf.addfile(ti_m, io.BytesIO(manifest_bytes))
        ti_d = tarfile.TarInfo("messages.jsonl")
        ti_d.size = len(jsonl_bytes)
        tf.addfile(ti_d, io.BytesIO(jsonl_bytes))
    return arch_path, len(jsonl_bytes), arch_path.stat().st_size


def run_sync(
    cfg: dict[str, Any],
    *,
    dry_run: bool = True,
    full_rescan: bool = False,
    max_messages: int = 0,
    job: Any | None = None,
) -> dict[str, Any]:
    """Run standard offline-safe pipeline: snapshot -> index -> extract -> redact -> tokenize -> upload."""
    t0 = time.time()
    local_cfg = cfg.get("local") or {}
    srv_cfg = cfg.get("server") or {}
    scope_cfg = cfg.get("scope") or {}
    use_snapshot = bool(local_cfg.get("snapshot_before_read", True))
    media_cfg = scope_cfg.get("media_sync") or {}
    media_enabled = bool(media_cfg.get("enabled")) and not dry_run

    def _check_cancel() -> None:
        if job is not None:
            job.check_cancelled()

    def _log(msg: str, level: str = "info") -> None:
        if job is not None:
            job.log(msg, level)

    def _step(key: str, status: str, detail: str = "", pct: float | None = None) -> None:
        if job is not None:
            job.set_step(key, status, detail, pct)

    def _upd(**kw: Any) -> None:
        if job is not None:
            job.update(**kw)

    _step("prepare", "running", "检查解密库与配置")
    _upd(phase="preparing", phase_label="准备与校验", overall_pct=1.0, phase_pct=20.0, detail="正在检查本地已解密数据库与服务器配置…")

    sync_sources = str(scope_cfg.get("sync_sources") or "wechat").strip().lower()
    if sync_sources not in ("wechat", "qq", "all"):
        sync_sources = "wechat"
    want_wechat = sync_sources in ("wechat", "all")
    want_qq = sync_sources in ("qq", "all")

    dec_dir = wechat_local.find_decrypted_dir(cfg) if want_wechat else None
    qq_dirs = qq_local.find_qq_decrypted_dirs(cfg) if want_qq else []
    if want_wechat and not dec_dir and not (want_qq and qq_dirs):
        return {"ok": False, "error": "未找到已解密的微信数据库目录（请先在「解密」页配置 decrypted_dir 或执行解密）"}
    if want_qq and not want_wechat and not qq_dirs:
        return {"ok": False, "error": "未找到已解密或导入的 QQ 聊天记录（请先在「解密」页执行 QQ 解密或导入 QQ JSON）"}

    st = config.load_state()
    cursors = {} if full_rescan else dict(st.get("cursors") or {})
    red_pol = redaction.normalize_policy(cfg.get("redaction"))
    use_pseudo = bool(red_pol.get("enabled") and red_pol.get("pseudonymize_contacts"))
    include_vt = bool(scope_cfg.get("include_voice_transcripts", True))
    date_floor = _date_floor_ts(str(scope_cfg.get("date_from") or ""))
    batch_size = max(50, min(int(srv_cfg.get("batch_size") or 300), 500))
    throttle_sec = max(0.0, int(srv_cfg.get("throttle_ms") or 0) / 1000.0)
    enforce_srv = bool(srv_cfg.get("enforce_server_redaction", True))
    configured_mode = str(srv_cfg.get("sync_mode") or "auto").strip().lower()
    if configured_mode not in ("auto", "archive", "stream"):
        configured_mode = "auto"
    archive_threshold = max(100, int(srv_cfg.get("archive_threshold") or 2000))
    archive_chunk_cap = max(1000, min(int(srv_cfg.get("archive_chunk_messages") or 25000), 40000))
    source_host = platform.node()[:64]

    client = None if dry_run else server_control.ServerClient(cfg)
    if not dry_run:
        mode_lbl = "全量重扫校验" if full_rescan else "增量同步"
        _log(f"模式：{mode_lbl} · 批大小 {batch_size} · 节流 {int(throttle_sec * 1000)}ms · 脱敏：{redaction.policy_summary(red_pol)}")
    else:
        _log(f"模式：脱敏预演 (Dry-Run，不上传任何数据) · 脱敏：{redaction.policy_summary(red_pol)}")
    if not _HAS_JIEBA:
        _log("未检测到 jieba，已自动启用纯标准库二元分词", "warn")
    prep_label = (f"微信({dec_dir.name})" if dec_dir else "") + (" + " if (dec_dir and qq_dirs) else "") + (f"QQ({len(qq_dirs)}账号)" if qq_dirs else "")
    _step("prepare", "done", f"解密库就绪 ({prep_label})", 100.0)
    _check_cancel()

    snap_ctx = None
    read_dir = dec_dir
    snap_t0 = time.monotonic()
    timing_ms: dict[str, int] = {"snapshot_ms": 0, "index_ms": 0, "scan_redact_ms": 0, "tokenize_ms": 0, "pack_ms": 0, "upload_ms": 0}
    if use_snapshot and dec_dir is not None:
        _step("snapshot", "running", "复制只读快照…", 0.0)
        _upd(phase="snapshot", phase_label="创建只读快照", overall_pct=2.0, phase_pct=0.0, detail="正在复制本地已解密数据库到临时只读快照（不触碰运行中的微信）…")
        _log("开始复制只读快照（反封号隔离读取）…")
        last_snap_ui = 0.0

        def _snap_cb(info: dict[str, Any]) -> None:
            nonlocal last_snap_ui
            now_m = time.monotonic()
            bt = max(1, int(info["bytes_total"]))
            bd = int(info["bytes_done"])
            pct = min(100.0, (bd / bt) * 100.0)
            if pct < 100.0 and (now_m - last_snap_ui) < 0.12:
                return
            last_snap_ui = now_m
            _step("snapshot", "running", f"{info['files_done']}/{info['files_total']} 个文件", pct)
            _upd(
                overall_pct=2.0 + (pct * 0.08),
                phase_pct=pct,
                current_item=str(info["file"]),
                detail=f"正在复制 {info['file']} · {_fmt_bytes(bd)} / {_fmt_bytes(bt)}（{pct:.0f}%）",
                metrics={
                    "files_done": int(info["files_done"]),
                    "files_total": int(info["files_total"]),
                    "bytes_done": bd,
                    "bytes_total": int(info["bytes_total"]),
                },
            )

        try:
            read_dir, snap_ctx = wechat_local.snapshot_db_dir(
                dec_dir,
                progress_cb=_snap_cb if job is not None else None,
                cancel_event=job.cancel_event if job is not None else None,
            )
        except InterruptedError:
            return {"ok": False, "cancelled": True, "detail": "在创建只读快照阶段已安全停止。"}
        _step("snapshot", "done", "只读快照已完成", 100.0)
        _log("只读快照创建完成", "ok")
        timing_ms["snapshot_ms"] = int((time.monotonic() - snap_t0) * 1000)
    else:
        _step("snapshot", "skipped", "已禁用快照", 100.0)
        _upd(overall_pct=10.0)

    total_scanned = 0
    total_inserted = 0
    total_updated = 0
    total_skipped = 0
    total_vt = 0
    dropped_sensitive = 0
    sensitive_count = 0
    sensitive_by_tag: Counter[str] = Counter()
    ctx_win: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=3))
    cloud_mode = str(red_pol.get("cloud_sync_mode") or ("redact" if red_pol.get("enabled") else "allow"))
    auto_tag = bool(red_pol.get("auto_tag", True))
    want_redact_cloud = (cloud_mode == "redact" and bool(red_pol.get("enabled")))
    batches_sent = 0
    batches_failed = 0
    red_hit_totals: Counter[str] = Counter()
    samples: list[dict[str, str]] = []
    session_counts: Counter[str] = Counter()
    session_max_ts: dict[str, int] = dict(cursors)
    buffers: dict[str, list[dict[str, Any]]] = defaultdict(list)
    session_metas: dict[str, dict[str, Any]] = {}
    errors: list[str] = []
    cancelled_mid_run = False
    total_expected = 0
    scan_t0 = time.monotonic()
    idx_t0 = time.monotonic()
    last_ui_push = 0.0
    cur_db_label = ""
    logger.log_event("info", "sync", f"sync started dry_run={dry_run} source={sync_sources} cloud_mode={cloud_mode} local_mode={red_pol.get('local_storage_mode')}")
    cur_session_label = ""
    db_index_now = 0
    db_total_now = 0

    def _emit_scan_progress(force: bool = False, extra_detail: str = "") -> None:
        nonlocal last_ui_push
        if job is None:
            return
        now_m = time.monotonic()
        if not force and (now_m - last_ui_push) < 0.14:
            return
        last_ui_push = now_m
        elapsed_scan = max(0.05, now_m - scan_t0)
        rate = total_scanned / elapsed_scan
        denom = max(1, total_expected) if total_expected > 0 else max(1, total_scanned)
        phase_pct = min(99.9, (total_scanned / denom) * 100.0) if total_expected > 0 else 0.0
        if max_messages > 0:
            cap = min(max_messages, total_expected) if total_expected > 0 else max_messages
            phase_pct = min(100.0, (total_scanned / max(1, cap)) * 100.0)
        span_end = 92.0 if media_enabled else 98.0
        overall_pct = 15.0 + (phase_pct / 100.0) * (span_end - 15.0)
        rem_total = (min(max_messages, total_expected) if (max_messages > 0 and total_expected > 0) else total_expected)
        eta_sec = int(max(0.0, (rem_total - total_scanned) / rate)) if (rem_total > total_scanned and rate > 1.0) else None
        action_txt = "预演脱敏" if dry_run else "扫描脱敏与批量上传"
        item_txt = f"{cur_db_label}" + (f" · {cur_session_label}" if cur_session_label else "")
        det = extra_detail or (
            f"已处理 {total_scanned:,} / {rem_total:,} 条"
            + ("" if dry_run else f" · 写入 {total_inserted:,} / 更新 {total_updated:,} / 跳过 {total_skipped:,}")
            + f" · 脱敏命中 {sum(red_hit_totals.values()):,} 处"
        )
        _step("process", "running", f"{phase_pct:.0f}%", phase_pct)
        _upd(
            phase="scanning",
            phase_label=action_txt,
            overall_pct=overall_pct,
            phase_pct=phase_pct,
            indeterminate=(rem_total == 0 and total_scanned > 0),
            current_item=item_txt,
            detail=det,
            metrics={
                "dbs_done": max(0, db_index_now - 1),
                "dbs_total": db_total_now,
                "sessions_done": len(session_counts),
                "messages_scanned": total_scanned,
                "messages_total": rem_total,
                "batches_sent": batches_sent,
                "batches_failed": batches_failed,
                "inserted": total_inserted,
                "updated": total_updated,
                "skipped": total_skipped,
                "voice_transcripts": total_vt,
                "redaction_hits_total": sum(red_hit_totals.values()),
                "redaction_hits": dict(red_hit_totals),
                "rate_msg_per_sec": round(rate, 1),
                "eta_sec": eta_sec,
            },
        )

    def _flush(sid_key: str) -> None:
        nonlocal total_inserted, total_updated, total_skipped, batches_sent, batches_failed
        buf = buffers.get(sid_key)
        if not buf or dry_run or client is None:
            if buf:
                buf.clear()
            return
        n_items = len(buf)
        sess_name = str(session_metas[sid_key].get("display_name") or sid_key)
        bt0 = time.monotonic()
        try:
            res = client.upload_batch(session_metas[sid_key], buf, enforce_srv, source_host)
            ins = int(res.get("inserted") or 0)
            upd = int(res.get("updated") or 0)
            skp = int(res.get("skipped") or 0)
            total_inserted += ins
            total_updated += upd
            total_skipped += skp
            batches_sent += 1
            b_ms = int((time.monotonic() - bt0) * 1000)
            if batches_sent <= 5 or batches_sent % 10 == 0 or b_ms >= 2500:
                lvl = "warn" if b_ms >= 2500 else "info"
                _log(f"批次 #{batches_sent} · {sess_name}（{n_items} 条）→ 写入 {ins} / 更新 {upd} / 跳过 {skp}（{b_ms} ms）", lvl)
        except Exception as exc:
            batches_failed += 1
            err_s = f"{sess_name}({sid_key}): {exc}"
            errors.append(err_s)
            _log(f"批次推送失败：{err_s}", "err")
            logger.log_event("error", "sync", f"upload_batch failed: {err_s}")
        finally:
            timing_ms["upload_ms"] += int((time.monotonic() - bt0) * 1000)
            buf.clear()
        _emit_scan_progress(force=False)
        if throttle_sec > 0:
            if job is not None:
                job.cancel_event.wait(throttle_sec)
            else:
                time.sleep(throttle_sec)

    try:
        _step("index", "running", "加载联系人与语音缓存", 10.0)
        _upd(phase="indexing", phase_label="统计会话与待同步消息", overall_pct=10.5, phase_pct=10.0, detail="正在加载联系人、白/黑名单与 Whisper 缓存…")
        exp_home = Path(str(local_cfg.get("export_home") or "")).expanduser()
        whisper_map = wechat_local.load_whisper_cache(exp_home) if include_vt else {}
        if include_vt and whisper_map:
            _log(f"已加载本地 Whisper 缓存：{len(whisper_map):,} 条语音转写")
        my_wxid = wechat_local.detect_my_wxid(read_dir, account_name=dec_dir.name) if (read_dir is not None and dec_dir is not None) else ""
        contacts = wechat_local.load_contacts(read_dir) if read_dir is not None else {}
        allowed = filter_sessions(contacts, read_dir, cfg) if read_dir is not None else set()
        if read_dir is not None:
            _log(f"当前微信账号：{my_wxid} · 联系人 {len(contacts):,} 个 · 符合范围规则会话上限 {len(allowed):,} 个")
            if my_wxid.startswith("wx_sync_snap_"):
                _log("警告：未能识别本机微信账号 wxid，收发方向标记可能异常！", "warn")
        if qq_dirs:
            _log(f"已纳入 QQ 解密目录：{len(qq_dirs)} 个账号")

        def _idx_cb(info: dict[str, Any]) -> None:
            tot_db = max(1, int(info["dbs_total"]))
            done_db = int(info["dbs_done"])
            pct = 15.0 + (done_db / tot_db) * 85.0
            _step("index", "running", f"{done_db}/{tot_db} 分片", pct)
            _upd(
                overall_pct=10.0 + (pct / 100.0) * 5.0,
                phase_pct=pct,
                current_item=str(info["db_name"]),
                detail=f"正在统计 {info['db_name']}（{done_db}/{tot_db}）· 累计待处理 {int(info['total_messages']):,} 条 / {int(info['matched_sessions']):,} 个会话",
                metrics={
                    "dbs_done": done_db,
                    "dbs_total": tot_db,
                    "sessions_matched": int(info["matched_sessions"]),
                    "messages_total": int(info["total_messages"]),
                },
            )

        try:
            plan = (
                wechat_local.count_messages_plan(
                    read_dir,
                    my_wxid,
                    contacts,
                    allowed_sessions=allowed,
                    cursors=cursors,
                    date_from_ts=date_floor,
                    progress_cb=_idx_cb if job is not None else None,
                    cancel_event=job.cancel_event if job is not None else None,
                )
                if read_dir is not None
                else {"dbs": [], "total_messages": 0, "matched_sessions": 0}
            )
            if qq_dirs:
                qq_msgs_est = 0
                qq_sess_est = 0
                for qd in qq_dirs:
                    idx_p = qd / "index.json"
                    if idx_p.is_file():
                        try:
                            qobj = json.loads(idx_p.read_text(encoding="utf-8"))
                            qq_msgs_est += int(qobj.get("messages") or 0)
                            qq_sess_est += int(qobj.get("sessions") or 0)
                        except Exception:
                            pass
                plan["total_messages"] = int(plan["total_messages"]) + qq_msgs_est
                plan["matched_sessions"] = int(plan["matched_sessions"]) + qq_sess_est
        except InterruptedError:
            return {"ok": False, "cancelled": True, "detail": "在统计会话阶段已安全停止。"}

        def _iter_all(db_cb_fn: Any):
            if read_dir is not None:
                yield from wechat_local.iter_messages(
                    read_dir,
                    my_wxid,
                    contacts,
                    allowed_sessions=allowed,
                    cursors=cursors,
                    date_from_ts=date_floor,
                    include_vt=include_vt,
                    whisper_map=whisper_map,
                    db_cb=db_cb_fn,
                )
            if qq_dirs:
                inc_priv_qq = bool(scope_cfg.get("include_private", True))
                inc_grp_qq = bool(scope_cfg.get("include_groups", True))
                for qmeta, qmsg in qq_local.iter_qq_messages(cfg, cursors=cursors, date_from_ts=date_floor, include_vt=include_vt):
                    qkind = str(qmeta.get("kind") or "私聊")
                    if (qkind == "群聊" and not inc_grp_qq) or (qkind != "群聊" and not inc_priv_qq):
                        continue
                    yield qmeta, qmsg

        timing_ms["index_ms"] = int((time.monotonic() - idx_t0) * 1000)
        total_expected = int(plan["total_messages"])
        db_total_now = len(plan["dbs"])
        matched_sessions_est = int(plan["matched_sessions"])
        rem_cap = min(max_messages, total_expected) if (max_messages > 0 and total_expected > 0) else total_expected
        if dry_run:
            chosen_mode = "preview"
        elif configured_mode == "archive":
            chosen_mode = "archive"
        elif configured_mode == "stream":
            chosen_mode = "stream"
        else:
            # Multi-session deltas (e.g. 1,425 msgs across 1,291 sessions) collapse 1,291 round-trips into 1 archive upload
            chosen_mode = "archive" if (rem_cap >= archive_threshold or matched_sessions_est >= 10) else "stream"

        est_chunks = max(1, (rem_cap + archive_chunk_cap - 1) // archive_chunk_cap) if chosen_mode == "archive" else 0
        decision_msg = (
            f"预览模式：共 {rem_cap:,} 条待预演（不上传）"
            if dry_run
            else (
                f"自动决策：待同步 {rem_cap:,} 条 / {matched_sessions_est:,} 会话（策略={configured_mode}，阈值={archive_threshold:,}）→ 选用【分卷压缩打包模式】，预计 {est_chunks} 个 .tar.gz 压缩包（避免逐会话 HTTP 往返）"
                if chosen_mode == "archive"
                else f"自动决策：待同步 {rem_cap:,} 条 / {matched_sessions_est:,} 会话（策略={configured_mode}，阈值={archive_threshold:,}）→ 选用【轻量流式直传模式】，零打包开销"
            )
        )
        _step("index", "done", f"{plan['matched_sessions']}会话 · {'压缩打包' if chosen_mode == 'archive' else ('流式' if chosen_mode == 'stream' else '预演')}", 100.0)
        _log(f"统计完成：{db_total_now} 个分片 · {plan['matched_sessions']:,} 个会话 · 共 {total_expected:,} 条消息", "ok")
        _log(decision_msg, "info")

        if chosen_mode == "archive" and client is not None:
            # ── Two-phase bulk archive mode: pack locally -> upload chunks -> server unpacks in 1 tx/chunk ──
            arch_ctx = tempfile.TemporaryDirectory(prefix="wx_sync_arch_")
            arch_dir = Path(arch_ctx.name)
            arch_chunks: list[dict[str, Any]] = []
            chunk_rows: list[dict[str, Any]] = []
            chunk_sessions: dict[str, dict[str, Any]] = {}
            raw_bytes_total = 0
            gz_bytes_total = 0
            chunk_seq = 0

            def _seal_chunk() -> None:
                nonlocal chunk_seq, raw_bytes_total, gz_bytes_total
                if not chunk_rows:
                    return
                chunk_seq += 1
                pk0 = time.monotonic()
                ap, r_sz, g_sz = _write_archive_chunk(arch_dir, chunk_seq, chunk_sessions, chunk_rows)
                timing_ms["pack_ms"] += int((time.monotonic() - pk0) * 1000)
                raw_bytes_total += r_sz
                gz_bytes_total += g_sz
                arch_chunks.append({"path": ap, "index": chunk_seq, "msgs": len(chunk_rows), "raw": r_sz, "gz": g_sz})
                ratio = (1.0 - (g_sz / max(1, r_sz))) * 100.0
                _log(f"打包完成 chunk_{chunk_seq:04d}.tar.gz：{len(chunk_rows):,} 条 · {_fmt_bytes(r_sz)} → {_fmt_bytes(g_sz)}（省 {ratio:.1f}%）", "info")
                chunk_rows.clear()
                chunk_sessions.clear()

            try:
                _step("process", "running", "压缩打包 0%", 0.0)
                _step("upload", "pending", f"待上传约 {est_chunks} 包", 0.0)
                scan_t0 = time.monotonic()
                _upd(
                    phase="packing",
                    phase_label="脱敏并分卷压缩打包",
                    overall_pct=15.0,
                    phase_pct=0.0,
                    detail=decision_msg,
                    metrics={
                        "chosen_mode": "archive",
                        "dbs_done": 0,
                        "dbs_total": db_total_now,
                        "sessions_matched": int(plan["matched_sessions"]),
                        "messages_total": rem_cap,
                        "chunks_total": est_chunks,
                        "chunks_done": 0,
                        "raw_bytes": 0,
                        "archive_bytes": 0,
                    },
                )

                def _db_cb_arch(idx: int, tot: int, name: str) -> None:
                    nonlocal cur_db_label, db_index_now, db_total_now
                    db_index_now = idx
                    db_total_now = tot
                    cur_db_label = f"{name} ({idx}/{tot})"
                    _log(f"正在脱敏打包分片 {name} ({idx}/{tot})")

                for cmeta, msg in _iter_all(_db_cb_arch if job is not None else None):
                    if job is not None and job.is_cancelled:
                        cancelled_mid_run = True
                        break
                    raw_wxid = str(cmeta["username"])
                    kind = str(cmeta.get("kind") or "私聊")
                    if use_pseudo:
                        base_ps = _get_pseudonym(st, raw_wxid, kind)
                        pub_sid = f"qq:{base_ps}" if raw_wxid.startswith("qq:") else base_ps
                        pub_disp = f"[QQ] {base_ps}" if raw_wxid.startswith("qq:") else base_ps
                        pub_remark = ""
                        pub_nick = ""
                        sender_name = "我" if msg["is_send"] else (pub_sid if kind != "群聊" else _get_pseudonym(st, msg["sender_id"], "私聊"))
                        sender_id = "me" if msg["is_send"] else sender_name
                    else:
                        pub_sid = raw_wxid
                        pub_disp = str(cmeta.get("display") or raw_wxid)
                        pub_remark = str(cmeta.get("remark") or "")
                        pub_nick = str(cmeta.get("nick") or "")
                        sender_name = str(msg["sender_name"])
                        sender_id = str(msg["sender_id"])
                    cur_session_label = pub_disp

                    rt0 = time.monotonic()
                    orig_content = msg["content"]
                    orig_vt = msg["voice_transcript"]
                    prev_list = list(ctx_win[raw_wxid])
                    if auto_tag or want_redact_cloud or cloud_mode == "drop":
                        dc = redaction.detect_sensitive(orig_content, prev_list, red_pol, apply_redact=want_redact_cloud)
                        dv = redaction.detect_sensitive(orig_vt, prev_list, red_pol, apply_redact=want_redact_cloud) if orig_vt else {"tags": [], "hits": {}, "text": ""}
                        msg_tags = sorted(set(dc["tags"]) | set(dv["tags"]))
                        clean_c = dc["text"] if want_redact_cloud else orig_content
                        clean_vt = dv["text"] if want_redact_cloud else orig_vt
                        h1, h2 = dc["hits"], dv["hits"]
                    else:
                        msg_tags = []
                        clean_c, clean_vt, h1, h2 = orig_content, orig_vt, {}, {}
                    if orig_content and orig_content not in _MEDIA_PLACEHOLDERS:
                        ctx_win[raw_wxid].append(orig_content[:120])
                    timing_ms["scan_redact_ms"] += int((time.monotonic() - rt0) * 1000)

                    if msg_tags:
                        sensitive_count += 1
                        for tg in msg_tags:
                            sensitive_by_tag[tg] += 1
                    hits_sum = sum(h1.values()) + sum(h2.values())
                    for d in (h1, h2):
                        red_hit_totals.update(d)

                    total_scanned += 1
                    if int(msg["create_time"]) > int(session_max_ts.get(raw_wxid, 0)):
                        session_max_ts[raw_wxid] = int(msg["create_time"])
                    if cloud_mode == "drop" and msg_tags:
                        dropped_sensitive += 1
                        continue

                    if pub_sid not in chunk_sessions:
                        meta_obj = {
                            "session_id": pub_sid,
                            "display_name": pub_disp,
                            "kind": kind,
                            "remark": pub_remark,
                            "nick": pub_nick,
                            "is_pseudonym": use_pseudo,
                        }
                        chunk_sessions[pub_sid] = meta_obj
                        session_metas.setdefault(pub_sid, meta_obj)

                    if want_redact_cloud and hits_sum > 0 and len(samples) < 12:
                        samples.append({
                            "session": pub_disp,
                            "tags": msg_tags,
                            "before": (orig_content if orig_content != "[语音]" else orig_vt)[:120],
                            "after": (clean_c if orig_content != "[语音]" else clean_vt)[:120],
                        })
                    if clean_vt:
                        total_vt += 1
                    tk0 = time.monotonic()
                    toks = tokenize(f"{clean_c} {clean_vt}".strip()) if (clean_c not in _MEDIA_PLACEHOLDERS) or clean_vt else ""
                    timing_ms["tokenize_ms"] += int((time.monotonic() - tk0) * 1000)
                    chunk_rows.append({
                        "session_id": pub_sid,
                        "msg_uid": msg["msg_uid"],
                        "local_id": msg["local_id"],
                        "server_id": msg["server_id"],
                        "create_time": msg["create_time"],
                        "is_send": msg["is_send"],
                        "sender_id": sender_id,
                        "sender_name": sender_name,
                        "local_type": msg["local_type"],
                        "type_name": msg["type_name"],
                        "content": clean_c,
                        "voice_transcript": clean_vt,
                        "voice_source": msg["voice_source"],
                        "voice_duration_sec": msg["voice_duration_sec"],
                        "tokens": toks,
                        "redaction_level": str(red_pol["level"]),
                        "redacted_hits": hits_sum if want_redact_cloud else 0,
                        "sensitivity_tags": ",".join(msg_tags),
                    })
                    session_counts[pub_disp] += 1

                    if len(chunk_rows) >= archive_chunk_cap:
                        _seal_chunk()
                    if total_scanned % 400 == 0 and job is not None:
                        elapsed_p = max(0.05, time.monotonic() - scan_t0)
                        rate_p = total_scanned / elapsed_p
                        ppct = min(99.9, (total_scanned / max(1, rem_cap)) * 100.0) if rem_cap > 0 else 0.0
                        _step("process", "running", f"{ppct:.0f}% · {chunk_seq} 包", ppct)
                        _upd(
                            overall_pct=15.0 + ppct * 0.37,
                            phase_pct=ppct,
                            current_item=f"{cur_db_label} · {cur_session_label}",
                            detail=f"正在脱敏打包 {total_scanned:,} / {rem_cap:,} 条 · 已封装 {chunk_seq} 包（{_fmt_bytes(raw_bytes_total)} → {_fmt_bytes(gz_bytes_total)}）",
                            metrics={
                                "chosen_mode": "archive",
                                "messages_scanned": total_scanned,
                                "messages_total": rem_cap,
                                "voice_transcripts": total_vt,
                                "redaction_hits_total": sum(red_hit_totals.values()),
                                "redaction_hits": dict(red_hit_totals),
                                "rate_msg_per_sec": round(rate_p, 1),
                                "chunks_done": chunk_seq,
                                "raw_bytes": raw_bytes_total,
                                "archive_bytes": gz_bytes_total,
                            },
                        )
                    if max_messages > 0 and total_scanned >= max_messages:
                        break

                if not cancelled_mid_run:
                    _seal_chunk()
                    ratio_all = (1.0 - (gz_bytes_total / max(1, raw_bytes_total))) * 100.0 if raw_bytes_total else 0.0
                    _step("process", "done", f"{len(arch_chunks)} 包 · 省 {ratio_all:.0f}%", 100.0)
                    _log(f"全部分卷打包完成：{len(arch_chunks)} 个压缩包 · {_fmt_bytes(raw_bytes_total)} → {_fmt_bytes(gz_bytes_total)}（节省 {ratio_all:.1f}% 流量）", "ok")

                    # Stage B: Upload chunks & server unpacks each in 1 SQLite transaction
                    total_chunks = len(arch_chunks)
                    span_start = 52.0
                    span_end = 92.0 if media_enabled else 98.0
                    up_t0 = time.monotonic()
                    up_bytes_done = 0
                    msgs_uploaded_so_far = 0
                    _step("upload", "running", f"0/{total_chunks} 包", 0.0)
                    for cinfo in arch_chunks:
                        if job is not None and job.is_cancelled:
                            cancelled_mid_run = True
                            break
                        c_idx = int(cinfo["index"])
                        c_path = Path(cinfo["path"])
                        c_gz = int(cinfo["gz"])
                        c_msgs = int(cinfo["msgs"])
                        _upd(
                            phase="uploading",
                            phase_label="上传压缩包并服务端解压入库",
                            current_item=c_path.name,
                            detail=f"正在上传 {c_path.name}（{c_idx}/{total_chunks}，{_fmt_bytes(c_gz)}，含 {c_msgs:,} 条）…",
                            metrics={"chunks_total": total_chunks, "chunks_done": c_idx - 1, "raw_bytes": raw_bytes_total, "archive_bytes": gz_bytes_total},
                        )

                        last_up_ui = 0.0

                        def _up_cb(sent_b: int, tot_b: int, _ci: int = c_idx, _base: int = up_bytes_done, _name: str = c_path.name) -> None:
                            nonlocal last_up_ui
                            now_m = time.monotonic()
                            if sent_b < tot_b and (now_m - last_up_ui) < 0.12:
                                return
                            last_up_ui = now_m
                            cur_total_b = _base + sent_b
                            p_pct = min(99.5, (cur_total_b / max(1, gz_bytes_total)) * 100.0)
                            ov_pct = span_start + (p_pct / 100.0) * (span_end - span_start)
                            spd_mb = (cur_total_b / max(0.05, now_m - up_t0)) / (1024 * 1024)
                            _step("upload", "running", f"{_ci}/{total_chunks} 包", p_pct)
                            _upd(
                                overall_pct=ov_pct,
                                phase_pct=p_pct,
                                current_item=f"{_name} ({_ci}/{total_chunks})",
                                detail=(
                                    f"正在上传 {_name} · {_fmt_bytes(sent_b)} / {_fmt_bytes(tot_b)}（{spd_mb:.2f} MB/s）"
                                    if sent_b < tot_b
                                    else f"上传完成，服务器正在解压并单事务整理入库 {_name}…"
                                ),
                            )

                        res_c = None
                        last_exc: Exception | None = None
                        ct0 = time.monotonic()
                        for attempt in range(2):
                            try:
                                res_c = client.upload_archive(
                                    c_path,
                                    enforce_server_redaction=enforce_srv,
                                    source_host=source_host,
                                    progress_cb=_up_cb if job is not None else None,
                                )
                                break
                            except Exception as exc:
                                last_exc = exc
                                if attempt == 0:
                                    _log(f"{c_path.name} 上传波动，1.5s 后重试一次：{exc}", "warn")
                                    time.sleep(1.5)
                        if res_c is None:
                            batches_failed += 1
                            err_s = f"{c_path.name}: {last_exc}"
                            errors.append(err_s)
                            _log(f"压缩包入库失败：{err_s}", "err")
                            logger.log_event("error", "sync", f"upload_archive failed: {err_s}")
                        else:
                            ins = int(res_c.get("inserted") or 0)
                            upd = int(res_c.get("updated") or 0)
                            skp = int(res_c.get("skipped") or 0)
                            total_inserted += ins
                            total_updated += upd
                            total_skipped += skp
                            batches_sent += 1
                            msgs_uploaded_so_far += c_msgs
                            up_bytes_done += c_gz
                            tot_ms = int((time.monotonic() - ct0) * 1000)
                            timing_ms["upload_ms"] += tot_ms
                            elapsed_up = max(0.05, time.monotonic() - up_t0)
                            rate_msg = msgs_uploaded_so_far / elapsed_up
                            eta_up = int(max(0.0, (total_scanned - msgs_uploaded_so_far) / rate_msg)) if (total_scanned > msgs_uploaded_so_far and rate_msg > 1) else 0
                            _log(
                                f"已入库 {c_path.name}（{c_idx}/{total_chunks}）→ 写入 {ins:,} / 更新 {upd:,} / 跳过 {skp:,} · "
                                f"解压 {res_c.get('unpack_ms', 0)}ms + 入库 {res_c.get('db_ms', 0)}ms（总 {tot_ms}ms）",
                                "ok",
                            )
                            pct_now = (c_idx / max(1, total_chunks)) * 100.0
                            _step("upload", "running", f"{c_idx}/{total_chunks} 包", pct_now)
                            _upd(
                                overall_pct=span_start + (pct_now / 100.0) * (span_end - span_start),
                                phase_pct=pct_now,
                                detail=f"已完成 {c_idx}/{total_chunks} 包 · 累计写入 {total_inserted:,} / 更新 {total_updated:,} / 跳过 {total_skipped:,} 条",
                                metrics={
                                    "chunks_done": c_idx,
                                    "chunks_total": total_chunks,
                                    "inserted": total_inserted,
                                    "updated": total_updated,
                                    "skipped": total_skipped,
                                    "batches_sent": batches_sent,
                                    "batches_failed": batches_failed,
                                    "rate_msg_per_sec": round(rate_msg, 1),
                                    "eta_sec": eta_up,
                                    "raw_bytes": raw_bytes_total,
                                    "archive_bytes": gz_bytes_total,
                                },
                            )
                    if cancelled_mid_run:
                        _step("upload", "skipped", f"已上传 {batches_sent}/{total_chunks} 包")
                    else:
                        _step("upload", "done" if not errors else "error", f"{batches_sent}/{total_chunks} 包完成", 100.0)
                else:
                    _step("process", "skipped", f"已扫描 {total_scanned:,} 条后停止")
                    _step("upload", "skipped", "未开始")
            finally:
                arch_ctx.cleanup()
        else:
            # ── Lightweight streaming batch mode (small incremental delta or dry-run) ──
            _step("process", "running", "0%", 0.0)
            if not dry_run:
                _step("upload", "skipped", "流式直传模式", 100.0)
            scan_t0 = time.monotonic()
            _upd(
                phase="scanning",
                phase_label="预演脱敏" if dry_run else "流式扫描脱敏与批量上传",
                overall_pct=15.0,
                phase_pct=0.0,
                detail=decision_msg,
                metrics={
                    "chosen_mode": chosen_mode,
                    "dbs_done": 0,
                    "dbs_total": db_total_now,
                    "sessions_matched": int(plan["matched_sessions"]),
                    "messages_total": rem_cap,
                },
            )

            def _db_cb(idx: int, tot: int, name: str) -> None:
                nonlocal cur_db_label, db_index_now, db_total_now
                db_index_now = idx
                db_total_now = tot
                cur_db_label = f"{name} ({idx}/{tot})"
                _log(f"正在处理消息分片 {name} ({idx}/{tot})")
                _emit_scan_progress(force=True)

            for cmeta, msg in _iter_all(_db_cb if job is not None else None):
                if job is not None and job.is_cancelled:
                    cancelled_mid_run = True
                    break

                raw_wxid = str(cmeta["username"])
                kind = str(cmeta.get("kind") or "私聊")
                if use_pseudo:
                    base_ps = _get_pseudonym(st, raw_wxid, kind)
                    pub_sid = f"qq:{base_ps}" if raw_wxid.startswith("qq:") else base_ps
                    pub_disp = f"[QQ] {base_ps}" if raw_wxid.startswith("qq:") else base_ps
                    pub_remark = ""
                    pub_nick = ""
                    sender_name = "我" if msg["is_send"] else (pub_sid if kind != "群聊" else _get_pseudonym(st, msg["sender_id"], "私聊"))
                    sender_id = "me" if msg["is_send"] else sender_name
                else:
                    pub_sid = raw_wxid
                    pub_disp = str(cmeta.get("display") or raw_wxid)
                    pub_remark = str(cmeta.get("remark") or "")
                    pub_nick = str(cmeta.get("nick") or "")
                    sender_name = str(msg["sender_name"])
                    sender_id = str(msg["sender_id"])
                cur_session_label = pub_disp

                rt0 = time.monotonic()
                orig_content = msg["content"]
                orig_vt = msg["voice_transcript"]
                prev_list = list(ctx_win[raw_wxid])
                if auto_tag or want_redact_cloud or cloud_mode == "drop":
                    dc = redaction.detect_sensitive(orig_content, prev_list, red_pol, apply_redact=want_redact_cloud)
                    dv = redaction.detect_sensitive(orig_vt, prev_list, red_pol, apply_redact=want_redact_cloud) if orig_vt else {"tags": [], "hits": {}, "text": ""}
                    msg_tags = sorted(set(dc["tags"]) | set(dv["tags"]))
                    clean_c = dc["text"] if want_redact_cloud else orig_content
                    clean_vt = dv["text"] if want_redact_cloud else orig_vt
                    h1, h2 = dc["hits"], dv["hits"]
                else:
                    msg_tags = []
                    clean_c, clean_vt, h1, h2 = orig_content, orig_vt, {}, {}
                if orig_content and orig_content not in _MEDIA_PLACEHOLDERS:
                    ctx_win[raw_wxid].append(orig_content[:120])
                timing_ms["scan_redact_ms"] += int((time.monotonic() - rt0) * 1000)

                if msg_tags:
                    sensitive_count += 1
                    for tg in msg_tags:
                        sensitive_by_tag[tg] += 1
                hits_sum = sum(h1.values()) + sum(h2.values())
                for d in (h1, h2):
                    red_hit_totals.update(d)

                total_scanned += 1
                if int(msg["create_time"]) > int(session_max_ts.get(raw_wxid, 0)):
                    session_max_ts[raw_wxid] = int(msg["create_time"])
                if cloud_mode == "drop" and msg_tags:
                    dropped_sensitive += 1
                    continue

                if pub_sid not in session_metas:
                    session_metas[pub_sid] = {
                        "session_id": pub_sid,
                        "display_name": pub_disp,
                        "kind": kind,
                        "remark": pub_remark,
                        "nick": pub_nick,
                        "is_pseudonym": use_pseudo,
                    }

                if want_redact_cloud and hits_sum > 0 and len(samples) < 12:
                    samples.append({
                        "session": pub_disp,
                        "tags": msg_tags,
                        "before": (orig_content if orig_content != "[语音]" else orig_vt)[:120],
                        "after": (clean_c if orig_content != "[语音]" else clean_vt)[:120],
                    })
                if clean_vt:
                    total_vt += 1

                tk0 = time.monotonic()
                toks = tokenize(f"{clean_c} {clean_vt}".strip()) if (clean_c not in _MEDIA_PLACEHOLDERS) or clean_vt else ""
                timing_ms["tokenize_ms"] += int((time.monotonic() - tk0) * 1000)
                item = {
                    "session_id": pub_sid,
                    "msg_uid": msg["msg_uid"],
                    "local_id": msg["local_id"],
                    "server_id": msg["server_id"],
                    "create_time": msg["create_time"],
                    "is_send": msg["is_send"],
                    "sender_id": sender_id,
                    "sender_name": sender_name,
                    "local_type": msg["local_type"],
                    "type_name": msg["type_name"],
                    "content": clean_c,
                    "voice_transcript": clean_vt,
                    "voice_source": msg["voice_source"],
                    "voice_duration_sec": msg["voice_duration_sec"],
                    "tokens": toks,
                    "redaction_level": str(red_pol["level"]),
                    "redacted_hits": hits_sum if want_redact_cloud else 0,
                    "sensitivity_tags": ",".join(msg_tags),
                }
                buffers[pub_sid].append(item)
                session_counts[pub_disp] += 1

                if len(buffers[pub_sid]) >= batch_size:
                    _flush(pub_sid)
                elif total_scanned % 250 == 0:
                    _emit_scan_progress(force=False)

                if max_messages > 0 and total_scanned >= max_messages:
                    break

            if not cancelled_mid_run:
                for sid_key in list(buffers.keys()):
                    if job is not None and job.is_cancelled:
                        cancelled_mid_run = True
                        break
                    _flush(sid_key)
            else:
                for buf in buffers.values():
                    buf.clear()

            if cancelled_mid_run:
                _step("process", "skipped", f"已处理 {total_scanned:,} 条后停止")
                _log(f"已安全停止：本次已扫描 {total_scanned:,} 条，已安全写入 {total_inserted:,} 条（本地游标未推进，下次同步自动幂等续传）", "warn")
            else:
                _step("process", "done", f"{total_scanned:,} 条完成", 100.0)
                _emit_scan_progress(force=True)
                _log(
                    f"消息处理完成：扫描 {total_scanned:,} 条 · 语音转写 {total_vt:,} 条 · 脱敏命中 {sum(red_hit_totals.values()):,} 处"
                    + ("" if dry_run else f" · 写入 {total_inserted:,} / 更新 {total_updated:,} / 跳过 {total_skipped:,}"),
                    "ok" if not errors else "warn",
                )

        # Optional media upload (DEFAULT OFF)
        media_summary: dict[str, Any] = {"enabled": False, "uploaded": 0, "skipped": 0}
        if media_enabled and client is not None and not cancelled_mid_run:
            _step("media", "running", "扫描导出媒体文件…", 0.0)
            _upd(phase="media", phase_label="上传可选媒体对象", overall_pct=92.0, phase_pct=0.0, detail="正在检查 exports/ 目录下的可选媒体文件…")
            media_summary = _sync_optional_media(client, exp_home, media_cfg, errors, job=job)
            if media_summary.get("cancelled"):
                cancelled_mid_run = True
                _step("media", "skipped", "已停止")
            else:
                _step("media", "done", f"上传 {media_summary.get('uploaded', 0)} 个", 100.0)
        else:
            _step("media", "skipped", "默认关闭" if not bool(media_cfg.get("enabled")) else ("预演跳过" if dry_run else "已停止"), 100.0)
    finally:
        if snap_ctx is not None:
            snap_ctx.cleanup()

    elapsed = round(time.time() - t0, 2)
    timing_ms["total_ms"] = int(elapsed * 1000)
    summary = {
        "ok": (not cancelled_mid_run) and len(errors) == 0,
        "cancelled": cancelled_mid_run,
        "dry_run": dry_run,
        "sync_mode": chosen_mode,
        "decrypted_dir": str(dec_dir) if dec_dir else "",
        "sync_sources": sync_sources,
        "elapsed_sec": elapsed,
        "timing_ms": timing_ms,
        "jieba_enabled": _HAS_JIEBA,
        "redaction_summary": redaction.policy_summary(red_pol),
        "cloud_sync_mode": cloud_mode,
        "local_storage_mode": str(red_pol.get("local_storage_mode") or "raw"),
        "sessions_matched": len(session_counts),
        "messages_scanned": total_scanned,
        "messages_expected": total_expected,
        "voice_transcripts_included": total_vt,
        "sensitive_count": sensitive_count,
        "sensitive_by_tag": dict(sensitive_by_tag),
        "dropped_sensitive": dropped_sensitive,
        "batches_sent": batches_sent,
        "batches_failed": batches_failed,
        "inserted": total_inserted,
        "updated": total_updated,
        "skipped": total_skipped,
        "redaction_hits": dict(red_hit_totals),
        "redaction_samples": samples,
        "top_sessions": [{"name": k, "count": v} for k, v in session_counts.most_common(12)],
        "media": media_summary,
        "errors": errors[:20],
    }
    logger.log_event(
        "error" if errors else "info",
        "sync",
        f"sync finished ok={summary['ok']} mode={chosen_mode} scanned={total_scanned} ins={total_inserted} upd={total_updated} skp={total_skipped} sensitive={sensitive_count} dropped={dropped_sensitive} batches={batches_sent}/{batches_failed} elapsed={elapsed}s",
        {"timing_ms": timing_ms, "sensitive_by_tag": dict(sensitive_by_tag), "errors": errors[:5]},
    )

    if cancelled_mid_run:
        summary["detail"] = f"已安全停止：扫描 {total_scanned:,} 条，已推送写入 {total_inserted:,} 条；未推进本地游标，下次同步会自动跳过已落库记录。"
        return summary

    _step("save", "running", "写入本地游标与汇总", 60.0)
    _upd(phase="saving", phase_label="保存状态与游标", overall_pct=99.0, phase_pct=60.0, detail="正在写入同步游标与运行汇总…")
    if not dry_run and not errors:
        st["cursors"] = session_max_ts
        st["last_sync_at"] = int(time.time())
        st["last_run_summary"] = summary
        config.save_state(st)
        _step("save", "done", "游标已更新", 100.0)
        _log("已更新本地增量游标与同步汇总", "ok")
    else:
        _step("save", "done" if dry_run else "error", "预演不改游标" if dry_run else "有错误未推进游标", 100.0)

    _upd(
        overall_pct=100.0,
        phase_pct=100.0,
        detail=(
            f"预演完成：扫描 {total_scanned:,} 条 · 命中脱敏 {sum(red_hit_totals.values()):,} 处 · 耗时 {elapsed}s"
            if dry_run
            else f"同步完成：写入 {total_inserted:,} / 更新 {total_updated:,} / 跳过 {total_skipped:,} 条 · 耗时 {elapsed}s"
        ),
        metrics={"dbs_done": db_total_now, "dbs_total": db_total_now, "eta_sec": 0},
    )
    return summary


def export_local_text(
    cfg: dict[str, Any],
    out_dir: Path | None = None,
    *,
    source: str = "all",
    limit: int = 0,
) -> dict[str, Any]:
    """Export decrypted WeChat/QQ messages to clean JSONL respecting `redaction.local_storage_mode`."""
    from datetime import timedelta, timezone

    cn = timezone(timedelta(hours=8))
    dest = Path(out_dir) if out_dir else config.default_decrypted_text_dir()
    sess_dir = dest / "sessions"
    sess_dir.mkdir(parents=True, exist_ok=True)
    red_pol = redaction.normalize_policy(cfg.get("redaction"))
    local_mode = str(red_pol.get("local_storage_mode") or "raw").lower()
    want_redact_local = local_mode == "redact"
    want_drop_local = local_mode == "drop"
    scan_pol = {**red_pol, "enabled": True} if want_redact_local else red_pol
    auto_tag = bool(red_pol.get("auto_tag", True))

    handles: dict[str, Any] = {}
    stats: dict[str, dict[str, Any]] = {}
    ctx_win: dict[str, deque[str]] = defaultdict(lambda: deque(maxlen=3))
    tag_totals: Counter[str] = Counter()
    tot_msgs = tot_me = tot_vt = dropped_local = flagged_local = max_ts = 0

    def _safe(s: str) -> str:
        return re.sub(r'[\\/:*?"<>|\r\n\t]+', "_", (s or "").strip())[:60] or "session"

    def _emit(cmeta: dict[str, str], msg: dict[str, Any]) -> None:
        nonlocal tot_msgs, tot_me, tot_vt, dropped_local, flagged_local, max_ts
        kind = str(cmeta.get("kind") or "私聊")
        if kind not in ("私聊", "群聊"):
            return
        sid = str(cmeta["username"])
        disp = str(cmeta.get("display") or sid)
        orig_c = str(msg.get("content") or "")
        orig_vt = str(msg.get("voice_transcript") or "")
        prev_l = list(ctx_win[sid])
        if auto_tag or want_redact_local or want_drop_local:
            dc = redaction.detect_sensitive(orig_c, prev_l, scan_pol, apply_redact=want_redact_local)
            dv = redaction.detect_sensitive(orig_vt, prev_l, scan_pol, apply_redact=want_redact_local) if orig_vt else {"tags": [], "text": ""}
            tags = sorted(set(dc["tags"]) | set(dv["tags"]))
            out_c = dc["text"] if want_redact_local else orig_c
            out_vt = dv["text"] if want_redact_local else orig_vt
        else:
            tags, out_c, out_vt = [], orig_c, orig_vt
        if orig_c and orig_c not in _MEDIA_PLACEHOLDERS:
            ctx_win[sid].append(orig_c[:120])
        if tags:
            flagged_local += 1
            for tg in tags:
                tag_totals[tg] += 1
        if want_drop_local and tags:
            dropped_local += 1
            return

        if sid not in handles:
            tag = re.sub(r"[^A-Za-z0-9_@-]+", "_", sid)[:24]
            fname = f"{kind}_{_safe(disp)}__{tag}.jsonl"
            handles[sid] = open(sess_dir / fname, "w", encoding="utf-8")
            stats[sid] = {
                "session_id": sid, "display_name": disp, "kind": kind, "file": f"sessions/{fname}",
                "msg_count": 0, "me_count": 0, "voice_transcripts": 0, "first_ts": int(msg.get("create_time") or 0), "last_ts": int(msg.get("create_time") or 0),
            }
        ct = int(msg.get("create_time") or 0)
        is_send = int(msg.get("is_send") or 0)
        rec: dict[str, Any] = {
            "t": datetime.fromtimestamp(ct, tz=cn).strftime("%Y-%m-%d %H:%M:%S") if ct else "",
            "ts": ct,
            "me": bool(is_send),
            "s": "我" if is_send else str(msg.get("sender_name") or disp),
            "type": str(msg.get("type_name") or "文本消息"),
            "c": out_c,
        }
        if out_vt:
            rec["vt"] = out_vt
            tot_vt += 1
        if tags:
            rec["tags"] = tags
        handles[sid].write(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) + "\n")
        st = stats[sid]
        st["msg_count"] += 1
        st["me_count"] += is_send
        if out_vt:
            st["voice_transcripts"] += 1
        if ct and (st["first_ts"] == 0 or ct < st["first_ts"]):
            st["first_ts"] = ct
        if ct > st["last_ts"]:
            st["last_ts"] = ct
        max_ts = max(max_ts, ct)
        tot_msgs += 1
        tot_me += is_send

    t0 = time.monotonic()
    try:
        dec = wechat_local.find_decrypted_dir(cfg) if source in ("wechat", "all") else None
        if dec:
            my_wxid = wechat_local.detect_my_wxid(dec, account_name=dec.name)
            contacts = wechat_local.load_contacts(dec)
            exp_home = Path(str((cfg.get("local") or {}).get("export_home") or "")).expanduser()
            wmap = wechat_local.load_whisper_cache(exp_home)
            for cmeta, msg in wechat_local.iter_messages(dec, my_wxid, contacts, allowed_sessions=None, cursors={}, date_from_ts=0, include_vt=True, whisper_map=wmap):
                _emit(cmeta, msg)
                if limit > 0 and (tot_msgs + dropped_local) >= limit:
                    break
        if source in ("qq", "all") and (limit <= 0 or (tot_msgs + dropped_local) < limit):
            for cmeta, msg in qq_local.iter_qq_messages(cfg, cursors={}, date_from_ts=0, include_vt=True):
                _emit(cmeta, msg)
                if limit > 0 and (tot_msgs + dropped_local) >= limit:
                    break
    finally:
        for fh in handles.values():
            fh.close()

    ordered = sorted(stats.values(), key=lambda x: x["msg_count"], reverse=True)
    for x in ordered:
        x["first_day"] = datetime.fromtimestamp(x["first_ts"], tz=cn).strftime("%Y-%m-%d") if x["first_ts"] else ""
        x["last_day"] = datetime.fromtimestamp(x["last_ts"], tz=cn).strftime("%Y-%m-%d") if x["last_ts"] else ""
    idx_obj = {
        "generated_at": datetime.now(tz=cn).strftime("%Y-%m-%d %H:%M:%S +08:00"),
        "max_msg_time": datetime.fromtimestamp(max_ts, tz=cn).strftime("%Y-%m-%d %H:%M:%S +08:00") if max_ts else "",
        "local_storage_mode": local_mode,
        "sessions": len(ordered),
        "messages": tot_msgs,
        "me_messages": tot_me,
        "voice_transcripts": tot_vt,
        "sensitive_flagged": flagged_local,
        "sensitive_dropped": dropped_local,
        "sensitive_by_tag": dict(tag_totals),
        "items": ordered,
    }
    (dest / "index.json").write_text(json.dumps(idx_obj, ensure_ascii=False, indent=2) + "\n", encoding="utf-8")
    idx_obj["ok"] = True
    idx_obj["out_dir"] = str(dest)
    idx_obj["elapsed_ms"] = int((time.monotonic() - t0) * 1000)
    idx_obj.pop("items", None)
    return idx_obj


def _sync_optional_media(
    client: server_control.ServerClient,
    exp_home: Path,
    media_cfg: dict[str, Any],
    errors: list[str],
    *,
    job: Any | None = None,
) -> dict[str, Any]:
    """Upload exported media files only when explicitly enabled, honoring strict size & quota caps."""
    ext_map = {
        "images": {".jpg", ".jpeg", ".png", ".gif", ".webp", ".heic"},
        "files": {".pdf", ".doc", ".docx", ".xls", ".xlsx", ".ppt", ".pptx", ".txt", ".md", ".csv"},
        "archives": {".zip", ".rar", ".7z", ".tar", ".gz"},
        "video": {".mp4", ".mov", ".mkv", ".webm"},
        "audio": {".wav", ".mp3", ".m4a", ".ogg", ".silk"},
    }
    allowed_exts: set[str] = set()
    for kind, exts in ext_map.items():
        if media_cfg.get(kind):
            allowed_exts.update(exts)
    if not allowed_exts:
        return {"enabled": True, "uploaded": 0, "skipped": 0, "note": "未勾选任何媒体子类型"}

    max_bytes = max(1, int(media_cfg.get("max_file_mb") or 10)) * 1024 * 1024
    quota_bytes = max(10, int(media_cfg.get("total_quota_mb") or 500)) * 1024 * 1024
    exp_dir = exp_home / "exports"
    if not exp_dir.is_dir():
        return {"enabled": True, "uploaded": 0, "skipped": 0, "note": "无 exports 目录"}

    candidates = [fp for fp in sorted(exp_dir.rglob("*")) if fp.is_file() and not fp.name.startswith("._") and fp.suffix.lower() in allowed_exts]
    total_files = len(candidates)
    uploaded = 0
    skipped = 0
    sent_bytes = 0
    for idx, fp in enumerate(candidates, start=1):
        if job is not None and job.is_cancelled:
            return {"enabled": True, "cancelled": True, "uploaded": uploaded, "skipped": skipped, "bytes": sent_bytes}
        sz = fp.stat().st_size
        if job is not None:
            pct = (idx / max(1, total_files)) * 100.0
            job.set_step("media", "running", f"{idx}/{total_files}", pct)
            job.update(
                overall_pct=92.0 + (pct / 100.0) * 6.0,
                phase_pct=pct,
                current_item=fp.name,
                detail=f"媒体上传 {idx}/{total_files} · {fp.name}（{_fmt_bytes(sent_bytes)}）",
                metrics={"media_done": idx - 1, "media_total": total_files, "media_uploaded": uploaded, "media_skipped": skipped, "media_bytes": sent_bytes},
            )
        if sz == 0 or sz > max_bytes or (sent_bytes + sz) > quota_bytes:
            skipped += 1
            continue
        kind = next((k for k, exts in ext_map.items() if fp.suffix.lower() in exts), "files")
        srv_kind = {"images": "image", "files": "file", "archives": "archive", "video": "video", "audio": "audio"}[kind]
        mime = mimetypes.guess_type(fp.name)[0] or "application/octet-stream"
        try:
            client.upload_media(fp.read_bytes(), session_id=fp.parent.parent.name, msg_uid="", kind=srv_kind, filename=fp.name, mime=mime)
            uploaded += 1
            sent_bytes += sz
        except Exception as exc:
            errors.append(f"media:{fp.name}: {exc}")
            if job is not None:
                job.log(f"媒体上传失败：{fp.name} ({exc})", "err")
            if "media_disabled" in str(exc) or "quota" in str(exc) or "disk" in str(exc):
                break
    return {"enabled": True, "uploaded": uploaded, "skipped": skipped, "bytes": sent_bytes}
