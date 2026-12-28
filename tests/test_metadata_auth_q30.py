"""Metadata-stage access diagnostics preserve a fixed code, never private output."""
import io
import json
import pytest
from web import downloads

PRIVATE_URL='https://media.invalid/watch?signature=PRIVATE_SIGNED_VALUE'
PRIVATE_JSON=json.dumps({'id':'abcdefghijk','duration':80,
    'title':"Sign in to confirm you're not a bot",
    'formats':[{'url':PRIVATE_URL,'http_headers':{'Authorization':'PRIVATE_AUTH_VALUE'}}]})


def invoke(tmp_path,monkeypatch,output,*,returncode=1,authenticated=False):
    calls=[];emitted=[]
    class Process:
        def __init__(self,command,**kwargs):
            calls.append(command);self.stdout=io.StringIO(output);self.returncode=returncode
        def poll(self):return self.returncode
        def wait(self,timeout=None):return self.returncode
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    def run():
        return downloads.run_download('https://youtu.be/abcdefghijk',str(tmp_path/'out'),
            download_video=False,download_subtitles=False,download_thumbnail=False,
            cookies_from_browser='chrome' if authenticated else '',emit=emitted.append,
            clip_options={'clip_enabled':True,'clip_start_ms':10000,'clip_end_ms':20000})
    return run,calls,emitted


@pytest.mark.parametrize('authenticated',[False,True])
@pytest.mark.parametrize('prefix',['ERROR: ','ERROR: [youtube] abcdefghijk: '])
@pytest.mark.parametrize('has_json',[False,True])
def test_explicit_metadata_signin_survives_without_private_output(tmp_path,monkeypatch,authenticated,prefix,has_json):
    metadata=json.loads(PRIVATE_JSON);metadata['title']='Ordinary public title'
    output=(json.dumps(metadata)+'\n' if has_json else '')+prefix+"Sign in to confirm you're not a bot. "+PRIVATE_URL+' Authorization: PRIVATE_AUTH_VALUE\n'
    run,calls,emitted=invoke(tmp_path,monkeypatch,output,authenticated=authenticated)
    with pytest.raises(RuntimeError) as raised:run()
    assert getattr(raised.value,'error_code',None)=='youtube_auth_required'
    assert len(calls)==1 and '--dump-single-json' in calls[0]
    exposed=str(raised.value)+'\n'.join(emitted)+'\n'.join(p.read_text(encoding='utf-8') for p in (tmp_path/'out').rglob('*.json'))
    for private in ('PRIVATE_SIGNED_VALUE','PRIVATE_AUTH_VALUE','media.invalid','http_headers'):
        assert private not in exposed


@pytest.mark.parametrize('line',[
    'ERROR: HTTP Error 403', 'ERROR: HTTP Error 429: Too Many Requests',
    'ERROR: Signature extraction failed', 'WARNING: Sign in to confirm',
    'ERROR: unknown failure',
])
def test_metadata_without_explicit_signin_error_does_not_gain_auth_code(tmp_path,monkeypatch,line):
    run,calls,emitted=invoke(tmp_path,monkeypatch,PRIVATE_JSON+'\n'+line+'\n')
    with pytest.raises(RuntimeError) as raised:run()
    assert getattr(raised.value,'error_code','download_error')=='download_error'
    assert len(calls)==1
    assert 'PRIVATE_' not in str(raised.value)+'\n'.join(emitted)


def test_successful_metadata_title_is_not_an_auth_failure(tmp_path,monkeypatch):
    run,calls,emitted=invoke(tmp_path,monkeypatch,PRIVATE_JSON+'\n',returncode=0)
    assets=run()
    assert 'clip_scope' in assets and len(calls)==1
    assert 'PRIVATE_' not in '\n'.join(emitted)


def test_failed_metadata_does_not_surface_private_headers_as_unknown_error(tmp_path,monkeypatch):
    metadata=json.loads(PRIVATE_JSON);metadata['title']='Ordinary public title'
    run,calls,emitted=invoke(tmp_path,monkeypatch,json.dumps(metadata)+'\nERROR: unknown failure\n')
    with pytest.raises(RuntimeError) as raised:run()
    assert getattr(raised.value,'error_code','download_error')=='download_error'
    assert 'PRIVATE_' not in str(raised.value)+'\n'.join(emitted)
    assert 'http_headers' not in str(raised.value) and len(calls)==1


def test_successful_metadata_not_rejected_by_error_like_text(tmp_path,monkeypatch):
    run,calls,emitted=invoke(tmp_path,monkeypatch,
        PRIVATE_JSON+"\nERROR: Sign in to confirm you're not a bot.\n",returncode=0)
    assert 'clip_scope' in run() and len(calls)==1
    assert 'PRIVATE_' not in '\n'.join(emitted)


def test_optional_video_preflight_does_not_retry_after_explicit_signin(tmp_path,monkeypatch):
    calls=[];emitted=[]
    class Process:
        returncode=1
        def __init__(self,command,**kwargs):
            calls.append(command)
            self.stdout=io.StringIO("ERROR: [youtube] abcdefghijk: Sign in to confirm you're not a bot. "+PRIVATE_URL+'\n')
        def poll(self):return 1
        def wait(self,timeout=None):return 1
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    with pytest.raises(RuntimeError) as raised:
        downloads.run_download('https://youtu.be/abcdefghijk',str(tmp_path/'out'),
            download_video=True,download_subtitles=False,download_thumbnail=False,
            probe_storage_metadata=True,emit=emitted.append)
    assert getattr(raised.value,'error_code',None)=='youtube_auth_required'
    assert len(calls)==1 and '--dump-single-json' in calls[0]
    assert 'PRIVATE_SIGNED_VALUE' not in str(raised.value)+'\n'.join(emitted)
