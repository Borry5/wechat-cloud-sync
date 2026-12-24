"""Thread-safe background job manager with phased progress, rolling logs, and graceful cancellation."""

from __future__ import annotations

import threading
import time
import uuid
from collections import deque
from datetime import datetime
from typing import Any, Callable


class JobCancelled(Exception):
    """Raised when a user cancels an active background job."""


class JobHandle:
    """Mutable handle passed to long-running tasks to emit structured progress updates."""

    def __init__(self, job: dict[str, Any], lock: threading.Lock, cancel_event: threading.Event, logs: deque[dict[str, Any]]) -> None:
        self._job = job
        self._lock = lock
        self.cancel_event = cancel_event
        self._logs = logs
        self._seq = 0
        self._t0 = time.monotonic()

    @property
    def is_cancelled(self) -> bool:
        return self.cancel_event.is_set()

    def check_cancelled(self) -> None:
        if self.cancel_event.is_set():
            raise JobCancelled("用户已请求安全停止")

    def log(self, msg: str, level: str = "info") -> None:
        text = str(msg or "").strip()
        if not text:
            return
        ts = datetime.now().strftime("%H:%M:%S")
        with self._lock:
            self._seq += 1
            self._logs.append({"seq": self._seq, "ts": ts, "level": level, "msg": text})
            self._job["updated_at"] = time.time()

    def set_step(self, key: str, status: str, detail: str = "", pct: float | None = None) -> None:
        with self._lock:
            for st in self._job["steps"]:
                if st["key"] == key:
                    st["status"] = status
                    if detail:
                        st["detail"] = detail
                    if pct is not None:
                        st["pct"] = round(max(0.0, min(100.0, float(pct))), 1)
                    break
            self._job["updated_at"] = time.time()

    def update(
        self,
        *,
        phase: str | None = None,
        phase_label: str | None = None,
        overall_pct: float | None = None,
        phase_pct: float | None = None,
        indeterminate: bool | None = None,
        current_item: str | None = None,
        detail: str | None = None,
        metrics: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            if phase is not None:
                self._job["phase"] = phase
            if phase_label is not None:
                self._job["phase_label"] = phase_label
            if overall_pct is not None:
                self._job["overall_pct"] = round(max(0.0, min(100.0, float(overall_pct))), 1)
            if phase_pct is not None:
                self._job["phase_pct"] = round(max(0.0, min(100.0, float(phase_pct))), 1)
            if indeterminate is not None:
                self._job["indeterminate"] = bool(indeterminate)
            if current_item is not None:
                self._job["current_item"] = current_item
            if detail is not None:
                self._job["detail"] = detail
            if metrics:
                self._job["metrics"].update(metrics)
            self._job["metrics"]["elapsed_sec"] = round(time.monotonic() - self._t0, 1)
            self._job["updated_at"] = time.time()


class JobManager:
    """Runs one active long-running task at a time and serves incremental snapshots."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._current_job: dict[str, Any] | None = None
        self._logs: deque[dict[str, Any]] = deque(maxlen=400)
        self._cancel_event: threading.Event | None = None
        self._thread: threading.Thread | None = None

    def is_running(self) -> bool:
        with self._lock:
            return self._current_job is not None and self._current_job["status"] == "running"

    def start(
        self,
        *,
        kind: str,
        title: str,
        steps: list[dict[str, str]],
        worker: Callable[[JobHandle], dict[str, Any]],
    ) -> tuple[bool, dict[str, Any]]:
        with self._lock:
            if self._current_job is not None and self._current_job["status"] == "running":
                return False, {
                    "ok": False,
                    "error": f"当前已有任务正在运行：{self._current_job['title']}",
                    "job_id": self._current_job["job_id"],
                }
            job_id = uuid.uuid4().hex[:12]
            now = time.time()
            cancel_event = threading.Event()
            logs: deque[dict[str, Any]] = deque(maxlen=400)
            norm_steps = [
                {
                    "key": s["key"],
                    "label": s["label"],
                    "status": "pending",
                    "detail": "",
                    "pct": 0.0,
                }
                for s in steps
            ]
            job: dict[str, Any] = {
                "job_id": job_id,
                "kind": kind,
                "title": title,
                "status": "running",
                "phase": "preparing",
                "phase_label": "准备中",
                "overall_pct": 0.0,
                "phase_pct": 0.0,
                "indeterminate": False,
                "current_item": "",
                "detail": "正在初始化任务…",
                "cancel_requested": False,
                "started_at": now,
                "finished_at": 0.0,
                "updated_at": now,
                "steps": norm_steps,
                "metrics": {
                    "elapsed_sec": 0.0,
                    "eta_sec": None,
                    "rate_msg_per_sec": 0.0,
                    "dbs_done": 0,
                    "dbs_total": 0,
                    "files_done": 0,
                    "files_total": 0,
                    "bytes_done": 0,
                    "bytes_total": 0,
                    "sessions_matched": 0,
                    "sessions_done": 0,
                    "messages_scanned": 0,
                    "messages_total": 0,
                    "batches_sent": 0,
                    "batches_failed": 0,
                    "inserted": 0,
                    "updated": 0,
                    "skipped": 0,
                    "voice_transcripts": 0,
                    "redaction_hits_total": 0,
                    "redaction_hits": {},
                    "media_done": 0,
                    "media_total": 0,
                    "media_uploaded": 0,
                    "media_skipped": 0,
                    "media_bytes": 0,
                },
                "result": None,
                "error": "",
            }
            self._current_job = job
            self._logs = logs
            self._cancel_event = cancel_event
            handle = JobHandle(job, self._lock, cancel_event, logs)

        def _runner() -> None:
            handle.log(f"开始任务：{title}", "info")
            try:
                res = worker(handle)
                with self._lock:
                    if cancel_event.is_set() or (isinstance(res, dict) and res.get("cancelled")):
                        job["status"] = "cancelled"
                        job["phase"] = "cancelled"
                        job["phase_label"] = "已安全停止"
                        job["detail"] = res.get("detail") if isinstance(res, dict) and res.get("detail") else "任务已安全停止，未完成批次不会推进本地游标。"
                        job["indeterminate"] = False
                        for st in job["steps"]:
                            if st["status"] == "running":
                                st["status"] = "skipped"
                                st["detail"] = st["detail"] or "已停止"
                    elif isinstance(res, dict) and res.get("ok", True):
                        job["status"] = "done"
                        job["phase"] = "done"
                        job["phase_label"] = "已完成"
                        job["overall_pct"] = 100.0
                        job["phase_pct"] = 100.0
                        job["indeterminate"] = False
                        job["metrics"]["eta_sec"] = 0
                        for st in job["steps"]:
                            if st["status"] == "running":
                                st["status"] = "done"
                                st["pct"] = 100.0
                    else:
                        job["status"] = "error"
                        job["phase"] = "error"
                        job["phase_label"] = "执行出错"
                        job["indeterminate"] = False
                        err_msg = ""
                        if isinstance(res, dict):
                            err_msg = str(res.get("error") or "")
                            if not err_msg and res.get("errors"):
                                err_msg = "; ".join(str(x) for x in res["errors"][:3])
                        job["error"] = err_msg or "任务执行失败"
                        job["detail"] = job["error"]
                        for st in job["steps"]:
                            if st["status"] == "running":
                                st["status"] = "error"
                    job["result"] = res
                    job["metrics"]["elapsed_sec"] = round(time.monotonic() - handle._t0, 1)
                    job["finished_at"] = time.time()
                    job["updated_at"] = time.time()
                if job["status"] == "done":
                    handle.log(f"任务完成，耗时 {job['metrics']['elapsed_sec']}s", "ok")
                elif job["status"] == "cancelled":
                    handle.log("任务已安全停止", "warn")
                else:
                    handle.log(f"任务结束但存在异常：{job['error']}", "err")
            except JobCancelled:
                with self._lock:
                    job["status"] = "cancelled"
                    job["phase"] = "cancelled"
                    job["phase_label"] = "已安全停止"
                    job["detail"] = "任务已按要求安全停止；下次同步会从已成功落库处继续。"
                    job["indeterminate"] = False
                    job["metrics"]["elapsed_sec"] = round(time.monotonic() - handle._t0, 1)
                    job["finished_at"] = time.time()
                    job["updated_at"] = time.time()
                    for st in job["steps"]:
                        if st["status"] == "running":
                            st["status"] = "skipped"
                            st["detail"] = "已停止"
                handle.log("收到停止指令，任务已安全停止", "warn")
            except Exception as exc:
                with self._lock:
                    job["status"] = "error"
                    job["phase"] = "error"
                    job["phase_label"] = "执行出错"
                    job["indeterminate"] = False
                    job["error"] = str(exc)
                    job["detail"] = str(exc)
                    job["metrics"]["elapsed_sec"] = round(time.monotonic() - handle._t0, 1)
                    job["finished_at"] = time.time()
                    job["updated_at"] = time.time()
                    for st in job["steps"]:
                        if st["status"] == "running":
                            st["status"] = "error"
                handle.log(f"任务异常终止：{exc}", "err")

        t = threading.Thread(target=_runner, name=f"wxsync-job-{job_id}", daemon=True)
        self._thread = t
        t.start()
        return True, {"ok": True, "job_id": job_id, "job": self.snapshot(since_seq=0)}

    def cancel(self, job_id: str = "") -> dict[str, Any]:
        with self._lock:
            if not self._current_job or self._current_job["status"] != "running":
                return {"ok": False, "error": "当前没有正在运行的任务"}
            if job_id and self._current_job["job_id"] != job_id:
                return {"ok": False, "error": "任务 ID 不匹配"}
            if self._cancel_event:
                self._cancel_event.set()
            self._current_job["cancel_requested"] = True
            self._current_job["detail"] = "正在等待当前批次/文件完成后安全停止…"
            self._current_job["updated_at"] = time.time()
            return {"ok": True, "job_id": self._current_job["job_id"]}

    def snapshot(self, since_seq: int = 0) -> dict[str, Any] | None:
        with self._lock:
            if self._current_job is None:
                return None
            out = dict(self._current_job)
            out["steps"] = [dict(s) for s in self._current_job["steps"]]
            m = dict(self._current_job["metrics"])
            m["redaction_hits"] = dict(m.get("redaction_hits") or {})
            if out["status"] == "running":
                m["elapsed_sec"] = round(time.time() - float(out["started_at"]), 1)
            out["metrics"] = m
            out["logs"] = [ln for ln in self._logs if ln["seq"] > since_seq]
            out["last_log_seq"] = self._logs[-1]["seq"] if self._logs else since_seq
            return out
