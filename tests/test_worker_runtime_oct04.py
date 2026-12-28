import copy
import threading
from web.worker_runtime import WorkerRuntime


class Manager:
    def __init__(self):
        self.lock = threading.RLock()
        self.job = {'generation': 2, 'updated_at': 'old-progress', 'logs': [],
                    'status': 'running', 'exports': {'source_video': {'token': 'media-token'}}}
        self.fail = False
    def _load(self, job_id): return copy.deepcopy(self.job)
    def _save(self, job):
        if self.fail: raise PermissionError('synthetic Windows sharing lock')
        self.job = copy.deepcopy(job)


def test_persisted_heartbeat_never_masquerades_as_pipeline_progress():
    manager = Manager()
    worker = WorkerRuntime(manager, 'job', 2, 'pipeline')
    assert worker.pulse()
    receipt = manager.job['worker_runtime']['pipeline']
    assert receipt['pid'] > 0 and receipt['worker_thread_id'] > 0
    assert receipt['heartbeat_is_progress'] is False and receipt['cpu_scope'] == 'shared_process'
    assert manager.job['updated_at'] == 'old-progress' and manager.job['logs'] == []
    worker.finish()
    assert manager.job['worker_runtime']['pipeline']['state'] == 'finished'


def test_superseded_generation_or_execution_never_overwrites_new_state():
    manager = Manager()
    old = WorkerRuntime(manager, 'job', 2, 'pipeline')
    assert old.pulse()
    new = WorkerRuntime(manager, 'job', 2, 'pipeline')
    assert new.pulse()
    snapshot = copy.deepcopy(manager.job)
    old.finish()
    assert manager.job == snapshot
    manager.job['generation'] = 3
    snapshot = copy.deepcopy(manager.job)
    assert not new.pulse() and manager.job == snapshot


def test_media_token_independent_of_translation_generation_and_io_failure():
    manager = Manager()
    media = WorkerRuntime(manager, 'job', 2, 'source_video', token='media-token')
    manager.job['generation'] = 9
    assert media.pulse()
    manager.fail = True
    assert not media.pulse()  # Monitoring cannot kill export for a transient lock.
    manager.fail = False
    manager.job['exports']['source_video']['token'] = 'new-media-token'
    assert not media.pulse()
