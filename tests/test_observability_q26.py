"""Regression evidence for the real probe and cross-generation diagnostic gaps."""
import copy
import json
import threading
import pytest


class Manager:
    def __init__(self):
        self.lock=threading.RLock()
        self.job={'id':'case','generation':3,'status':'running','updated_at':'real-progress',
                  'exports':{'source_video':{'token':'same-source'}},'logs':[]}
    def _load(self, job_id):return copy.deepcopy(self.job)
    def _save(self, job):self.job=copy.deepcopy(job)


def test_download_history_closes_after_translation_generation_advance(monkeypatch):
    from web import performance_trace_q17 as trace
    manager=Manager();ticks=iter([10.,14.])
    monkeypatch.setattr(trace.time,'monotonic',lambda:next(ticks))
    with trace.stage_span(manager,'case',3,'download'):
        manager.job['generation']=4
    event=manager.job['performance_trace']['events'][0]
    assert event['generation']==3 and event['state']=='finished' and event['mono_end']==14.
    result=trace.summarize_trace(manager.job)
    assert result['stages']['download']['active_seconds']==4.
    assert result['stages']['download']['scope']=='job_source_preparation'
    assert manager.job['updated_at']=='real-progress' and manager.job['status']=='running'
    assert result['is_end_to_end_time'] is False


def test_source_span_uses_current_token_across_translation_generations(monkeypatch):
    from web import performance_trace_q17 as trace
    manager=Manager();manager.job['generation']=4;ticks=iter([20.,23.])
    monkeypatch.setattr(trace.time,'monotonic',lambda:next(ticks))
    with trace.stage_span(manager,'case',3,'source_download',token='same-source'):
        pass
    event=manager.job['performance_trace']['events'][0]
    assert event['generation']==3 and event['source_token']=='same-source'
    summary=trace.summarize_trace(manager.job)
    assert summary['stages']['source_download']['active_seconds']==3.
    assert summary['stages']['source_download']['scope']=='current_source_token'


def test_replaced_source_closes_own_history_but_is_not_current_media_time():
    from web import performance_trace_q17 as trace
    manager=Manager()
    with trace.stage_span(manager,'case',3,'source_download',token='same-source'):
        manager.job['exports']['source_video']['token']='replacement'
    assert manager.job['performance_trace']['events'][0]['state']=='finished'
    assert trace.summarize_trace(manager.job)['stages']['source_download']['active_seconds'] is None


def test_old_encode_closes_only_its_row_and_stays_out_of_current_summary():
    from web import performance_trace_q17 as trace
    manager=Manager()
    with trace.stage_span(manager,'case',3,'encode'):
        manager.job['generation']=4
        with trace.stage_span(manager,'case',4,'encode'):
            pass
    events=manager.job['performance_trace']['events']
    assert len(events)==2 and len({x['id'] for x in events})==2
    assert all(x['state']=='finished' for x in events)
    assert trace.summarize_trace(manager.job)['stages']['encode']['completed_count']==1


def test_changed_history_identity_cannot_be_overwritten_by_finalizer():
    from web import performance_trace_q17 as trace
    manager=Manager()
    with trace.stage_span(manager,'case',3,'download'):
        manager.job['performance_trace']['events'][0]['generation']=4
    assert manager.job['performance_trace']['events'][0]['state']=='running'


def test_stale_worker_can_close_own_diagnostic_but_cannot_heartbeat():
    from web.worker_runtime import WorkerRuntime
    manager=Manager();worker=WorkerRuntime(manager,'case',3,'download')
    assert worker.pulse()
    manager.job['generation']=4;before=copy.deepcopy(manager.job)
    assert not worker.pulse() and manager.job==before
    worker.finish()
    row=manager.job['worker_runtime']['download']
    assert row['state']=='finished' and row['generation']==3
    assert manager.job['updated_at']=='real-progress' and manager.job['logs']==[]


class ProbeProcess:
    def __init__(self, output='{}', code=1, before_return=None):
        self.output=output;self.returncode=code;self.before_return=before_return
    def communicate(self, **kwargs):
        if self.before_return:self.before_return()
        return self.output,None
    def poll(self):return self.returncode
    def wait(self, **kwargs):return self.returncode


def test_probe_preserves_relay_failure_arriving_during_communicate(monkeypatch):
    from web import range_media as media
    control=media._Control(None,None,1024)
    process=ProbeProcess(before_return=lambda:control.fail(media.RangeMediaError('range_not_supported')))
    monkeypatch.setattr(media.subprocess,'Popen',lambda *a,**kw:process)
    with pytest.raises(media.RangeMediaError) as caught:media._private_probe(['synthetic-probe'],control)
    assert caught.value.error_code=='range_not_supported'


@pytest.mark.parametrize('output,code,expected',[
    ('{}',1,'range_probe_nonzero'),
    ('x'*65537,0,'range_probe_output_limit'),
    ('secret-signed-url-invalid-json',0,'range_probe_json_invalid'),
    ('[]',0,'range_probe_json_invalid'),
],ids=['nonzero','oversize','invalid-json','array-json'])
def test_probe_subcauses_are_fixed_safe_codes(monkeypatch,output,code,expected):
    from web import range_media as media
    monkeypatch.setattr(media.subprocess,'Popen',lambda *a,**kw:ProbeProcess(output,code))
    with pytest.raises(media.RangeMediaError) as caught:
        media._private_probe(['synthetic-secret-command'],media._Control(None,None,1024))
    assert caught.value.error_code==expected
    assert 'secret' not in str(caught.value)


@pytest.mark.parametrize('value',[{}, {'format':{}}, {'format':{'duration':'N/A'}},
    {'format':{'duration':'nan'}},{'format':{'duration':'inf'}},{'format':{'duration':'0'}},
    {'format':{'duration':'-1'}}])
def test_source_duration_invalid_has_specific_safe_cause(monkeypatch,value):
    from web import range_media as media
    monkeypatch.setattr(media,'_private_probe',lambda *a:value)
    with pytest.raises(media.RangeMediaError) as caught:
        media._probe_source_duration('synthetic','secret-local-url',media._Control(None,None,1024))
    assert caught.value.error_code=='range_source_duration_invalid' and 'secret' not in str(caught.value)


def test_valid_duration_and_probe_still_work_without_any_network(monkeypatch):
    from web import range_media as media
    monkeypatch.setattr(media.subprocess,'Popen',lambda *a,**kw:ProbeProcess('{"format":{"duration":"504.0"}}',0))
    assert media._probe_source_duration('synthetic','unused',media._Control(None,None,1024))==504.
