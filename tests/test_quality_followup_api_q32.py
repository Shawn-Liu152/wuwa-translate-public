import copy
import json
import pytest
from tests.test_web_api import api_client, _create_ready_job
from tests.test_quality_followup_q32 import view, risks


def test_followup_api_is_readonly_and_uses_wall_seconds(api_client, monkeypatch):
    client, manager, root = api_client
    job = _create_ready_job(client)
    job.update(status='completed')
    manager._save(job)
    current=view()
    monkeypatch.setattr(manager, '_subtitle_edit_context', lambda job: None)
    monkeypatch.setattr(manager, '_subtitle_edit_view', lambda job, context: copy.deepcopy(current))
    monkeypatch.setattr(manager, 'risks', lambda job_id: risks(current))
    monkeypatch.setattr(manager, '_collect_available_metrics', lambda *a: {'round1':{'wall_seconds':200,'elapsed_seconds':9000}})
    before=(root/job['id']/'job.json').read_bytes()
    response=client.get(f"/api/jobs/{job['id']}/quality-followup")
    assert response.status_code == 200, response.text
    plan=response.json()
    assert plan['budget']['allowed_seconds'] == 30
    assert 2 in plan['selected_ids']
    assert plan['automatic_submission'] is False
    assert (root/job['id']/'job.json').read_bytes() == before
    assert client.get(f"/api/jobs/{job['id']}/quality-followup?budget_ratio=nan").status_code == 422
    assert client.get(f"/api/jobs/{job['id']}/quality-followup?max_units=1000").status_code == 422


def test_cost_unknown_is_public_without_rewriting_paid_metrics(api_client):
    client, manager, root=api_client
    job=_create_ready_job(client)
    job['options']['model']='qwen3.8-flash'
    manager._save(job)
    path=root/job['id']/'final.zh.pipeline.metrics.json'
    path.write_text(json.dumps({'round1':{'cost':0.0,'tokens_in':300,'tokens_out':20}}),encoding='utf-8')
    before=path.read_bytes()
    metrics=manager._collect_available_metrics(job['id'])
    assert metrics['round1']['cost'] is None
    assert metrics['round1']['cost_status'] == 'unknown'
    assert path.read_bytes() == before


def test_legacy_completed_job_public_detail_summary_and_list_normalize_cost_readonly(api_client):
    client,manager,root=api_client
    job=_create_ready_job(client)
    job.update(status='completed',metrics={
        'round1':{'cost':0,'tokens_in':100,'tokens_out':10,'pricing':{'estimable':True,'amount':0}},
        'round2':{'cost':0,'tokens_in':100,'tokens_out':10,
                  'request_stats':{'usage_incomplete':True},'pricing':{'estimable':True,'amount':0}}})
    job['options'].update(model='qwen3.8-flash',round2_model='deepseek-v4-flash')
    manager._save(job)
    path=root/job['id']/'job.json';before=path.read_bytes()
    for route in (f"/api/jobs/{job['id']}",f"/api/jobs/{job['id']}?summary=true",'/api/jobs'):
        response=client.get(route);assert response.status_code==200,response.text
        body=response.json()
        if isinstance(body,list):body=next(x for x in body if x['id']==job['id'])
        for stage in ('round1','round2'):
            metrics=body['metrics'][stage]
            assert metrics['cost'] is None
            assert metrics['cost_status']=='unknown'
            assert metrics['pricing']['estimable'] is False
            assert metrics['pricing']['amount'] is None
    assert path.read_bytes()==before
    assert manager._load(job['id'])['metrics']['round1']['cost']==0


@pytest.mark.parametrize('current,saved,expected',[
    ('absent',200,30), (400,200,60), (None,200,30), (0,200,0), ('absent',None,None),
])
def test_followup_reads_saved_wall_after_organizing_actual_artifact_layout(api_client,current,saved,expected):
    client,manager,root=api_client
    job=_create_ready_job(client);workspace=root/job['id'];process=workspace/'过程文件';process.mkdir()
    for name,text in (
        ('final.zh.en.union.final.srt','1\n00:00:01,000 --> 00:00:02,000\nI did not go.\n'),
        ('final.round2.zh.srt','1\n00:00:01,000 --> 00:00:02,000\n我没有去\n')):
        path=process/name;path.write_text(text,encoding='utf-8');job['artifacts'][name]=str(path.relative_to(workspace))
    moved=process/'final.zh.pipeline.metrics.json'
    moved.write_text(json.dumps({'round1':{'wall_seconds':saved,'elapsed_seconds':9999}}),encoding='utf-8')
    job['artifacts'][moved.name]=str(moved.relative_to(workspace))
    job.update(status='completed',metrics={'round1':{'wall_seconds':saved,'elapsed_seconds':9999}})
    manager._save(job)
    if current!='absent':
        (workspace/moved.name).write_text(json.dumps({'round1':{'wall_seconds':current}}),encoding='utf-8')
    tracked=[workspace/'job.json',moved,process/'final.zh.en.union.final.srt',process/'final.round2.zh.srt']
    before={path:path.read_bytes() for path in tracked}
    response=client.get(f"/api/jobs/{job['id']}/quality-followup")
    assert response.status_code==200,response.text
    plan=response.json();assert plan['budget']['allowed_seconds']==expected
    assert all(path.read_bytes()==value for path,value in before.items())
    assert not (workspace/'final.zh.subtitle-edits.json').exists()
    assert not (workspace/'final.reviewed.zh.srt').exists()


@pytest.mark.parametrize('invalid',[True,-1,'200'])
def test_invalid_current_wall_is_rejected_instead_of_hidden_by_saved_wall(api_client,monkeypatch,invalid):
    client,manager,root=api_client;job=_create_ready_job(client)
    job.update(status='completed',metrics={'round1':{'wall_seconds':200}});manager._save(job)
    monkeypatch.setattr(manager,'_subtitle_edit_context',lambda job:None)
    monkeypatch.setattr(manager,'_subtitle_edit_view',lambda *a:view())
    monkeypatch.setattr(manager,'risks',lambda job_id:risks(view()))
    monkeypatch.setattr(manager,'_collect_available_metrics',lambda *a:{'round1':{'wall_seconds':invalid}})
    assert client.get(f"/api/jobs/{job['id']}/quality-followup").status_code==422
