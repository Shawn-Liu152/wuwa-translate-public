from pathlib import Path
import pytest
from pipeline.parser.srt_parser import Subtitle, save_srt
from tests.test_web_jobs import manager, _write_job
from tests.test_subtitle_edits_oct09 import case, request


def completed(manager, tmp_path):
    job = _write_job(manager, tmp_path, status='completed', dry_run=False)
    root = Path(job['workspace'])
    video, srt, output = root/'source.mp4', root/'final.zh.srt', root/'final.zh.burned.mp4'
    video.write_bytes(b'old media')
    save_srt(str(srt), [Subtitle(1,'00:00:00,000','00:00:02,000','保留文字')])
    output.write_bytes(b'old completed video')
    job.update(delivery_status='deliverable', burn_review_ready=True)
    job['artifacts'] = {'video':str(video),srt.name:str(srt),output.name:str(output)}
    job['exports'] = {'burned_video': {'status':'completed',
        'input_fingerprint':manager._burn_job_fingerprint(job,video,srt)}}
    manager._save(job)
    return job, video, srt, output


@pytest.mark.parametrize('bound', [None,1000])
def test_same_hash_old_export_cannot_be_current_or_downloaded(manager,tmp_path,monkeypatch,bound):
    from pipeline import media_timeline
    job,video,srt,output=completed(manager,tmp_path)
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:bound)
    assert not manager._burn_export_current(job)
    with pytest.raises(FileNotFoundError):
        manager.artifact_path(job['id'],output.name)
    assert output.read_bytes()==b'old completed video'


@pytest.mark.parametrize('bound', [None,1000])
def test_same_hash_old_export_request_cannot_reuse(manager,tmp_path,monkeypatch,bound):
    from pipeline import media_timeline
    job,video,srt,output=completed(manager,tmp_path)
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:bound)
    monkeypatch.setattr(manager,'risks',lambda *a:[])
    monkeypatch.setattr(manager,'_submit_burn',lambda *a:pytest.fail('queued invalid cached inputs'))
    with pytest.raises(ValueError,match='媒体|时长'):
        manager.request_burned_video(job['id'])
    assert output.read_bytes()==b'old completed video'


def test_valid_export_probes_once_per_media_version(manager,tmp_path,monkeypatch):
    from pipeline import media_timeline
    job,video,srt,output=completed(manager,tmp_path)
    calls=[]
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:calls.append(a) or 3000)
    for _ in range(5): assert manager._burn_export_current(job)
    assert len(calls)==1
    video.write_bytes(b'changed media version')
    assert not manager._burn_export_current(job)
    assert len(calls)==2


@pytest.mark.parametrize('bound', [None,1000])
def test_hash_current_ai_materialization_cannot_bypass_media(case,monkeypatch,bound):
    from pipeline import media_timeline
    manager,job,root=case
    manager.bulk_update_subtitles(job['id'],request(manager.subtitles(job['id'])))
    job=manager._load(job['id'])
    video=root/'source.mp4'; video.write_bytes(b'existing media')
    job['artifacts']['video']=str(video)
    manager._save(job)
    before=(root/'final.reviewed.zh.srt').read_bytes()
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:bound)
    assert not manager._subtitle_edits_current(job)
    with pytest.raises(FileNotFoundError):
        manager.artifact_path(job['id'],'final.reviewed.zh.srt')
    assert (root/'final.reviewed.zh.srt').read_bytes()==before


@pytest.mark.parametrize('bound', [None,1000])
def test_parts_same_hash_cannot_bypass_media(manager,tmp_path,monkeypatch,bound):
    from pipeline import media_timeline
    job,video,srt,output=completed(manager,tmp_path)
    job['options'].update(segment_pipeline=True,max_part_gb=16)
    fingerprint=manager._burn_job_fingerprint(job,video,srt)
    job['exports']['burned_video']['input_fingerprint']=fingerprint
    stat=output.stat()
    job['artifacts']['final.part01.mp4']=str(output)
    job['exports']['video_parts']={'status':'completed','input_fingerprint':fingerprint,
        'max_bytes':16000000000,'parts':[{'artifact':'final.part01.mp4',
        'file_signature':[stat.st_size,stat.st_mtime_ns,stat.st_ctime_ns]}]}
    manager._save(job)
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:bound)
    assert not manager._video_parts_current(job)
    with pytest.raises(FileNotFoundError):manager.artifact_path(job['id'],'final.part01.mp4')


def test_unknown_probe_short_backoff_recovers_and_generation_invalidates(manager,tmp_path,monkeypatch):
    from pipeline import media_timeline
    from web import jobs
    job,video,srt,output=completed(manager,tmp_path)
    clock=[100.0]; calls=[]; bounds=[None,3000,3000]
    monkeypatch.setattr(jobs.time,'monotonic',lambda:clock[0])
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:calls.append(a) or bounds.pop(0))
    for _ in range(5):assert not manager._burn_export_current(job)
    assert len(calls)==1
    clock[0]+=3.1
    assert manager._burn_export_current(job)
    assert len(calls)==2
    job['generation']+=1
    assert manager._burn_export_current(job)
    assert len(calls)==3


def test_old_prepared_receipt_needs_local_pts_coverage(manager,tmp_path,monkeypatch):
    from pipeline import media_timeline, subtitle_burner as burner
    job,video,srt,output=completed(manager,tmp_path)
    job['options'].update(clip_enabled=True,clip_start_ms=5000,clip_end_ms=7000)
    job['artifacts']['final.clip.zh.srt']=str(srt)
    monkeypatch.setattr(manager,'_burn_media_spec',lambda *a:(video,burner.MediaTrim(5,2),b'bound receipt'))
    job['exports']['burned_video']['input_fingerprint']=manager._burn_job_fingerprint(job,video,srt)
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:7000)
    monkeypatch.setattr(burner,'_probe_video',lambda *a:(1920,1080,7))
    def truncated(*a,**k):raise burner.BurnError('burn_input_missing')
    monkeypatch.setattr(burner,'_validate_trim_media',truncated)
    assert not manager._burn_export_current(job)
