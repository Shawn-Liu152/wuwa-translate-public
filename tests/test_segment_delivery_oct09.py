"""Lifecycle tests: real media coverage is independently checked by media tests."""
import hashlib
import json
from pathlib import Path
from concurrent.futures import Future
import pytest
from pipeline import subtitle_burner as burner
from web import jobs
from web import segment_delivery as segments
from web.private_cookie_store import PrivateCookieStore


@pytest.fixture
def setup(tmp_path,monkeypatch):
    root=tmp_path/'jobs'; root.mkdir()
    monkeypatch.setattr(jobs,'JOBS_ROOT',root)
    manager=jobs.JobManager(PrivateCookieStore(tmp_path/'cookies',legacy_jobs_root=root,enforce_os_acl=False))
    workspace=root/'segment-case'; workspace.mkdir()
    video=workspace/'video.mp4';video.write_bytes(b'synthetic source')
    subtitle=workspace/'final.zh.srt'
    subtitle.write_text('1\n00:00:00,000 --> 00:00:01,000\n你好\n\n2\n00:05:00,000 --> 00:05:01,000\n再见\n',encoding='utf-8')
    manager._save({'id':workspace.name,'workspace':str(workspace),'generation':2,
        'status':'completed','delivery_status':'deliverable','created_at':jobs.now(),'updated_at':jobs.now(),
        'inputs':{},'options':{'segment_pipeline':True,'segment_seconds':300,'max_part_gb':16},
        'artifacts':{'video':str(video),'final.zh.srt':str(subtitle)},'logs':[]})
    monkeypatch.setattr(manager,'_storage_preflight',lambda *a,**kw:{})
    monkeypatch.setattr(burner,'check_burn_capability',lambda:burner.BurnCapability(True,None,None,'ffmpeg','ffprobe',None))
    monkeypatch.setattr(burner,'_probe_video',lambda *a:(1920,1080,600.0))
    from pipeline import media_timeline
    monkeypatch.setattr(media_timeline,'probe_media_duration_ms',lambda *a,**k:600000)
    calls=[]
    def render(request,**kwargs):
        calls.append(request)
        if kwargs['cancel_check']():raise burner.BurnError('burn_cancelled')
        request.output_path.write_bytes(request.subtitle_path.read_bytes()+b'video')
        return burner.BurnResult(request.output_path,'synthetic',request.trim.duration_seconds)
    monkeypatch.setattr(burner,'burn_subtitles',render)
    def concat(paths,out,**kwargs):out.write_bytes(b''.join(p.read_bytes() for p in paths));return {'completed':True}
    monkeypatch.setattr(segments,'concat_segments',concat)
    def split(source,dest,**kwargs):
        dest.mkdir();(dest/'part001.mp4').write_bytes(source.read_bytes())
        return {'parts':[{'file':'part001.mp4'}]}
    monkeypatch.setattr(segments,'split_by_size',split)
    monkeypatch.setattr(manager,'_submit_burn',lambda *a:None)
    yield manager,workspace,video,subtitle,calls
    manager.close()


def run_final(manager,video,subtitle):
    manager.request_burned_video('segment-case')
    fingerprint=manager._load('segment-case')['exports']['burned_video']['input_fingerprint']
    manager._run_segmented_video('segment-case',fingerprint,video,subtitle)
    return manager.get('segment-case')


def test_final_registers_size_parts_and_current_delivery(setup):
    manager,workspace,video,subtitle,calls=setup
    result=run_final(manager,video,subtitle)
    assert result['exports']['burned_video']['status']=='completed'
    assert result['video_parts_current'] and result['burned_video_current']
    assert len(calls)==2 and all(x.concat_safe for x in calls)
    assert [r.trim.start_seconds for r in calls]==[0,300]
    assert manager.artifact_path('segment-case','final.part01.mp4').is_file()


def test_rewrite_invalidates_all_download_aliases(setup):
    manager,workspace,video,subtitle,calls=setup
    result=run_final(manager,video,subtitle)
    job=manager._load('segment-case')
    job['artifacts']['alias.mp4']=job['artifacts']['final.part01.mp4']
    manager._save(job)
    subtitle.write_text(subtitle.read_text(encoding='utf-8').replace('你好','您好'),encoding='utf-8')
    assert not manager.get('segment-case')['burned_video_current']
    for name in ['final.part01.mp4','alias.mp4','final.zh.burned.mp4']:
        with pytest.raises(FileNotFoundError):manager.artifact_path('segment-case',name)


def test_only_changed_segment_reencodes(setup):
    manager,workspace,video,subtitle,calls=setup
    run_final(manager,video,subtitle)
    calls.clear()
    subtitle.write_text(subtitle.read_text(encoding='utf-8').replace('你好','您好'),encoding='utf-8')
    result=run_final(manager,video,subtitle)
    assert result['burned_video_current'] and len(calls)==1
    assert calls[0].trim.start_seconds==0


def test_failed_assembly_preserves_reusable_segments(setup,monkeypatch):
    manager,workspace,video,subtitle,calls=setup
    monkeypatch.setattr(segments,'concat_segments',lambda *a,**k:(_ for _ in ()).throw(RuntimeError('synthetic failure')))
    result=run_final(manager,video,subtitle)
    assert result['exports']['burned_video']['status']=='failed'
    assert 'final.part01.mp4' not in result['artifacts']
    assert len(list((workspace/'segment-delivery').glob('segment-*.mp4')))==2


def test_part_signature_change_blocks_current(setup):
    manager,workspace,video,subtitle,calls=setup
    run_final(manager,video,subtitle)
    part=manager.artifact_path('segment-case','final.part01.mp4')
    part.write_bytes(b'changed')
    assert not manager.get('segment-case')['burned_video_current']


def test_profile_change_invalidates_fingerprint_cache(setup):
    manager,workspace,video,subtitle,calls=setup
    run_final(manager,video,subtitle)
    job=manager._load('segment-case');job['options']['burn_profile']='fast';manager._save(job)
    assert not manager.get('segment-case')['burned_video_current']


def test_old_generation_cannot_encode(setup):
    manager,workspace,video,subtitle,calls=setup
    with pytest.raises(burner.BurnError):
        manager._encode_segment('segment-case',1,manager._load('segment-case'),video,None,1,0,300,subtitle)
    assert not calls


def test_prepared_range_and_clip_offset(setup,monkeypatch):
    manager,workspace,video,subtitle,calls=setup
    job=manager._load('segment-case');job['options'].update(clip_enabled=True,clip_start_ms=2100000)
    zero=workspace/'zero.srt';segments.cut_display(subtitle,zero,0,300)
    manager._encode_segment('segment-case',2,job,video,burner.MediaTrim(4.5,600),1,2100,2400,zero)
    assert calls[0].trim.start_seconds==4.5
    assert calls[0].trim.duration_seconds==300


def test_review_candidate_never_queues_encoding(setup,monkeypatch):
    manager,workspace,video,subtitle,calls=setup
    job=manager._load('segment-case');job['options']['burn_after_translation']=True;manager._save(job)
    submitted=[]
    monkeypatch.setattr(manager.burn_pool,'submit',lambda *a:submitted.append(a))
    manager._early_segment_ready('segment-case',2,{'candidate_only':True,'index':0,'start_seconds':0,
        'end_seconds':300,'final_srt_path':str(subtitle),'subtitle_sha256':hashlib.sha256(subtitle.read_bytes()).hexdigest(),
        'review_required':True})
    assert not submitted
    assert manager._load('segment-case')['exports']['processing_segments']['items'][0]['status']=='review'


def test_segment_estimate_uses_duration_and_actual_staging():
    info={'source_bytes':13_000_000_000,'source_staged':False,'staging_copy_required':False,
          'width':1920,'height':1080}
    estimate=segments.segment_storage_estimate(info,26_000,900)
    assert estimate.additional_bytes==900_000_000
    info['staging_copy_required']=True
    assert segments.segment_storage_estimate(info,26_000,900).additional_bytes==13_900_000_000
