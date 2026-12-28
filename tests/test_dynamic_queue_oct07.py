"""Synthetic delayed workers: scheduling evidence, not production speed claims."""
import json
import threading
import time

import pytest

from pipeline.batch_scheduler import reusable_results, run_dynamic_batches
from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.parser.srt_parser import Subtitle


def test_bounded_queue_replenishes_while_slow_batch_is_running():
    release = threading.Event()
    third_started = threading.Event()
    starts, completed, metrics = [], [], {}

    def worker(index, _):
        starts.append(index)
        if index == 0:
            assert release.wait(2)
        elif index == 2:
            third_started.set()
            release.set()
        else:
            time.sleep(0.01)
        return index

    run_dynamic_batches(range(7), worker, completed.append, max_workers=2,
                        check_cancel=lambda: None, metrics=metrics)
    assert third_started.is_set()
    assert completed.index(2) < completed.index(0) or completed.index(1) < completed.index(0)
    assert sorted(completed) == list(range(7))
    assert metrics['peak_inflight'] == 2
    assert metrics['submitted'] == metrics['completed'] == 7
    assert metrics['inflight'] == 0
    assert metrics['elapsed_seconds'] > 0


def test_fatal_error_stops_dispatch_and_waits_for_active_workers():
    active_started = threading.Event()
    settled = threading.Event()
    starts, metrics = [], {}

    def worker(index, _):
        starts.append(index)
        if index == 0:
            assert active_started.wait(2)
            raise RuntimeError('synthetic fatal')
        active_started.set()
        time.sleep(0.06)
        settled.set()
        return index

    with pytest.raises(RuntimeError, match='synthetic fatal'):
        run_dynamic_batches(range(30), worker, lambda _: None, max_workers=2,
                            check_cancel=lambda: None, metrics=metrics)
    assert settled.is_set()
    assert sorted(starts) == [0, 1]
    assert metrics['submitted'] == 2
    assert metrics['inflight'] == 0


def test_cancel_stops_replenishment_and_waits_for_existing_work():
    cancelled, settled = threading.Event(), threading.Event()
    starts, metrics = [], {}

    def worker(index, _):
        starts.append(index)
        cancelled.set()
        time.sleep(0.04)
        settled.set()
        return index

    def check():
        if cancelled.is_set():
            raise PipelineCancelled()

    with pytest.raises(PipelineCancelled):
        run_dynamic_batches(range(20), worker, lambda _: None, max_workers=1,
                            check_cancel=check, metrics=metrics)
    assert starts == [0]
    assert settled.is_set()


def test_ordinary_failed_result_releases_slot():
    results, metrics = [], {}
    run_dynamic_batches(range(5), lambda i, _: (i, None, ValueError()), results.append,
                        max_workers=2, check_cancel=lambda: None, metrics=metrics)
    assert len(results) == 5


def test_optional_longest_first_keeps_original_index_and_sequential_order():
    started = []
    run_dynamic_batches([1, 10, 2], lambda i, _: started.append(i), lambda _: None,
                        max_workers=2, check_cancel=lambda: None, metrics={}, priority=lambda n: n)
    assert started[:2] == [1, 2]
    started.clear()
    run_dynamic_batches([1, 10, 2], lambda i, _: started.append(i), lambda _: None,
                        max_workers=1, check_cancel=lambda: None, metrics={}, priority=lambda n: n)
    assert started == [0, 1, 2]


@pytest.mark.parametrize('value', [0, 9, True, '3', 1.5])
def test_parallelism_is_strict(value):
    with pytest.raises(ValueError):
        run_dynamic_batches([], lambda *_: None, lambda _: None,
                            max_workers=value, check_cancel=lambda: None, metrics={})


def test_cache_rejects_stale_sources_duplicates_and_extraneous_ids():
    batch = [Subtitle(1, 'a', 'b', 'Hello'), Subtitle(2, 'c', 'd', 'Goodbye')]
    one = {'id': 1, 'original': 'Hello', 'translated': '你好'}
    two = {'id': 2, 'original': 'Goodbye', 'translated': '再见'}
    assert reusable_results([two, one], batch, complete=True) == [one, two]
    assert reusable_results([one, {**two, 'original': 'Old'}], batch, complete=True) is None
    assert reusable_results([one, one, two], batch, complete=True) is None
    assert reusable_results([one, one, two], batch) == [two]
    assert reusable_results([one, two, {**one, 'id': 3}], batch, complete=True) is None


def _pipeline_fixture(tmp_path, monkeypatch):
    from pipeline import main
    from pipeline.translate.llm import TranslateResult
    from tests.test_cancellation import _minimal_pipeline
    _minimal_pipeline(monkeypatch)
    source, output, manifest = (tmp_path / name for name in ('source.srt', 'out.srt', 'manifest.json'))
    source.write_text('\n\n'.join(
        f'{i}\n00:00:{i:02d},000 --> 00:00:{i:02d},800\nLine {i}.' for i in range(1, 6)
    ), encoding='utf-8')
    calls = []

    class Translator:
        def translate(self, batch, **kwargs):
            calls.append([s.id for s in batch])
            time.sleep(0.01)
            return [TranslateResult(id=s.id, original=s.text, translated=f'译文{s.id}') for s in batch]

    monkeypatch.setattr(main, 'create_translator', lambda **_: Translator())
    args = dict(model='synthetic', api_key='synthetic', batch_size=1, dedupe=False,
                manifest_path=str(manifest), translation_parallelism=2)
    return main, source, output, manifest, calls, args


def test_pipeline_callback_and_resume_never_repeat_paid_batches(tmp_path, monkeypatch):
    main, source, output, manifest, calls, args = _pipeline_fixture(tmp_path, monkeypatch)
    thread = threading.get_ident()
    ready = []

    def callback(payload):
        assert threading.get_ident() == thread
        saved = json.loads(manifest.read_text(encoding='utf-8'))
        assert saved['batches'][payload['batch_id']]['state'] == 'success'
        assert [r.id for r in payload['results']] == payload['source_ids']
        ready.append(payload)

    assert main.run_pipeline(str(source), str(output), batch_ready_callback=callback, **args) == 0
    assert len(ready) == 5 and all(not p['restored'] for p in ready)
    calls.clear()
    ready.clear()
    assert main.run_pipeline(str(source), str(output), resume=True, batch_ready_callback=callback, **args) == 0
    assert calls == []
    assert len(ready) == 5 and all(p['restored'] for p in ready)
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    assert saved['metrics']['queue']['peak_inflight'] <= 2


def test_pipeline_partial_restores_only_current_source_and_no_failed_callback(tmp_path, monkeypatch):
    main, source, output, manifest, calls, args = _pipeline_fixture(tmp_path, monkeypatch)
    assert main.run_pipeline(str(source), str(output), **args) == 0
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    saved['batches']['2']['results'][0]['original'] = 'stale source'
    manifest.write_text(json.dumps(saved), encoding='utf-8')
    calls.clear()
    ready = []
    assert main.run_pipeline(str(source), str(output), resume=True, batch_ready_callback=ready.append, **args) == 0
    assert calls == [[3]]
    assert sum(not p['restored'] for p in ready) == 1


def test_callback_failure_propagates_and_prevents_remaining_dispatch(tmp_path, monkeypatch):
    main, source, output, manifest, calls, args = _pipeline_fixture(tmp_path, monkeypatch)
    args['translation_parallelism'] = 1

    def callback(_):
        raise RuntimeError('synthetic callback failure')

    with pytest.raises(RuntimeError, match='synthetic callback failure'):
        main.run_pipeline(str(source), str(output), batch_ready_callback=callback, **args)
    assert calls == [[1]]
    assert json.loads(manifest.read_text(encoding='utf-8'))['status'] == 'failed'


def test_authentication_error_does_not_drain_future_batches(tmp_path, monkeypatch):
    from pipeline.translate.llm import LLMAuthenticationError, TranslateResult
    main, source, output, manifest, calls, args = _pipeline_fixture(tmp_path, monkeypatch)
    second_started = threading.Event()
    settled = threading.Event()

    class Translator:
        def translate(self, batch, **kwargs):
            calls.append([s.id for s in batch])
            if batch[0].id == 1:
                assert second_started.wait(2)
                raise LLMAuthenticationError('synthetic 401')
            second_started.set()
            time.sleep(0.05)
            settled.set()
            return [TranslateResult(id=s.id, original=s.text, translated='译文') for s in batch]

    monkeypatch.setattr(main, 'create_translator', lambda **_: Translator())
    ready = []
    with pytest.raises(LLMAuthenticationError):
        main.run_pipeline(str(source), str(output), batch_ready_callback=ready.append, **args)
    assert sorted(calls) == [[1], [2]]
    assert settled.is_set()
    assert ready == []
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    assert saved['status'] == 'failed'
    assert saved['batches']['1']['state'] == 'success'
    assert saved['batches']['2']['state'] == 'pending'


def test_failed_incomplete_batch_never_notifies_ready(tmp_path, monkeypatch):
    main, source, output, manifest, calls, args = _pipeline_fixture(tmp_path, monkeypatch)

    class Translator:
        def translate(self, batch, **kwargs):
            calls.append([s.id for s in batch])
            return []

    monkeypatch.setattr(main, 'create_translator', lambda **_: Translator())
    ready = []
    assert main.run_pipeline(str(source), str(output), batch_ready_callback=ready.append, **args) == 2
    assert ready == []
    assert not output.exists()


def test_complete_paid_pending_results_resume_without_permission_probe(tmp_path, monkeypatch):
    main, source, output, manifest, calls, args = _pipeline_fixture(tmp_path, monkeypatch)
    assert main.run_pipeline(str(source),str(output),**args)==0
    saved=json.loads(manifest.read_text(encoding='utf-8'))
    for batch in saved['batches'].values():
        batch['state']='pending'
    saved['status']='cancelled'
    manifest.write_text(json.dumps(saved),encoding='utf-8')
    class ExpiredTranslator:
        def preflight(self):
            pytest.fail('Complete paid results must not require an API permission check')
        def translate(self,*a,**k):
            pytest.fail('Complete paid results must not be translated again')
    monkeypatch.setattr(main,'create_translator',lambda **_:ExpiredTranslator())
    callbacks=[]
    assert main.run_pipeline(str(source),str(output),resume=True,
        batch_ready_callback=callbacks.append,**args)==0
    assert len(callbacks)==len(saved['batches']) and all(x['restored'] for x in callbacks)
