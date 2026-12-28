"""The actual segmented export path supplies observations, not fake totals."""
from tests.test_segment_delivery_oct09 import setup, run_final


def test_segmented_export_records_actual_work_and_cache_reuse(setup):
    manager, workspace, video, subtitle, encodes = setup
    first = run_final(manager, video, subtitle)
    rows = first['performance_breakdown']['stages']
    assert rows['encode']['completed_count'] == 2
    assert rows['concat']['completed_count'] == rows['split']['completed_count'] == 1
    assert rows['burn_wait']['completed_count'] == 1
    assert 'performance_trace' not in first
    job = manager._load('segment-case')
    job['options']['max_part_gb'] = 8
    manager._save(job)
    second = run_final(manager, video, subtitle)
    rows = second['performance_breakdown']['stages']
    assert second['video_parts_current']
    assert rows['encode']['completed_count'] == 2 and rows['concat']['completed_count'] == 1
    assert rows['assembly_check']['reused_count'] == 1
    assert second['delivery_metrics']['end_to_end_seconds'] is None


def test_pipeline_worker_handled_failure_is_not_observed_as_success():
    from web.runtime_budget import runtime_budget
    from web.performance_trace_q17 import summarize_trace
    from tests.test_performance_trace_q17 import MemoryManager
    class Owner(MemoryManager):
        def __init__(self):
            super().__init__()
            self._runtime_guards = {}
        def _validate_workspace_tree(self, _): pass
        def _disk_usage(self): return 0
        def _runtime_disk_limit(self): return 1_000_000
        def _fail_disk_budget(self, *args): raise AssertionError('unexpected budget failure')
        @runtime_budget('pipeline')
        def execute(self, job_id, generation=3):
            self.job['status'] = 'failed'
            return 42
    owner = Owner()
    assert owner.execute('case') == 42
    assert owner.job['status'] == 'failed' and owner.job['updated_at'] == 'business activity'
    row = summarize_trace(owner.job)['stages']['translation']
    assert row['failed_count'] == 1 and row['completed_count'] == 0


def test_diagnostics_use_separate_storage_without_synchronous_business_save(setup, monkeypatch):
    from web.performance_trace_q17 import stage_span
    manager, workspace, video, subtitle, encodes = setup
    before = manager._path('segment-case').read_bytes()
    def forbidden(job):
        raise AssertionError('diagnostic must not use business save')
    monkeypatch.setattr(manager, '_save', forbidden)
    with stage_span(manager, 'segment-case', 2, 'encode'):
        pass
    trace = manager._load_performance_trace('segment-case')
    assert len(trace['events']) == 1 and trace['events'][0]['state'] == 'finished'
    assert manager._path('segment-case').read_bytes() == before


def test_invalid_diagnostic_receipt_is_preserved_as_unknown(setup):
    from web.performance_trace_q17 import stage_span
    manager, workspace, video, subtitle, encodes = setup
    path = workspace/'segment-delivery'/'performance-timing.json'
    path.parent.mkdir(exist_ok=True)
    path.write_text('{', encoding='utf-8')
    with stage_span(manager, 'segment-case', 2, 'encode'):
        pass
    assert path.read_text(encoding='utf-8') == '{'
    assert manager.get('segment-case')['performance_breakdown']['recorded_count'] == 0
