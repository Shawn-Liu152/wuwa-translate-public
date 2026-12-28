from pathlib import Path
import json
import pytest
from web import jobs
from web.private_cookie_store import PrivateCookieStore


@pytest.fixture
def task(tmp_path, monkeypatch):
    root = tmp_path/'tasks'
    root.mkdir()
    monkeypatch.setattr(jobs,'JOBS_ROOT',root)
    manager=jobs.JobManager(PrivateCookieStore(tmp_path/'cookies', legacy_jobs_root=root, enforce_os_acl=False))
    folder=root/'task123'
    folder.mkdir()
    for name,content in {'video.mp4':b'source','final.zh.burned.mp4':b'delivery','cover.webp':b'cover','final.zh.srt':b'1\n00:00:00,000 --> 00:00:01,000\nTest\n','paid.manifest.json':b'{}'}.items():
        (folder/name).write_bytes(content)
    manager._save({'id':'task123','created_at':jobs.now(),'updated_at':jobs.now(),'status':'completed','options':{},'generation':1,'logs':[],
        'artifacts':{'video':str(folder/'video.mp4'),'delivery_alias':str(folder/'final.zh.burned.mp4'),'thumbnail':str(folder/'cover.webp'),'final.zh.srt':str(folder/'final.zh.srt'),'manifest':str(folder/'paid.manifest.json')}})
    yield manager,folder
    manager.close()


def test_preview_is_read_only_and_preserves_alias_of_final_video(task):
    manager,folder=task
    before={p.name:p.read_bytes() for p in folder.iterdir() if p.is_file()}
    preview=manager.cleanup_preview('task123','video')
    assert [r['path'] for r in preview['remove']] == ['video.mp4']
    assert preview['remove_bytes']==6
    assert {'final.zh.burned.mp4','cover.webp','final.zh.srt'} <= {r['path'] for r in preview['keep']}
    assert before=={p.name:p.read_bytes() for p in folder.iterdir() if p.is_file()}
    result=manager.cleanup('task123','video',preview_fingerprint=preview['fingerprint'])
    assert result['removed']==['video']
    assert (folder/'final.zh.burned.mp4').read_bytes()==b'delivery'
    assert (folder/'cover.webp').exists()


def test_changed_preview_refuses_delete(task):
    manager,folder=task
    preview=manager.cleanup_preview('task123','video')
    (folder/'video.mp4').write_bytes(b'new version')
    with pytest.raises(ValueError,match='变化'):
        manager.cleanup('task123','video',preview_fingerprint=preview['fingerprint'])
    assert (folder/'video.mp4').read_bytes()==b'new version'


def test_preview_blocks_active_job_and_invalid_kind(task):
    manager,folder=task
    with pytest.raises(ValueError):manager.cleanup_preview('task123','all')
    payload=manager._load('task123');payload['status']='running';manager._save(payload)
    with pytest.raises(ValueError):manager.cleanup_preview('task123','technical')


def test_preview_refuses_external_artifact(task,tmp_path):
    manager,folder=task
    outside=tmp_path/'unrelated.mp4';outside.write_bytes(b'keep')
    payload=manager._load('task123');payload['artifacts']['video']=str(outside)
    manager._path('task123').write_text(json.dumps(payload),encoding='utf-8')
    with pytest.raises(ValueError):manager.cleanup_preview('task123','video')
    assert outside.read_bytes()==b'keep'
