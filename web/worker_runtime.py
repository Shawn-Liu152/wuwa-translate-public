"""Persist execution identity separately from observed pipeline progress.

The heartbeat proves the local monitor is alive, not that a remote model or
FFmpeg has advanced. It must never refresh updated_at or watchdog log activity.
CPU time is process-wide because pipeline threads share one Python process.
"""
from __future__ import annotations
import os
import threading
import time
import uuid
from datetime import datetime


class WorkerRuntime:
    def __init__(self, manager, job_id, generation, kind, *, token=None, interval=5):
        self.manager, self.job_id, self.generation = manager, job_id, generation
        self.kind, self.token = kind, token
        self.lease_id = uuid.uuid4().hex
        self.interval = interval
        self.stop = threading.Event()
        self.started = time.monotonic()
        self.cpu_started = time.process_time()
        self.started_at = datetime.now().astimezone().isoformat()
        self.worker_thread_id = threading.get_ident()
        self.thread = threading.Thread(target=self._watch, daemon=True, name='worker-runtime')

    def _current(self, job):
        if self.kind == 'source_video':
            return ((job.get('exports') or {}).get('source_video') or {}).get('token') == self.token
        return job.get('generation', 0) == self.generation

    def pulse(self, state='running'):
        try:
            with self.manager.lock:
                job = self.manager._load(self.job_id)
                states = job.setdefault('worker_runtime', {})
                prior = states.get(self.kind, {})
                if not self._current(job) and not (
                    state in {'finished', 'cancelled', 'error'}
                    and prior.get('lease_id') == self.lease_id
                    and prior.get('generation') == self.generation
                ):
                    return False
                if prior and prior.get('lease_id') != self.lease_id:
                    # The first start may replace a completed older execution;
                    # later pulses from a superseded execution may not.
                    if getattr(self, '_installed', False):
                        return False
                states[self.kind] = {
                    'lease_id': self.lease_id, 'generation': self.generation,
                    'pid': os.getpid(), 'worker_thread_id': self.worker_thread_id,
                    'started_at': self.started_at,
                    'heartbeat_at': datetime.now().astimezone().isoformat(),
                    'state': state, 'wall_seconds': round(time.monotonic()-self.started, 3),
                    'process_cpu_seconds': round(time.process_time()-self.cpu_started, 3),
                    'cpu_scope': 'shared_process', 'heartbeat_is_progress': False,
                }
                if self.kind == 'source_video':
                    states[self.kind]['source_token'] = self.token
                self.manager._save(job)
                self._installed = True
                return True
        except (OSError, ValueError):
            # A diagnostic sharing-lock error cannot stop paid worker results.
            return False

    def _watch(self):
        while not self.stop.wait(self.interval):
            self.pulse()

    def start(self):
        self.pulse()
        self.thread.start()
        return self

    def finish(self, state='finished'):
        self.stop.set()
        if self.thread.is_alive():
            self.thread.join(timeout=2)
        self.pulse(state)

    def __enter__(self): return self.start()
    def __exit__(self, error_type, error, traceback):
        self.finish('finished' if error_type is None else
                    'cancelled' if error_type.__name__ == 'PipelineCancelled' else 'error')
