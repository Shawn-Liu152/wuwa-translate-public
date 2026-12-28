"""Offline reproductions of the October 19 real-task transport failures."""
import httpx
import io
import os
import pytest

from web import range_media as media


def test_cdn_redirect_preserves_closed_range_without_forwarding_credentials(monkeypatch):
    requests=[];clients=[]
    real_client=httpx.Client
    def respond(request):
        requests.append(request)
        if len(requests)==1:
            return httpx.Response(302,headers={
                'Location':'https://r2.fixture.googlevideo.com/video?signature=fixture-redirect',
                'Set-Cookie':'redirect-secret=fixture-cookie; Domain=.fixture.googlevideo.com; Path=/'})
        return httpx.Response(206,content=b'12345678',headers={
            'Content-Range':'bytes 0-7/8','Content-Length':'8'})
    def client(**kwargs):
        clients.append(dict(kwargs))
        kwargs.pop('proxy',None)
        return real_client(transport=httpx.MockTransport(respond),**kwargs)
    monkeypatch.setattr(media.httpx,'Client',client)
    original_headers={'Cookie':'fixture-private','Authorization':'Bearer fixture-private',
        'Proxy-Authorization':'fixture-proxy-private','X-Private-Token':'fixture-private',
        'User-Agent':'fixture-agent'}
    source=media.HttpMediaSource('video',
        'https://r1.fixture.googlevideo.com/video?signature=fixture-origin',8,'fixture',headers=original_headers)
    control=media._Control(None,None,64)
    cache=media.ClosedRangeCache(source,control,proxy='http://fixture.proxy.invalid:1234',workers=1,prefetch=0)
    try:
        assert cache.get(0)==b'12345678'
    finally:
        control.stop.set();cache.close()
    assert len(requests)==2 and control.requests==2
    assert all(request.headers['Range']=='bytes=0-7' for request in requests)
    assert requests[0].headers['Cookie']=='fixture-private'
    assert all(name not in requests[1].headers for name in
        ('Cookie','Authorization','Proxy-Authorization','X-Private-Token'))
    assert requests[1].headers['User-Agent']=='fixture-agent'
    assert original_headers['Cookie']=='fixture-private'
    assert all(c['proxy']=='http://fixture.proxy.invalid:1234' and c['follow_redirects'] is False
        and c['trust_env'] is False for c in clients)


@pytest.mark.parametrize('location',[
    'http://r2.fixture.googlevideo.com/video','https://127.0.0.1/private',
    'https://r2.googlevideo.com.evil.invalid/private','https://googlevideo.com'+'@'+'evil.invalid/private',
    'https://user:password'+'@'+'r2.googlevideo.com/private','https://r2.googlevideo.com:444/private',
    'file:///private','https://[invalid-ipv6', 'https://r2.googlevideo.com:not-a-port/private',
])
def test_redirect_rejects_unsafe_destination_before_request(monkeypatch,location):
    calls=[];real_client=httpx.Client
    def respond(request):
        calls.append(request)
        return httpx.Response(302,headers={'Location':location})
    monkeypatch.setattr(media.httpx,'Client',lambda **kw:real_client(
        transport=httpx.MockTransport(respond),**kw))
    control=media._Control(None,None,32)
    source=media.HttpMediaSource('video','https://r1.fixture.googlevideo.com/v',8,'fixture')
    cache=media.ClosedRangeCache(source,control,workers=1,prefetch=0)
    try:
        with pytest.raises(media.RangeMediaError) as caught:cache.get(0)
    finally:
        control.stop.set();cache.close()
    assert caught.value.error_code=='range_redirect_invalid'
    assert len(calls)==1 and location not in str(caught.value)


def test_redirect_loop_is_bounded_without_reading_any_body(monkeypatch):
    calls=[];real_client=httpx.Client
    def respond(request):
        calls.append(request)
        return httpx.Response(302,headers={'Location':'/same'})
    monkeypatch.setattr(media.httpx,'Client',lambda **kw:real_client(
        transport=httpx.MockTransport(respond),**kw))
    control=media._Control(None,None,32)
    cache=media.ClosedRangeCache(media.HttpMediaSource('video',
        'https://r1.fixture.googlevideo.com/same',8,'fixture'),control,workers=1,prefetch=0)
    try:
        with pytest.raises(media.RangeMediaError) as caught:cache.get(0)
    finally:
        control.stop.set();cache.close()
    assert caught.value.error_code=='range_redirect_limit'
    assert len(calls)==3 and control.transferred==0


def test_local_relay_probe_and_ffmpeg_do_not_inherit_proxy_environment(monkeypatch):
    captured=[]
    for name in ('HTTP_PROXY','HTTPS_PROXY','ALL_PROXY','WS_PROXY','WSS_PROXY'):
        monkeypatch.setenv(name,'http://fixture.proxy.invalid:1234')
    monkeypatch.setenv('NO_PROXY','fixture.invalid')
    monkeypatch.setenv('CUDA_VISIBLE_DEVICES','0')
    class Process:
        returncode=0
        def __init__(self,command,**kwargs):
            captured.append(kwargs)
            self.stdout=io.StringIO('out_time_us=1000000\n')
            self.stderr=io.StringIO('')
        def poll(self):return 0
        def communicate(self,timeout=None):return '{"format":{"duration":"1"}}',''
        def wait(self,timeout=None):return 0
    monkeypatch.setattr(media.subprocess,'Popen',Process)
    control=media._Control(None,None,32)
    assert media._private_probe(['ffprobe','http://127.0.0.1/fixture'],control)['format']['duration']=='1'
    assert media._run_clip_ffmpeg(['ffmpeg','http://127.0.0.1/fixture'],control,None,1)[0]==0
    assert len(captured)==2
    for options in captured:
        assert 'env' in options, 'A loopback-only media subprocess must receive its own environment'
        env=options['env']
        assert not any(k.lower() in {'http_proxy','https_proxy','all_proxy','ws_proxy','wss_proxy'} for k in env)
        assert env['NO_PROXY']=='127.0.0.1,localhost'
        assert env['CUDA_VISIBLE_DEVICES']=='0'
    assert os.environ['HTTPS_PROXY']=='http://fixture.proxy.invalid:1234'
    assert os.environ['NO_PROXY']=='fixture.invalid'
