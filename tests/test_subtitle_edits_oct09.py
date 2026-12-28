"""Offline regressions for explicitly authorized AI batch corrections."""
import copy
import json
from pathlib import Path

import pytest

from tests.test_web_jobs import manager, _write_job
from pipeline import subtitle_edits as edits
from pipeline.parser.srt_parser import Subtitle, save_srt


@pytest.fixture
def case(manager, tmp_path, monkeypatch):
    job = _write_job(manager, tmp_path, status='completed')
    root = Path(job['workspace'])
    source = root / 'final.zh.en.union.final.srt'
    automatic = root / 'final.round2.zh.srt'
    final = root / 'final.zh.srt'
    save_srt(str(source), [Subtitle(1,'00:00:00,000','00:00:02,000','A sword.'),
                           Subtitle(2,'00:00:02,000','00:00:04,000','Hello.')])
    translated = [Subtitle(1,'00:00:00,000','00:00:02,000','一把迅刀'),
                  Subtitle(2,'00:00:02,000','00:00:04,000','你好')]
    save_srt(str(automatic), translated)
    save_srt(str(final), translated)
    job['artifacts'] = {p.name: str(p) for p in (source, automatic, final)}
    manager._save(job)
    monkeypatch.setattr(manager, '_remember_review_edit', lambda *a,**k: pytest.fail('TM called'))
    return manager, job, root


def request(view, **changes):
    row = view['items'][0]
    body = {k:view[k] for k in ('generation','canonical_source_sha256','automatic_translation_sha256','edit_version')}
    body.update(authorization='ai_batch_edit', items=[{
        'source_id':row['source_id'], 'source_sha256':row['source_sha256'],
        'expected_text':row['effective_text'], 'text':'一把剑', 'reason':'Sword未指定迅刀武器类别'}])
    body.update(changes)
    return body


def test_nonrisk_edit_preserves_automatic_source_and_tm(case):
    manager, job, root = case
    originals = {p.name:p.read_bytes() for p in root.glob('*.srt')}
    before = manager.subtitles(job['id'])
    result = manager.bulk_update_subtitles(job['id'], request(before))
    assert result['changed_ids'] == [1] and result['edit_version'] == 1
    assert result['items'][0]['automatic_text'] == '一把迅刀'
    assert result['items'][0]['effective_text'] == '一把剑'
    assert result['items'][0]['risk_keys'] == []
    assert manager.risks(job['id']) == []
    assert manager._load(job['id'])['generation'] == before['generation']
    assert all((root/name).read_bytes() == value for name,value in originals.items())
    state = json.loads((root/'final.zh.subtitle-edits.json').read_text(encoding='utf-8'))
    assert state['history'][0]['before'] == '一把迅刀'
    assert state['history'][0]['after'] == '一把剑'
    assert state['history'][0]['actor'] == 'Codex AI'
    assert state['history'][0]['origin'] == 'AI'
    assert state['history'][0]['human_gold'] is False
    assert '一把剑' in (root/'final.reviewed.zh.srt').read_text(encoding='utf-8-sig')


@pytest.mark.parametrize('field,value', [('generation',999),('canonical_source_sha256','stale'),
    ('automatic_translation_sha256','stale'),('edit_version',999)])
def test_stale_binding_rejects_whole_batch(case, field, value):
    manager, job, root = case
    body = request(manager.subtitles(job['id']))
    body[field] = value
    with pytest.raises(edits.EditConflict):
        manager.bulk_update_subtitles(job['id'], body)
    assert not (root/'final.zh.subtitle-edits.json').exists()
    assert not (root/'final.reviewed.zh.srt').exists()


@pytest.mark.parametrize('change', ['source_sha256','expected_text','missing_id'])
def test_stale_item_rejects_entire_batch(case, change):
    manager, job, root = case
    body=request(manager.subtitles(job['id']))
    item=copy.deepcopy(body['items'][0])
    item['source_id']=2
    item[change if change!='missing_id' else 'source_id']='stale' if change!='missing_id' else 999
    body['items'].append(item)
    with pytest.raises(edits.EditConflict):
        manager.bulk_update_subtitles(job['id'], body)
    assert not (root/'final.zh.subtitle-edits.json').exists()


def test_duplicate_missing_reason_or_unauthorized_rejected(case):
    manager, job, root = case
    base=request(manager.subtitles(job['id']))
    invalid=[{**base,'items':base['items']*2}, {**base,'authorization':'human'},
             {**base,'items':[{**base['items'][0],'reason':''}]},
             {**base,'items':[{**base['items'][0],'state':'verified'}]}]
    for body in invalid:
        with pytest.raises(ValueError):
            manager.bulk_update_subtitles(job['id'], body)
    assert not (root/'final.zh.subtitle-edits.json').exists()


def test_noop_has_no_audit_or_version_change(case):
    manager, job, root=case
    body=request(manager.subtitles(job['id']))
    body['items'][0]['text']=body['items'][0]['expected_text']
    result=manager.bulk_update_subtitles(job['id'],body)
    assert result['edit_version']==0 and result['changed_ids']==[]
    assert not (root/'final.zh.subtitle-edits.json').exists()


def test_override_survives_risk_rebuild_without_approving_risk(case):
    manager, job, root=case
    manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    manager._write_reviewed_srt(manager._load(job['id']), [
        {'subtitle_id':1,'state':'resolved','manual_text':'错误风险覆盖'},
        {'subtitle_id':2,'state':'review','review_required':True,'manual_text':'未批准'}])
    text=(root/'final.reviewed.zh.srt').read_text(encoding='utf-8-sig')
    assert '一把剑' in text and '错误风险覆盖' not in text and '未批准' not in text


def test_state_write_failure_does_not_publish(case,monkeypatch):
    manager,job,root=case
    def fail(*args): raise OSError('disk failure')
    monkeypatch.setattr(edits,'atomic_state',fail)
    with pytest.raises(OSError):
        manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    assert not (root/'final.zh.subtitle-edits.json').exists()
    assert not (root/'final.reviewed.zh.srt').exists()


def test_committed_sidecar_recovers_after_publish_failure(case,monkeypatch):
    manager,job,root=case
    original=edits.os.replace
    def fail_reviewed(src,dst):
        if Path(dst).name=='final.reviewed.zh.srt': raise OSError('publish failure')
        return original(src,dst)
    monkeypatch.setattr(edits.os,'replace',fail_reviewed)
    with pytest.raises(OSError):
        manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    assert (root/'final.zh.subtitle-edits.json').exists()
    monkeypatch.setattr(edits.os,'replace',original)
    result=manager.subtitles(job['id'])
    assert result['edit_version']==1
    assert result['items'][0]['effective_text']=='一把剑'
    assert '一把剑' in (root/'final.reviewed.zh.srt').read_text(encoding='utf-8-sig')


def test_old_request_after_edit_is_conflict(case):
    manager,job,root=case
    body=request(manager.subtitles(job['id']))
    manager.bulk_update_subtitles(job['id'],body)
    with pytest.raises(edits.EditConflict):manager.bulk_update_subtitles(job['id'],body)


def test_read_current_edits_does_not_touch_job_or_audit(case):
    manager,job,root=case
    manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    files=[root/'job.json',root/'final.zh.subtitle-edits.json',root/'final.reviewed.zh.srt']
    before=[(p.read_bytes(),p.stat().st_mtime_ns) for p in files]
    manager.subtitles(job['id'])
    assert before==[(p.read_bytes(),p.stat().st_mtime_ns) for p in files]


def test_changed_text_only_changes_its_local_segment_fingerprint(case):
    from pipeline.media_segments import ProcessingSegment, segment_input_fingerprint
    from pipeline.parser.srt_parser import parse_srt
    from web.segment_delivery import cut_display
    manager,job,root=case
    video=root/'synthetic-video.mp4'
    video.write_bytes(b'offline media identity')
    segments=[ProcessingSegment(1,0,2,(1,)),ProcessingSegment(2,2,4,(1,))]
    def fingerprints(source):
        result=[]
        for s in segments:
            local=root/f'segment-{s.index}.srt'
            cut_display(source,local,s.start_seconds,s.end_seconds)
            # cut_display renumbers local display IDs; bind that exact output.
            actual=ProcessingSegment(s.index,s.start_seconds,s.end_seconds,tuple(r.id for r in parse_srt(str(local))))
            result.append(segment_input_fingerprint(video,local,actual,generation='content-cache-v1'))
        return result
    before=fingerprints(root/'final.zh.srt')
    manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    after=fingerprints(root/'final.reviewed.zh.srt')
    assert before[0]!=after[0] and before[1]==after[1]


def test_api_reports_conflict_and_invalid_batch(case,monkeypatch):
    from fastapi import HTTPException
    from web import app as api
    manager,job,root=case
    monkeypatch.setattr(api,'manager',manager)
    view=api.subtitles(job['id'])
    body=request(view)
    with pytest.raises(HTTPException) as caught:
        api.bulk_update_subtitles(job['id'],{**body,'edit_version':99})
    assert caught.value.status_code==409
    with pytest.raises(HTTPException) as caught:
        api.bulk_update_subtitles(job['id'],{**body,'items':body['items']*2})
    assert caught.value.status_code==422


def test_ai_edit_does_not_clear_actual_unresolved_risk(case):
    from pipeline.risk_queue_store import save_generated_risks
    manager,job,root=case
    risk=root/'final.zh.risk.generated.json'
    save_generated_risks(str(risk),[{'key':'unresolved-risk','subtitle_id':1,
        'source_text':'A sword.','translated':'一把迅刀','review_required':True,
        'state':'review','reasons':['unknown_entity:UnknownPerson']}])
    job['artifacts'][risk.name]=str(risk)
    manager._save(job)
    before=risk.read_bytes()
    original_state=manager.risks(job['id'])[0]['state']
    view=manager.subtitles(job['id'])
    manager.bulk_update_subtitles(job['id'],request(view))
    assert risk.read_bytes()==before
    pending=manager.risks(job['id'])[0]
    assert pending['review_required'] is True and pending['state']==original_state
    assert pending['state'] not in {'resolved','verified','auto_resolved'}
    assert not manager._review_gate_cleared(manager._load(job['id']))


def test_display_validation_failure_has_no_authoritative_edit(case,monkeypatch):
    from pipeline.postprocess import validate
    manager,job,root=case
    def fail(rows):raise ValueError('invalid display')
    monkeypatch.setattr(validate,'validate_display_cues',fail)
    with pytest.raises(ValueError):
        manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    assert not (root/'final.zh.subtitle-edits.json').exists()


def test_source_changed_during_render_rejected_before_commit(case,monkeypatch):
    from pipeline.parser import srt_parser
    manager,job,root=case
    body=request(manager.subtitles(job['id']))
    actual=srt_parser.save_srt
    def change_source(path,rows):
        actual(path,rows)
        if '.tmp' in str(path):
            source=root/'final.zh.en.union.final.srt'
            source.write_text(source.read_text(encoding='utf-8-sig').replace('A sword.','A blade.'),encoding='utf-8')
    monkeypatch.setattr(srt_parser,'save_srt',change_source)
    with pytest.raises(edits.EditConflict):manager.bulk_update_subtitles(job['id'],body)
    assert not (root/'final.zh.subtitle-edits.json').exists()


@pytest.mark.parametrize('text', ['第一句\n\n第二句', '第一句\n \n第二句',
    '第一句\x00第二句', '第一句\r第二句', '1\n00:00:00,000 --> 00:00:01,000\n伪字幕'])
def test_invalid_multiline_or_srt_structure_rejected_before_commit(case,text):
    manager,job,root=case
    body=request(manager.subtitles(job['id']))
    body['items'][0]['text']=text
    with pytest.raises(ValueError):manager.bulk_update_subtitles(job['id'],body)
    assert not (root/'final.zh.subtitle-edits.json').exists()


def test_normal_multiline_roundtrips_without_loss(case):
    from pipeline.parser.srt_parser import parse_srt
    manager,job,root=case
    body=request(manager.subtitles(job['id']))
    body['items'][0]['text']='第一句\n第二句'
    manager.bulk_update_subtitles(job['id'],body)
    rows=parse_srt(str(root/'final.reviewed.zh.srt'))
    assert [(r.id,r.start,r.end,r.text) for r in rows]==[
        (1,'00:00:00,000','00:00:02,000','第一句\n第二句'),
        (2,'00:00:02,000','00:00:04,000','你好')]


def test_roundtrip_corruption_is_rejected_before_sidecar(case,monkeypatch):
    from pipeline.parser import srt_parser
    manager,job,root=case
    body=request(manager.subtitles(job['id']))
    actual=srt_parser.save_srt
    def corrupt(path,rows):
        actual(path,rows)
        if '.tmp' in str(path):
            p=Path(path)
            p.write_text(p.read_text(encoding='utf-8-sig').replace('一把剑','缺失'),encoding='utf-8')
    monkeypatch.setattr(srt_parser,'save_srt',corrupt)
    with pytest.raises(ValueError):manager.bulk_update_subtitles(job['id'],body)
    assert not (root/'final.zh.subtitle-edits.json').exists()


def test_clip_publish_failure_blocks_delivery_and_recovers(case,monkeypatch):
    from pipeline.parser.srt_parser import parse_srt
    manager,job,root=case
    job['options'].update(clip_enabled=True,clip_start_ms=1000,clip_end_ms=3000)
    manager._save(job)
    actual=edits.os.replace
    def fail_clip(src,dst):
        if Path(dst).name=='final.reviewed.clip.zh.srt':raise OSError('clip publish failed')
        return actual(src,dst)
    monkeypatch.setattr(edits.os,'replace',fail_clip)
    with pytest.raises(OSError):manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    assert not manager._subtitle_edits_current(manager._load(job['id']))
    monkeypatch.setattr(edits.os,'replace',actual)
    manager.subtitles(job['id'])
    assert manager._subtitle_edits_current(manager._load(job['id']))
    rows=parse_srt(str(root/'final.reviewed.clip.zh.srt'))
    assert [(r.start,r.end,r.text) for r in rows]==[
        ('00:00:00,000','00:00:01,000','一把剑'),
        ('00:00:01,000','00:00:02,000','你好')]


def test_committed_unmaterialized_edits_block_real_download_api(case,monkeypatch):
    from pipeline import media_timeline
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda *a, **k: 4000)
    from fastapi.testclient import TestClient
    from web import app as api
    import secrets
    manager,job,root=case
    manager._write_reviewed_srt(manager._load(job['id']),[])
    job=manager._load(job['id'])
    video=root/'source-video.mp4'; video.write_bytes(b'synthetic original')
    output=root/'final.zh.burned.mp4';output.write_bytes(b'synthetic delivered')
    job['artifacts'].update(video=str(video),**{output.name:str(output)})
    job['artifacts']['final.part01.mp4']=str(output)
    job['options'].update(dry_run=False,segment_pipeline=True,segment_seconds=300,max_part_gb=16)
    job['delivery_status']='deliverable'
    fingerprint=manager._burn_job_fingerprint(job,video,root/'final.reviewed.zh.srt')
    stat=output.stat()
    job['exports']={'burned_video':{'status':'completed','input_fingerprint':fingerprint},
        'video_parts':{'status':'completed','input_fingerprint':fingerprint,'max_bytes':16_000_000_000,
            'parts':[{'artifact':'final.part01.mp4','file_signature':[stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns]}]}}
    manager._save(job)
    assert manager._burn_export_current(job)
    monkeypatch.setattr(api,'manager',manager)
    session,bootstrap,csrf=[secrets.token_urlsafe(32) for _ in range(3)]
    api.configure_local_access(session_token=session,bootstrap_token=bootstrap,csrf_token=csrf,
                               launch_challenge=secrets.token_urlsafe(32))
    with TestClient(api.app) as client:
        started=client.post('/api/session/bootstrap',headers={'origin':'http://testserver','X-Subtitle-Bootstrap':bootstrap})
        assert started.status_code==200
        client.headers['X-Subtitle-CSRF']=csrf
        client.headers['X-Subtitle-Proof']=started.json()['proof_token']
        url=f'/api/jobs/{job["id"]}/artifacts/final.zh.burned.mp4'
        assert client.get(url).status_code==200
        part_url=f'/api/jobs/{job["id"]}/artifacts/final.part01.mp4'
        assert client.get(part_url).status_code==200
        actual=edits.os.replace
        def fail_publish(src,dst):
            if Path(dst).name=='final.reviewed.zh.srt':raise OSError('publish failed')
            return actual(src,dst)
        monkeypatch.setattr(edits.os,'replace',fail_publish)
        with pytest.raises(OSError):manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
        # No subtitles GET: download itself must reject the old artifact.
        assert client.get(url).status_code==404
        assert client.get(part_url).status_code==404
        assert client.post(url+'/download-ticket').status_code==404
        assert not manager._burn_export_current(manager._load(job['id']))
        assert not manager._video_parts_current(manager._load(job['id']))
        assert client.post(f'/api/jobs/{job["id"]}/exports/burned-video').status_code==409
        with pytest.raises(ValueError):manager._burn_job_fingerprint(manager._load(job['id']),video,root/'final.reviewed.zh.srt')
        monkeypatch.setattr(edits.os,'replace',actual)
        manager.subtitles(job['id'])
        assert client.get(url).status_code==404  # Existing video still carries old text.
        # A new synthetic delivered version is current until the source changes.
        current=manager._load(job['id'])
        new_fingerprint=manager._burn_job_fingerprint(current,video,root/'final.reviewed.zh.srt')
        current['exports']['burned_video']['input_fingerprint']=new_fingerprint
        current['exports']['video_parts']['input_fingerprint']=new_fingerprint
        manager._save(current)
        assert client.get(url).status_code==200
        source=root/'final.zh.en.union.final.srt'
        source.write_text(source.read_text(encoding='utf-8-sig').replace('A sword.','A blade.'),encoding='utf-8')
        assert client.get(url).status_code==404
        assert client.get(part_url).status_code==404
