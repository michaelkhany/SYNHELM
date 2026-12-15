"""Background jobs with progress and cancellation (downloads, copies, installs)."""
from __future__ import annotations

import itertools
import threading
import time
import traceback


class Cancelled(Exception):
    pass


class Job:
    _ids = itertools.count(1)

    def __init__(self, kind: str, title: str, on_update=None):
        self.id = next(Job._ids)
        self.kind = kind
        self.title = title
        self.status = "running"   # running | done | error | cancelled
        self.done = 0
        self.total = 0
        self.message = ""
        self.error = ""
        self.result = None
        self.started = time.time()
        self.finished = 0.0
        self.speed = 0.0
        self._cancel = threading.Event()
        self._on_update = on_update
        self._mark = (self.started, 0)

    def update(self, done=None, total=None, message=None) -> None:
        if done is not None:
            self.done = done
            now = time.time()
            t0, d0 = self._mark
            if now - t0 >= 1.0:
                self.speed = max(0.0, (done - d0) / (now - t0))
                self._mark = (now, done)
        if total is not None:
            self.total = total
        if message is not None:
            self.message = message
        if self._on_update:
            self._on_update(self)

    def phase(self, message: str) -> None:
        """Start a new step: reset the counters."""
        self.done, self.total, self.speed = 0, 0, 0.0
        self._mark = (time.time(), 0)
        self.update(message=message)

    def cancel(self) -> None:
        self._cancel.set()

    def check(self) -> None:
        if self._cancel.is_set():
            raise Cancelled()

    def to_dict(self) -> dict:
        return {
            "id": self.id, "kind": self.kind, "title": self.title, "status": self.status,
            "done": self.done, "total": self.total, "message": self.message, "error": self.error,
            "speed": self.speed, "started": self.started, "finished": self.finished,
            "result": self.result if isinstance(self.result, str) else "",
        }


_jobs: dict[int, Job] = {}
_lock = threading.Lock()


def _run(job: Job, fn) -> None:
    try:
        job.result = fn(job)
        job.status = "done"
    except Cancelled:
        job.status = "cancelled"
    except Exception as e:  # surfaced to the user through the job record
        job.status = "error"
        job.error = str(e) or e.__class__.__name__
        if not isinstance(e, (OSError, ValueError, RuntimeError)):
            traceback.print_exc()
    finally:
        job.finished = time.time()


def start(kind: str, title: str, fn) -> Job:
    """Run fn(job) on a background thread."""
    job = Job(kind, title)
    with _lock:
        _jobs[job.id] = job
        old = sorted((j for j in _jobs.values() if j.status != "running"), key=lambda j: j.finished)
        for j in old[:-20]:
            _jobs.pop(j.id, None)
    threading.Thread(target=_run, args=(job, fn), daemon=True, name="job-%d" % job.id).start()
    return job


def run_sync(kind: str, title: str, fn, on_update=None) -> Job:
    """Run fn(job) on the calling thread (used by the CLI)."""
    job = Job(kind, title, on_update)
    try:
        _run(job, fn)
    except KeyboardInterrupt:
        job.status = "cancelled"
    return job


def get(job_id: int):
    return _jobs.get(job_id)


def all_jobs() -> list:
    with _lock:
        return [j.to_dict() for j in sorted(_jobs.values(), key=lambda j: -j.id)]
