"""Sampled aggregate task-root budget, not an OS-enforced byte-exact quota.

Detection is bounded by the sampling interval plus directory scan time; child
process termination and already buffered writes can overshoot the limit. No
recovery data is removed to make the counter look smaller.
"""
from __future__ import annotations

import inspect
from contextlib import nullcontext
import threading
from functools import wraps

from pipeline.pipeline_manifest import PipelineCancelled
from web.performance_trace_q17 import stage_span


class DiskBudgetGuard:
    def __init__(self, usage, limit, on_limit, *, interval=0.5,
                 free_bytes=None, on_disk_limit=None, reserve_bytes=128 * 1024**2):
        self.usage = usage
        self.limit = limit
        self.on_limit = on_limit
        self.interval = interval
        self.free_bytes = free_bytes
        self.on_disk_limit = on_disk_limit or on_limit
        self.reserve_bytes = max(0, int(reserve_bytes))
        self.reason = None
        self.exceeded = threading.Event()
        self.stopped = threading.Event()
        self.lock = threading.Lock()
        self.thread = threading.Thread(target=self._watch, name="task-disk-budget", daemon=True)

    def sample(self, incoming_bytes=0):
        notify = False
        callback = self.on_limit
        with self.lock:
            if not self.exceeded.is_set():
                incoming = max(0, incoming_bytes)
                if self.usage() + incoming > self.limit:
                    self.reason = "disk_budget_exceeded"
                elif self.free_bytes is not None:
                    try:
                        free = int(self.free_bytes())
                        if free < self.reserve_bytes + incoming:
                            self.reason = "disk_space_insufficient"
                    except (OSError, ValueError, TypeError, OverflowError):
                        # Failure to query free space is not evidence of room.
                        self.reason = "disk_space_unknown"
                    if self.reason is not None:
                        callback = self.on_disk_limit
                if self.reason is not None:
                    self.exceeded.set()
                    notify = True
        if notify:
            callback()
        return self.exceeded.is_set()

    def checkpoint(self, incoming_bytes=0):
        if self.sample(incoming_bytes):
            raise PipelineCancelled("Task storage guard stopped writing")

    def _watch(self):
        while not self.stopped.wait(self.interval):
            try:
                if self.sample():
                    return
            except (OSError, ValueError):
                # A transient rename during organization is retried at the next
                # sample. Workspace path checks separately refuse reparse points.
                continue

    def finish(self):
        self.stopped.set()
        self.thread.join(timeout=2)


def runtime_budget(kind):
    def decorate(method):
        signature = inspect.signature(method)
        @wraps(method)
        def wrapped(self, job_id, *args, **kwargs):
            self._validate_workspace_tree(job_id)
            bound = signature.bind(self, job_id, *args, **kwargs)
            bound.apply_defaults()
            generation = bound.arguments.get("generation")
            fingerprint = bound.arguments.get("fingerprint")
            if generation is None:
                generation = self._load(job_id).get("generation", 0)
            key = (job_id, generation, kind)
            guard = DiskBudgetGuard(
                self._disk_usage, self._runtime_disk_limit(),
                lambda: self._fail_disk_budget(job_id, generation, kind, fingerprint),
                free_bytes=getattr(self, "_runtime_disk_free", None),
                on_disk_limit=(
                    (lambda: self._fail_disk_space(job_id, generation, kind, fingerprint,
                                                  error_code=guard.reason))
                    if hasattr(self, "_fail_disk_space") else None
                ),
            )
            with self.lock:
                self._runtime_guards[key] = guard
            guard.thread.start()
            media_lock = getattr(self, "_media_io_lock", None) if kind in {"download", "burn"} else None
            acquired = False
            try:
                if media_lock is not None:
                    def current():
                        return self._runtime_media_current(job_id, generation, kind, fingerprint)
                    with stage_span(self, job_id, generation, kind+'_wait'):
                        while not media_lock.acquire(timeout=0.25):
                            guard.checkpoint()
                            if not current():
                                raise PipelineCancelled("Cancelled waiting media operation")
                        acquired = True
                        if not current():
                            raise PipelineCancelled("Superseded media operation")
                guard.checkpoint()
                from web.worker_runtime import WorkerRuntime
                monitor = (WorkerRuntime(self, job_id, generation, kind)
                           if hasattr(self, "_load") and hasattr(self, "_save") else nullcontext())
                with monitor:
                    if kind in {'download', 'pipeline'}:
                        with stage_span(self, job_id, generation, 'translation' if kind == 'pipeline' else 'download') as span:
                            result = method(self, job_id, *args, **kwargs)
                            try:
                                current_job = self._load(job_id)
                                if current_job.get('generation', 0) != generation or current_job.get('status') in {'failed','cancelled','paused'}:
                                    span['state'] = 'error' if current_job.get('status') == 'failed' else 'cancelled'
                            except Exception:
                                pass  # Diagnostics cannot fail a completed worker.
                    else:
                        result = method(self, job_id, *args, **kwargs)
                guard.sample()
                return result
            except PipelineCancelled:
                return None
            finally:
                if acquired:
                    media_lock.release()
                guard.finish()
                with self.lock:
                    if self._runtime_guards.get(key) is guard:
                        self._runtime_guards.pop(key, None)
        return wrapped
    return decorate
