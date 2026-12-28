import hashlib
import os
from pathlib import Path
import pytest

from web.media_fingerprint import MediaFingerprintCache


def test_cache_avoids_video_reread_and_preserves_legacy_digest_after_subtitle_edit(tmp_path, monkeypatch):
    video, subtitle = tmp_path / "video.mp4", tmp_path / "final.zh.srt"
    video.write_bytes(b"source bytes")
    subtitle.write_bytes(b"original subtitles")
    cache, prefix = MediaFingerprintCache(), b"style\0h264-policy-v1\0"
    calls, original = [], Path.open
    def opened(path, *args, **kwargs):
        if path == video and args and args[0] == "rb":
            calls.append(path)
        return original(path, *args, **kwargs)
    monkeypatch.setattr(Path, "open", opened)
    def expected(source, text):
        return "sha256:" + hashlib.sha256(prefix + source + b"\0" + text + b"\0").hexdigest()
    first = cache.fingerprint(video, subtitle, prefix)
    assert first == expected(b"source bytes", b"original subtitles")
    assert cache.fingerprint(video, subtitle, prefix) == first
    subtitle.write_bytes(b"edited subtitles")
    assert cache.fingerprint(video, subtitle, prefix) == expected(b"source bytes", b"edited subtitles")
    assert len(calls) == 1
    # Same size and mtime cannot hide replacement or another version's bytes.
    stamp = video.stat()
    replacement = tmp_path / "replacement.mp4"
    replacement.write_bytes(b"edited bytes")
    os.utime(replacement, ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    os.replace(replacement, video)
    assert cache.fingerprint(video, subtitle, prefix) == expected(b"edited bytes", b"edited subtitles")
    assert len(calls) == 2


def test_in_place_same_size_edit_and_cold_process_rehash(tmp_path, monkeypatch):
    video, subtitle = tmp_path / "v", tmp_path / "s"
    video.write_bytes(b"123456"); subtitle.write_bytes(b"text")
    cache = MediaFingerprintCache()
    first = cache.fingerprint(video, subtitle, b"prefix")
    video.write_bytes(b"654321")
    second = cache.fingerprint(video, subtitle, b"prefix")
    assert second != first
    assert MediaFingerprintCache().fingerprint(video, subtitle, b"prefix") == second


def test_mutation_during_hash_is_rejected_not_cached(tmp_path, monkeypatch):
    video, subtitle = tmp_path / "v", tmp_path / "s"
    video.write_bytes(b"123456"); subtitle.write_bytes(b"text")
    from web import media_fingerprint as module
    real = module._signature
    calls = []
    def signature(path):
        if path == video:
            calls.append(path)
            if len(calls) == 2:
                video.write_bytes(b"modified bytes")
        return real(path)
    monkeypatch.setattr(module, "_signature", signature)
    cache = MediaFingerprintCache()
    with pytest.raises(ValueError, match="changed"):
        cache.fingerprint(video, subtitle, b"prefix")
    assert len(cache._prefixes) == 0


def test_cache_is_bounded_and_does_not_reuse_another_style(tmp_path):
    cache = MediaFingerprintCache(max_entries=2)
    subtitle = tmp_path / "s"; subtitle.write_bytes(b"subtitle")
    video = tmp_path / "v"; video.write_bytes(b"video")
    assert cache.fingerprint(video, subtitle, b"one") != cache.fingerprint(video, subtitle, b"two")
    for index in range(5):
        media = tmp_path / str(index); media.write_bytes(b"media")
        cache.fingerprint(media, subtitle, b"one")
    assert len(cache._prefixes) == 2


def test_windows_fstat_ctime_difference_is_not_mistaken_for_input_mutation(tmp_path, monkeypatch):
    from types import SimpleNamespace
    video, subtitle = tmp_path / 'v', tmp_path / 's'
    video.write_bytes(b'video'); subtitle.write_bytes(b'subtitle')
    original = os.fstat
    def fstat(fd):
        stat = original(fd)
        return SimpleNamespace(st_dev=stat.st_dev, st_ino=stat.st_ino,
            st_size=stat.st_size, st_mtime_ns=stat.st_mtime_ns,
            st_ctime_ns=stat.st_ctime_ns+10000)
    monkeypatch.setattr(os, 'fstat', fstat)
    assert MediaFingerprintCache().fingerprint(video, subtitle, b'prefix') == (
        'sha256:'+hashlib.sha256(b'prefixvideo\0subtitle\0').hexdigest())
