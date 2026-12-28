"""Execution diagnostics must remain separate from delivery permission."""
import copy
import threading
import pytest


class MemoryManager:
    def __init__(self):
        self.lock = threading.RLock()
        self.job = {'id': 'case', 'generation': 3, 'updated_at': 'business activity',
                    'status': 'running', 'exports': {'source_video': {'token': 'source-1'}}}
    def _load(self, job_id):
        return copy.deepcopy(self.job)
    def _save(self, job):
        self.job = copy.deepcopy(job)


def test_observed_span_survives_summary_without_refreshing_business_activity(monkeypatch):
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    ticks = iter([10.0, 13.0])
    monkeypatch.setattr(trace.time, 'monotonic', lambda: next(ticks))
    with trace.stage_span(manager, 'case', 3, 'encode', segment_index=1):
        assert trace.summarize_trace(manager.job)['stages']['encode']['unfinished_count'] == 1
    result = trace.summarize_trace(manager.job)
    assert result['stages']['encode']['active_seconds'] == 3.0
    assert result['stages']['encode']['completed_count'] == 1
    assert manager.job['updated_at'] == 'business activity'
    assert 'delivery_timing' not in manager.job and 'artifacts' not in manager.job


def test_overlaps_are_unioned_per_stage_and_never_reported_as_delivery(monkeypatch):
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    ticks = iter([0., 2., 8., 10.])
    monkeypatch.setattr(trace.time, 'monotonic', lambda: next(ticks))
    with trace.stage_span(manager, 'case', 3, 'encode'):
        with trace.stage_span(manager, 'case', 3, 'encode'):
            pass
    result = trace.summarize_trace(manager.job)
    assert result['stages']['encode']['active_seconds'] == 10.0
    assert result['stages']['encode']['completed_count'] == 2
    assert result['is_end_to_end_time'] is False and 'end_to_end_seconds' not in result


def test_exception_is_preserved_without_recording_sensitive_message():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    with pytest.raises(RuntimeError, match='PRIVATE'):
        with trace.stage_span(manager, 'case', 3, 'translation'):
            raise RuntimeError('PRIVATE prompt/API error')
    assert 'PRIVATE' not in str(manager.job)
    assert trace.summarize_trace(manager.job)['stages']['translation']['failed_count'] == 1


def test_replaced_generation_cannot_write_final_span_to_new_attempt():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    with trace.stage_span(manager, 'case', 3, 'encode'):
        manager.job['generation'] = 4
    summary = trace.summarize_trace(manager.job)
    assert summary['recorded_count'] == 0
    # The old diagnostic may close, while the current-generation encode
    # summary and all business state remain untouched.
    assert manager.job['performance_trace']['events'][0]['state'] == 'finished'


def test_replaced_source_token_and_diagnostic_write_error_are_nonfatal():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    with trace.stage_span(manager, 'case', 3, 'source_download', token='old'):
        pass
    assert 'performance_trace' not in manager.job
    def fail(job):
        raise OSError('private path')
    manager._save = fail
    with trace.stage_span(manager, 'case', 3, 'encode'):
        pass
    assert trace.summarize_trace(manager.job)['recorded_count'] == 0


def test_missing_legacy_and_malformed_records_stay_unknown_and_safe():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    assert all(x['active_seconds'] is None for x in trace.summarize_trace(manager.job)['stages'].values())
    manager.job['performance_trace'] = {'schema_version': 1, 'events': [None, {'stage': 'encode',
        'generation': 3, 'state': 'finished', 'clock_id': 'a'*32, 'mono_start': float('nan'), 'mono_end': 5.}]}
    summary = trace.summarize_trace(manager.job)
    assert summary['stages']['encode']['active_seconds'] is None
    assert summary['stages']['encode']['unfinished_count'] == 1
    assert '<script>' not in trace.render_report({**manager.job, 'id': '<script>alert(1)</script>'})


def test_reuse_and_event_capacity_do_not_forge_new_encode_time(monkeypatch):
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    monkeypatch.setattr(trace, 'MAX_EVENTS', 1)
    with trace.stage_span(manager, 'case', 3, 'assembly_check') as result:
        result['outcome'] = 'reused'
    with trace.stage_span(manager, 'case', 3, 'encode'):
        pass
    summary = trace.summarize_trace(manager.job)
    assert summary['truncated'] and summary['recorded_count'] == 1
    assert summary['stages']['assembly_check']['reused_count'] == 1
    assert summary['stages']['encode']['active_seconds'] is None


def test_process_restart_clocks_are_never_compared_as_one_interval():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    manager.job['performance_trace'] = {'schema_version': 1, 'events': [
        {'stage': 'encode', 'generation': 3, 'state': 'finished', 'clock_id': 'a'*32,
         'mono_start': 100., 'mono_end': 110.},
        {'stage': 'encode', 'generation': 3, 'state': 'finished', 'clock_id': 'b'*32,
         'mono_start': 1., 'mono_end': 4.},
    ]}
    assert trace.summarize_trace(manager.job)['stages']['encode']['active_seconds'] == 13.


def test_worker_that_handles_its_error_can_record_failure_without_raising():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    with trace.stage_span(manager, 'case', 3, 'translation') as result:
        result['state'] = 'error'
    row = trace.summarize_trace(manager.job)['stages']['translation']
    assert row['failed_count'] == 1 and row['completed_count'] == 0


def test_subtitle_to_burn_wait_is_labeled_as_mixed_wait_not_pure_review():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    manager.job['delivery_timing'] = {'schema_version': 1, 'subtitles_ready_at': '2026-10-15T00:00:00+00:00'}
    manager.job['exports']['burned_video'] = {'queued_at': '2026-10-15T00:01:00+00:00'}
    summary = trace.summarize_trace(manager.job)
    assert summary['first_subtitle_to_current_burn_request_seconds'] == 60.
    assert '纯审校' in summary['wait_note']


def test_dry_run_does_not_persist_real_execution_observations():
    from web import performance_trace_q17 as trace
    manager = MemoryManager()
    manager.job['options'] = {'dry_run': True}
    with trace.stage_span(manager, 'case', 3, 'download'):
        pass
    assert 'performance_trace' not in manager.job
