"""Concrete sign-in failures retain the existing safe public help code."""
import io
import json
import logging
import pytest
from web import downloads


@pytest.mark.parametrize('upstream,expected',[
    ("ERROR: Sign in to confirm you're not a bot. https://private.invalid/?sig=hidden",'youtube_auth_required'),
    ('ERROR: Sign in to confirm you’re not a bot.','youtube_auth_required'),
    ('ERROR: HTTP Error 403','download_error'),
    ('ERROR: Signature extraction failed','download_error'),
    ('ERROR: HTTP Error 429: Too Many Requests','download_error'),
])
def test_only_explicit_signin_has_typed_public_code(tmp_path,monkeypatch,upstream,expected):
    class Process:
        returncode=1
        def __init__(self,*args,**kwargs):self.stdout=io.StringIO(upstream+'\n')
        def poll(self):return 1
        def wait(self,timeout=None):return 1
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    with pytest.raises(RuntimeError) as raised:
        downloads.run_download('https://youtu.be/abcdefghijk',str(tmp_path/'out'),
            download_video=False,download_subtitles=False,download_thumbnail=True)
    assert getattr(raised.value,'error_code','download_error')==expected
    assert 'private.invalid' not in str(raised.value) and 'hidden' not in str(raised.value)


@pytest.mark.parametrize('authenticated',[False,True])
def test_signin_with_or_without_cookie_has_same_code(tmp_path,monkeypatch,authenticated):
    class Process:
        returncode=1
        def __init__(self,*args,**kwargs):self.stdout=io.StringIO("ERROR: Sign in to confirm you're not a bot.\n")
        def poll(self):return 1
        def wait(self,timeout=None):return 1
    monkeypatch.setattr(downloads.subprocess,'Popen',Process)
    with pytest.raises(RuntimeError) as raised:
        downloads.run_download('https://youtu.be/abcdefghijk',str(tmp_path/'out'),
            download_video=False,download_subtitles=False,download_thumbnail=True,
            cookies_from_browser='chrome' if authenticated else '')
    assert getattr(raised.value,'error_code',None)=='youtube_auth_required'
    if authenticated:assert '仍拒绝当前 Cookie' in str(raised.value)

