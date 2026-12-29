"""Long steps that run in the background and can be stopped.

A step reports how far it is with progress(stage, done, total). When someone has asked it to stop, that call
raises Stopped, and the step ends the way it does after an error: what stands on its own (photos read, answers of
the AI) is kept, everything else is as it was before. What must happen as a whole goes into `with
unstoppable(progress)`. All three also take a plain function as progress, which never stops anything."""

from __future__ import annotations

import logging
import secrets
import threading
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager

log = logging.getLogger("autobook.jobs")


class Stopped(BaseException):
    """Someone asked this step to stop. Not an Exception: `except Exception`, which lets a step go on without
    something that failed, must not let it go on after this."""

    def __init__(self, quitting: bool = False):
        super().__init__("stopped")
        self.quitting = quitting  # autobook ends: the step goes on the next time, so what it has so far is kept


def check(progress) -> None:
    """Raise Stopped if someone asked for it (between two steps that have no progress to report)."""
    getattr(progress, "check", lambda: None)()


@contextmanager
def unstoppable(progress) -> Iterator[None]:
    """The last moment to stop is now; what is in the block then happens as a whole."""
    begin, end = getattr(progress, "begin", None), getattr(progress, "end", None)
    if begin:
        begin()
    try:
        yield
    finally:
        if end:
            end()


class Progress:
    """What a job is given to report with."""

    def __init__(self, job: dict):
        self.job = job
        self.quitting = False
        self._lock = threading.Lock()

    def __call__(self, stage: str, done: int, total: int) -> None:
        self.check()
        self.job.update(stage=stage, done=done, total=total)

    def check(self) -> None:
        if self.job["stopping"] and self.job["can_stop"]:
            raise Stopped(self.quitting)

    def begin(self) -> None:
        with self._lock:
            self.check()
            self.job["can_stop"] = False

    def end(self) -> None:
        self.job["can_stop"] = True

    def stop(self, quitting: bool = False) -> bool:
        """Ask the job to stop. False: it is just finishing something that has to happen as a whole."""
        with self._lock:
            if self.job["status"] != "running" or not (self.job["can_stop"] or quitting):
                return False
            self.quitting = self.quitting or quitting
            self.job["stopping"] = True
            return True


class Jobs:
    """The steps running in the background. A job as the page sees it: {id, kind, book, status: running | done |
    error | stopped, stage, done, total, can_stop, stopping, and result or error}."""

    def __init__(self):
        self.starting = threading.Lock()  # held while a job starts: two clicks (or two tabs) at the same moment
        self.closed = False
        self._jobs: dict[str, dict] = {}
        self._asked: dict[str, object] = {}  # job -> what it was asked for
        self._progress: dict[str, Progress] = {}
        self._threads: dict[str, threading.Thread] = {}

    def start(self, fn: Callable, book: str | None = None, kind: str = "", once=None) -> str:
        """Run fn(progress) in a thread and return the job's id. Call it with `starting` held.
        once: what the job was asked for. The same again while it is still running (a double click, a second tab)
        follows that job instead of doing, and paying for, everything twice."""
        if once is not None:
            for j in self.running():
                if (j["book"], j["kind"], j["stopping"]) == (book, kind, False) and self._asked.get(j["id"]) == once:
                    return j["id"]
        if self.closed:
            raise RuntimeError("autobook is closing")
        jid = secrets.token_hex(8)
        self._asked[jid] = once
        job = {"id": jid, "kind": kind, "status": "running", "stage": "", "done": 0, "total": 0, "book": book,
               "can_stop": True, "stopping": False}
        progress = self._progress[jid] = Progress(job)
        self._jobs[jid] = job
        thread = self._threads[jid] = threading.Thread(target=self._run, args=(fn, job, progress), daemon=True,
                                                       name=f"autobook-job-{jid}")
        thread.start()
        return jid

    def _run(self, fn: Callable, job: dict, progress: Progress) -> None:
        what = f"{job['kind'] or 'job'} {job['id']}" + (f" of {job['book']!r}" if job["book"] else "")
        start = time.monotonic()
        log.info("%s: started", what)
        try:
            job.update(result=fn(progress), status="done")
            log.info("%s: done after %.0f s", what, time.monotonic() - start)
        except Stopped:
            job.update(status="stopped")
            log.info("%s: stopped after %.0f s (step %r)", what, time.monotonic() - start, job["stage"])
        except Exception as e:
            log.exception("%s: failed after %.0f s (step %r)", what, time.monotonic() - start, job["stage"])
            job.update(error=f"{type(e).__name__}: {e}", status="error")
        finally:
            del self._threads[job["id"]], self._progress[job["id"]]

    def get(self, jid: str) -> dict | None:
        return self._jobs.get(jid)

    def running(self, book: str | None = None) -> list[dict]:
        """The jobs at work (of this book), also those that were asked to stop and have not ended yet."""
        return [j for j in list(self._jobs.values()) if j["status"] == "running" and book in (None, j["book"])]

    def stop(self, jid: str) -> bool:
        p = self._progress.get(jid)
        return p is not None and p.stop()

    def close(self, wait: float = 10.0) -> bool:
        """autobook ends: no job starts any more, those at work stop. True when all of them ended in time."""
        self.closed = True
        until = time.monotonic() + wait
        for p in list(self._progress.values()):
            p.stop(quitting=True)
        for t in list(self._threads.values()):
            t.join(max(0.0, until - time.monotonic()))
        return not self.running()
