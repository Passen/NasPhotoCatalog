from __future__ import annotations

import threading
import uuid
from typing import Any, Callable

from ..models import JobState


_READONLY_JOB_KINDS = frozenset({"export"})


class JobManager:
    def __init__(self) -> None:
        self._lock = threading.RLock()
        self._jobs: dict[str, JobState] = {}
        self._cancel_flags: dict[str, threading.Event] = {}

    def clear_finished(self, keep: int = 0) -> None:
        # Do not expose a previous library's job results to a different catalog role.
        with self._lock:
            ids = [key for key, job in self._jobs.items() if job.status not in ("running", "queued")]
            for key in ids[:max(0, len(ids) - keep)]:
                self._jobs.pop(key)
                self._cancel_flags.pop(key, None)

    def create(self, kind: str, message: str = "准备中...") -> tuple[JobState, threading.Event]:
        self.clear_finished(keep=19)
        jid = uuid.uuid4().hex[:12]
        job = JobState(id=jid, kind=kind, status="queued", message=message)
        ev = threading.Event()
        with self._lock:
            self._jobs[jid] = job
            self._cancel_flags[jid] = ev
        return job, ev

    def start(self, kind: str, fn: Callable[[JobState, threading.Event], dict[str, Any]], message: str = "启动任务...") -> JobState:
        job, ev = self.create(kind, message)

        def runner() -> None:
            with self._lock:
                job.status = "running"
            try:
                res = fn(job, ev)
                with self._lock:
                    job.result = res or {}
                    if ev.is_set():
                        job.status = "cancelled"
                        job.message = "任务已取消（已完成项已保存）"
                    else:
                        job.status = "done"
                        job.progress = 1.0
            except Exception as exc:
                with self._lock:
                    job.status = "failed"
                    job.error = str(exc)
                    job.message = f"任务失败: {exc}"

        t = threading.Thread(target=runner, daemon=True)
        t.start()
        with self._lock:
            return job.model_copy(deep=True)

    def update(
        self,
        job: JobState,
        current: int,
        total: int,
        message: str,
        result: dict[str, Any] | None = None,
    ) -> None:
        with self._lock:
            job.current = current
            job.total = total
            job.progress = (current / float(total)) if total > 0 else 0.0
            job.message = message
            if result is not None:
                job.result = {**job.result, **result}

    def cancel(self, job_id: str) -> bool:
        with self._lock:
            ev = self._cancel_flags.get(job_id)
            if ev is not None and self._jobs[job_id].status in ("queued", "running"):
                ev.set()
                return True
            return False

    def busy(self) -> bool:
        with self._lock:
            return any(j.status in ("running", "queued") for j in self._jobs.values())

    def allows_people_edits(self) -> bool:
        """Import/analyze only add new faces. Structural changes still require exclusive access."""
        with self._lock:
            return all(
                j.kind in _READONLY_JOB_KINDS or j.kind in {"import", "analyze"}
                for j in self._jobs.values() if j.status in ("running", "queued")
            )

    def busy_writing(self) -> bool:
        with self._lock:
            return any(
                j.status in ("running", "queued") and j.kind not in _READONLY_JOB_KINDS
                for j in self._jobs.values()
            )

    def get(self, job_id: str) -> JobState | None:
        with self._lock:
            j = self._jobs.get(job_id)
            return j.model_copy(deep=True) if j else None

    def list_recent(self, limit: int = 20) -> list[JobState]:
        with self._lock:
            return [j.model_copy(deep=True) for j in list(self._jobs.values())[-limit:]][::-1]


job_manager = JobManager()
