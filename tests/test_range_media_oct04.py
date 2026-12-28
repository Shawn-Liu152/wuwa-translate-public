import io
import threading
import json
import re
import shutil
import subprocess
import logging
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path
import pytest
import httpx
from pipeline.pipeline_manifest import PipelineCancelled
from pipeline.subtitle_burner import EncoderChoice
from web import range_media as media


def info():
    return {'id':'video123','duration':60,'http_headers':{'Cookie':'private-cookie'},'formats':[
        {'format_id':'v','url':'https://r1.test.googlevideo.com/videoplayback?signature=private-signature',
         'filesize':media.BLOCK_BYTES*16,'protocol':'https','ext':'mp4','vcodec':'avc1.123','acodec':'none',
         'width':1280,'height':720,'fps':60,'tbr':2040},
        {'format_id':'a','url':'https://r2.test.googlevideo.com/videoplayback?signature=private-audio',
         'filesize':media.BLOCK_BYTES,'protocol':'https','ext':'m4a','vcodec':'none','acodec':'mp4a.40.2','tbr':128}]}


class Response:
    def __init__(self, headers, code=206, truncate=False):
        self.status_code=code; self.request_headers=headers
        a,b=map(int,headers['Range'].removeprefix('bytes=').split('-'))
        self.length=b-a+1; self.truncate=truncate
        self.headers={'content-range':f'bytes {a}-{b}/{media.BLOCK_BYTES*16}', 'content-length':str(self.length)}
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def iter_bytes(self,chunk_size=65536):
        yield b'x'*(self.length-1 if self.truncate else self.length)


class Client:
    calls=[]; status=206; truncate=False
    def __init__(self,**kwargs): self.cookies=httpx.Cookies()
    def __enter__(self): return self
    def __exit__(self,*args): pass
    def stream(self,method,url,headers):
        type(self).calls.append(headers)
        return Response(headers,type(self).status,type(self).truncate)


@pytest.fixture
def cache(monkeypatch):
    Client.calls=[]; Client.status=206; Client.truncate=False
    monkeypatch.setattr(media.httpx,'Client',Client)
    control=media._Control(None,None,100*1024**2)
    source=media.select_http_mp4_sources(info(),720)['video']
    result=media.ClosedRangeCache(source,control,workers=1,max_blocks=2,prefetch=0)
    yield result
    control.stop.set(); result.close()


def test_selected_sources_exclude_live_and_fragmented_protocol():
    assert set(media.select_http_mp4_sources(info(),720))=={'video','audio'}
    value=info(); value['is_live']=True
    assert media.select_http_mp4_sources(value,720) is None
    value=info(); value['formats'][0]['protocol']='m3u8_native'
    assert media.select_http_mp4_sources(value,720) is None
    value=info(); value['formats'][0]['url']='http://127.0.0.1/private'
    assert media.select_http_mp4_sources(value,720) is None
    value=info(); value['formats'][0]['url']='http://r1.test.googlevideo.com/private'
    value['formats'][0]['protocol']='http'
    assert media.select_http_mp4_sources(value,720) is None


def test_closed_four_mb_ranges_and_bounded_lru(cache):
    for index in range(5): assert len(cache.get(index))==media.BLOCK_BYTES
    assert len(cache.cache)<=2
    assert all(header['Range'].split('-')[1] for header in Client.calls)
    assert Client.calls[0]['Range']==f'bytes=0-{media.BLOCK_BYTES-1}'
    assert 'private-cookie' not in repr(cache.source)
    assert 'private-signature' not in repr(cache.source)


def test_ignored_range_200_is_rejected(cache):
    Client.status=200
    with pytest.raises(media.RangeMediaError) as caught: cache.get(0)
    assert caught.value.error_code=='range_not_supported' and len(Client.calls)==1


def test_short_range_body_is_rejected(cache):
    Client.truncate=True
    with pytest.raises(media.RangeMediaError) as caught: cache.get(0)
    assert caught.value.error_code=='range_response_invalid'


def test_transfer_budget_and_cancel_are_real(cache):
    cache.control.max_bytes=100
    with pytest.raises(media.RangeMediaError) as caught: cache.get(0)
    assert caught.value.error_code=='range_transfer_limit'
    cache.control.cancel_check=lambda:True
    with pytest.raises(PipelineCancelled): cache.get(1)


def test_network_retry_is_finite_and_safe(cache,monkeypatch):
    count=[]
    def failed(*a,**kw):
        count.append(1); raise httpx.ConnectTimeout('private-signature secret URL')
    monkeypatch.setattr(Client,'stream',failed)
    with pytest.raises(media.RangeMediaError) as caught: cache.get(0)
    assert len(count)==3 and caught.value.error_code=='range_network_failed'
    assert 'private-signature' not in str(caught.value)


def test_pending_queue_is_bounded_and_cancellable(cache,monkeypatch):
    started=threading.Event(); release=threading.Event()
    def blocked(index): started.set(); release.wait(2); return b'x'*media.BLOCK_BYTES
    monkeypatch.setattr(cache,'_download',blocked)
    try:
        for index in range(cache.max_pending): cache._submit(index)
        assert started.wait(1)
        with pytest.raises(media.RangeMediaError) as caught: cache._submit(cache.max_pending)
        assert caught.value.error_code=='range_queue_limit'
        assert len(cache.pending)==cache.max_pending
    finally: release.set()


def test_storage_guard_failure_stops_before_request(cache):
    def failed(): raise RuntimeError('quota failure')
    cache.control.storage_guard=failed
    with pytest.raises(RuntimeError,match='quota failure'): cache.get(0)
    assert Client.calls==[]


def test_unsupported_protocol_returns_none_without_partial(tmp_path):
    value=info(); value['formats'][0]['protocol']='http_dash_segments'
    assert media.try_download_range_clip(value,tmp_path/'clip.mp4',1,4) is None
    assert list(tmp_path.iterdir())==[]


def test_high_level_publishes_verified_clip_and_safe_metrics(monkeypatch,tmp_path):
    class Relay:
        def __init__(self,*a,**kw): pass
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def url(self,name): return 'http://127.0.0.1/owned/'+name
    monkeypatch.setattr(media,'_Relay',Relay)
    monkeypatch.setattr(media,'_probe_source_duration',lambda *a:60)
    monkeypatch.setattr(media,'select_encoder',lambda *a,**kw:EncoderChoice('libx264',False))
    commands=[]
    def render(command,control,emit,expected):
        commands.append(command); Path(command[-1]).write_bytes(b'verified media')
        return 0,'',3
    monkeypatch.setattr(media,'_run_clip_ffmpeg',render)
    monkeypatch.setattr(media,'_probe_output',lambda *a:{'format':{'duration':'3'},'streams':[
        {'codec_type':'video','start_time':'0','width':1280,'height':720},{'codec_type':'audio','start_time':'0'}]})
    result=media.try_download_range_clip(info(),tmp_path/'clip.mp4',1,4)
    assert result.video_path.is_file() and result.duration_seconds==3
    assert 'private-signature' not in str(result.safe_metrics)
    assert all('private-signature' not in arg for arg in commands[0])
    assert commands[0][commands[0].index('-ss')+1]=='1.0'


@pytest.mark.parametrize('invalid_field',['duration','start_time'])
def test_nonfinite_probe_cannot_publish_clip(monkeypatch,tmp_path,invalid_field):
    class Relay:
        def __init__(self,*a,**kw): pass
        def __enter__(self): return self
        def __exit__(self,*a): pass
        def url(self,name): return 'http://127.0.0.1/owned/'+name
    monkeypatch.setattr(media,'_Relay',Relay)
    monkeypatch.setattr(media,'_probe_source_duration',lambda *a:60)
    monkeypatch.setattr(media,'select_encoder',lambda *a,**kw:EncoderChoice('libx264',False))
    def render(command,*a): Path(command[-1]).write_bytes(b'partial'); return 0,'',3
    monkeypatch.setattr(media,'_run_clip_ffmpeg',render)
    probe={'format':{'duration':'3'},'streams':[
        {'codec_type':'video','start_time':'0','width':1280,'height':720},
        {'codec_type':'audio','start_time':'0'}]}
    if invalid_field=='duration': probe['format']['duration']='nan'
    else: probe['streams'][0]['start_time']='nan'
    monkeypatch.setattr(media,'_probe_output',lambda *a:probe)
    with pytest.raises(media.RangeMediaError) as caught:
        media.try_download_range_clip(info(),tmp_path/'clip.mp4',1,4)
    assert caught.value.error_code=='range_output_invalid'
    assert not (tmp_path/'clip.mp4').exists() and caught.value.partial_path.is_file()


def test_storage_writes_are_coalesced_across_chunk_checks():
    calls=[]
    control=media._Control(None,lambda:calls.append(1),1000)
    for _ in range(100): control.check()
    assert len(calls)==1


def test_private_http_logs_never_emit_signed_urls_or_headers(caplog):
    caplog.set_level(logging.DEBUG)
    with media._private_http_logging():
        logging.getLogger('httpx').info('GET https://r1.googlevideo.com/?signature=private-signature')
        logging.getLogger('httpcore.http11').debug('headers Cookie: private-cookie')
    logging.getLogger('httpx').info('unrelated public request')
    assert 'private-signature' not in caplog.text and 'private-cookie' not in caplog.text
    assert 'unrelated public request' in caplog.text


def test_cancellation_terminates_actual_owned_ffmpeg(monkeypatch):
    ffmpeg=shutil.which('ffmpeg')
    if not ffmpeg: pytest.skip('local FFmpeg unavailable')
    processes=[]; original=media.subprocess.Popen
    def tracked(*a,**kw):
        process=original(*a,**kw); processes.append(process); return process
    monkeypatch.setattr(media.subprocess,'Popen',tracked)
    checks=[]
    def cancel(): checks.append(1); return len(checks)>1
    control=media._Control(cancel,None,1024)
    command=[ffmpeg,'-nostdin','-hide_banner','-loglevel','error','-re',
        '-f','lavfi','-i','color=size=320x180:rate=30','-progress','pipe:1','-f','null','-']
    with pytest.raises(PipelineCancelled):
        media._run_clip_ffmpeg(command,control,None,100)
    assert processes and all(p.poll() is not None for p in processes)


def test_real_ffmpeg_precise_clip_via_closed_range_relay(monkeypatch,tmp_path,caplog):
    caplog.set_level(logging.DEBUG)
    ffmpeg=shutil.which('ffmpeg'); ffprobe=shutil.which('ffprobe')
    if not ffmpeg or not ffprobe: pytest.skip('local FFmpeg tools unavailable')
    source=tmp_path/'synthetic.mp4'
    generated=subprocess.run([ffmpeg,'-nostdin','-hide_banner','-loglevel','error','-y',
        '-f','lavfi','-i','testsrc2=size=320x180:rate=30','-f','lavfi','-i','sine=frequency=440:sample_rate=48000',
        '-t','6','-c:v','libx264','-preset','ultrafast','-pix_fmt','yuv420p','-c:a','aac',str(source)],
        capture_output=True,timeout=15)
    assert generated.returncode==0
    payload=source.read_bytes(); upstream_ranges=[]
    class Handler(BaseHTTPRequestHandler):
        def log_message(self,*args): pass
        def do_GET(self):
            value=self.headers.get('Range',''); upstream_ranges.append(value)
            match=re.fullmatch(r'bytes=(\d+)-(\d+)',value)
            if not match: self.send_error(416); return
            a,b=map(int,match.groups()); data=payload[a:b+1]
            self.send_response(206); self.send_header('Content-Length',str(len(data)))
            self.send_header('Content-Range',f'bytes {a}-{b}/{len(payload)}'); self.end_headers(); self.wfile.write(data)
    server=ThreadingHTTPServer(('127.0.0.1',0),Handler); server.daemon_threads=True
    thread=threading.Thread(target=server.serve_forever,daemon=True); thread.start()
    # Production origin validation is separately asserted above. This synthetic
    # fixture overrides only selection to exercise transport/FFmpeg offline.
    selected={'video':media.HttpMediaSource('video',f'http://127.0.0.1:{server.server_port}/source?signature=fixture-private-signature',
        len(payload),'combined',headers={'Cookie':'fixture-private-cookie'},width=320,height=180,fps=30,tbr=600,contains_audio=True)}
    monkeypatch.setattr(media,'select_http_mp4_sources',lambda *a:selected)
    monkeypatch.setattr(media,'select_encoder',lambda *a,**kw:EncoderChoice('libx264',False))
    try:
        result=media.try_download_range_clip({},tmp_path/'clip.mp4',1.25,4.75,
            ffmpeg_path=ffmpeg,ffprobe_path=ffprobe,max_output_bytes=2*1024**2,max_transfer_bytes=16*1024**2)
        assert abs(result.duration_seconds-3.5)<.1
        assert result.video_path.is_file() and upstream_ranges
        assert all(re.fullmatch(r'bytes=\d+-\d+',r) for r in upstream_ranges)
        receipt=json.loads((tmp_path/'clip.mp4.range-media.json').read_text(encoding='utf-8'))
        assert receipt['credentials_saved'] is False and receipt['receipt_saved'] is True
        assert 'fixture-private-signature' not in caplog.text and 'fixture-private-cookie' not in caplog.text
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=1)
