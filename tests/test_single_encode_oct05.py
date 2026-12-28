import hashlib
import json
import re
import shutil
import subprocess
import threading
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from pathlib import Path

import pytest
from pipeline import subtitle_burner as burner
from web import jobs as jobs_module, downloads, range_media as media
from web.prepared_media import preparation_allowed, load_prepared_range
from web.private_cookie_store import PrivateCookieStore


@pytest.fixture
def manager(tmp_path_factory, monkeypatch):
    # Keep realistic 32-hex preparation/partial names below Windows MAX_PATH
    # even when the isolated checkout and full-suite basetemp are long.
    tmp_path = tmp_path_factory.mktemp('se')
    root = tmp_path / 'jobs'; root.mkdir()
    monkeypatch.setattr(jobs_module, 'JOBS_ROOT', root)
    instance = jobs_module.JobManager(PrivateCookieStore(tmp_path / 'cookies',
        legacy_jobs_root=root, enforce_os_acl=False))
    monkeypatch.setattr(instance, '_submit', lambda *a, **kw: None)
    monkeypatch.setattr(instance, '_submit_burn', lambda *a, **kw: None)
    yield instance
    instance.close()


def prepared_job(manager):
    row = manager.create_from_url('https://www.youtube.com/watch?v=abcdefghijk', {
        'reference_strategy': 'youtube', 'download_video': True, 'burn_after_translation': True,
        'clip_start': '00:07.370', 'clip_end': '00:13.210'})
    root = manager._workspace(row['id'])
    video = root / 'source.prepared-test.mp4'; video.write_bytes(b'compressed-video')
    receipt = root / 'range.json'
    receipt.write_text(json.dumps({'schema_version': 1, 'kind': 'compressed-range-v1',
        'original_start_seconds': 7.37, 'requested_end_seconds': 13.21,
        'exact_duration_seconds': 5.84, 'source_duration_seconds': 24,
        'prepared_bytes': video.stat().st_size}), encoding='utf-8')
    subtitle = root / 'final.clip.zh.srt'
    subtitle.write_text('1\n00:00:00,000 --> 00:00:01,000\n你好\n', encoding='utf-8')
    row.update(status='completed', delivery_status='deliverable')
    row['artifacts'] = {'prepared_video': str(video), 'prepared_video_range': str(receipt),
        subtitle.name: str(subtitle)}
    manager._save(row)
    return row, video, receipt, subtitle


def test_new_explicit_delivery_intent_enables_preparation_and_old_jobs_do_not(manager):
    row, _, _, _ = prepared_job(manager)
    assert preparation_allowed(row['options'])
    for update in ({'media_preparation': None}, {'burn_after_translation': False},
                   {'local_whisper': True}, {'reference_strategy': 'adaptive'},
                   {'clip_enabled': False}, {'download_video': False}):
        assert not preparation_allowed({**row['options'], **update})


@pytest.mark.parametrize('start,duration', [(True, 2), (float('nan'), 2),
    (float('inf'), 2), (-1, 2), (1, 0), (1, -1), (359999, 2)])
def test_trim_rejects_invalid_values(start, duration):
    with pytest.raises(ValueError): burner.MediaTrim(start, duration)


def test_absolute_pts_trim_and_audio_decode_are_in_only_final_encode(tmp_path):
    command = burner.build_burn_command(burner.BurnRequest(tmp_path/'a', tmp_path/'b',
        tmp_path/'c', burner.MediaTrim(7.37, 5.84)), burner.EncoderChoice('libx264', False), tmp_path)
    assert command.index('-ss') < command.index('-i')
    assert command[command.index('-seek_timestamp')+1] == '1'
    assert command[command.index('-ss')+1] == '7.37'
    assert command[command.index('-t')+1] == '5.84'
    assert command[command.index('-c:a')+1] == 'aac'
    assert command[command.index('-crf')+1] == '20'


def test_prepared_range_is_internal_and_not_whisper_input(manager):
    row, _, _, _ = prepared_job(manager)
    assert not row['inputs'].get('video')
    with pytest.raises(FileNotFoundError): manager.artifact_path(row['id'], 'prepared_video')


def test_generic_completion_aliases_cannot_publish_internal_video(manager):
    row, video, _, _ = prepared_job(manager)
    row['artifacts'].update({path.name: str(path) for path in video.parent.glob('*') if path.is_file()})
    row['artifacts']['source-preview-alias'] = str(video)
    old = video.parent / ('abcdefghijk.prepared-' + 'a'*32 + '.mp4')
    old.write_bytes(b'older-preparation')
    row['artifacts']['old-preparation-alias'] = str(old)
    manager._save(row)
    for name in ('prepared_video', video.name, 'source-preview-alias', 'old-preparation-alias'):
        with pytest.raises(FileNotFoundError): manager.artifact_path(row['id'], name)


def test_incomplete_preparation_is_hidden_even_without_success_pointer(manager):
    row, video, _, _ = prepared_job(manager)
    partial = video.parent / ('abcdefghijk.prepared-' + 'a'*32 + '.range-' + 'b'*32 + '.partial.mp4')
    partial.write_bytes(b'incomplete-packets')
    row['artifacts'].pop('prepared_video')
    row['artifacts'].update({partial.name: str(partial), 'arbitrary-partial-alias': str(partial)})
    manager._save(row)
    for name in (partial.name, 'arbitrary-partial-alias'):
        with pytest.raises(FileNotFoundError): manager.artifact_path(row['id'], name)


def test_burn_accepts_prepared_range_and_change_invalidates_delivery(manager, monkeypatch, tmp_path):
    row, video, receipt, subtitle = prepared_job(manager)
    fake_ffprobe = tmp_path / 'ffprobe.exe'
    fake_ffprobe.write_bytes(b'')
    real_which = shutil.which
    monkeypatch.setattr(
        shutil, 'which',
        lambda name, *a, **kw: str(fake_ffprobe) if name == 'ffprobe' else real_which(name, *a, **kw),
    )
    # Simulate the actual ffprobe boundary, preserving the real PTS validator.
    # Keyframe preroll starts at 6s and both streams cover 7.37..13.21s.
    observed = []
    actual_run = subprocess.run
    def probe_run(command, **kwargs):
        if Path(command[0]).stem.lower() == 'ffprobe' and command[-1] == str(video):
            fields = command[command.index('-show_entries') + 1]
            observed.append(fields)
            if fields == 'format=duration':
                stdout = json.dumps({'format': {'duration': '7.300000'}})
            elif fields == 'stream=width,height:format=duration':
                stdout = 'width=320\nheight=180\nduration=7.300000\n'
            else:
                assert fields == 'stream=codec_type,start_time,duration,width,height,avg_frame_rate'
                stdout = json.dumps({'streams': [
                    {'codec_type':'video', 'width':320, 'height':180,
                     'start_time':'6.000000', 'duration':'7.250000', 'avg_frame_rate':'30/1'},
                    {'codec_type':'audio', 'start_time':'6.000000', 'duration':'7.300000'}]})
            return subprocess.CompletedProcess(command, 0, stdout, '')
        return actual_run(command, **kwargs)
    monkeypatch.setattr(subprocess, 'run', probe_run)
    queued = manager.request_burned_video(row['id'])
    fingerprint = queued['exports']['burned_video']['input_fingerprint']
    assert fingerprint != manager._burn_input_fingerprint(video, subtitle)
    output = video.parent / 'final.zh.burned.mp4'; output.write_bytes(b'final-video')
    current = manager._load(row['id'])
    current['artifacts'][output.name] = str(output)
    current['exports']['burned_video']['status'] = 'completed'
    manager._save(current)
    assert manager.get(row['id'])['burned_video_current']
    assert 'stream=codec_type,start_time,duration,width,height,avg_frame_rate' in observed
    contents = json.loads(receipt.read_text()); contents['packet_start_seconds'] = 6
    receipt.write_text(json.dumps(contents))
    assert not manager.get(row['id'])['burned_video_current']
    current['options']['clip_start_ms'] = 8000; manager._save(current)
    assert not manager.get(row['id'])['burned_video_current']


def test_range_receipt_rejects_wrong_scope_missing_duration_and_changed_source(manager):
    row, video, receipt, _ = prepared_job(manager)
    trim, _ = load_prepared_range(video, receipt, row['options'])
    assert trim == burner.MediaTrim(7.37, 5.84)
    with pytest.raises(ValueError):
        load_prepared_range(video, receipt, {**row['options'], 'clip_end_ms': 14000})
    video.write_bytes(b'changed size')
    with pytest.raises(ValueError): load_prepared_range(video, receipt, row['options'])
    receipt.write_text('{}')
    with pytest.raises(ValueError): load_prepared_range(video, receipt, row['options'])


def test_review_finished_before_media_remains_pending_without_failure(manager):
    row, _, _, _ = prepared_job(manager)
    row['artifacts'] = {}
    row['exports'] = {'source_video': {'status': 'running'}}
    manager._save(row)
    result = manager._defer_or_start_requested_burn(row['id'])
    assert result['exports']['burned_video']['status'] == 'pending'
    assert '等待视频准备' in result['exports']['burned_video']['message']
    assert result['status'] == 'completed'


def test_queued_prepared_source_removed_cannot_render_as_untrimmed(manager, monkeypatch):
    row, video, _, subtitle = prepared_job(manager)
    queued = manager.request_burned_video(row['id'])
    fingerprint = queued['exports']['burned_video']['input_fingerprint']
    changed = manager._load(row['id']); changed['artifacts'].pop('prepared_video')
    manager._save(changed)
    monkeypatch.setattr(burner, 'burn_subtitles', lambda *a, **kw: pytest.fail('Cannot render unbound preroll'))
    manager._run_burned_video(row['id'], fingerprint, video, subtitle)
    state = manager._load(row['id'])
    assert state['exports']['burned_video']['status'] == 'failed'
    assert not state['artifacts'].get('final.zh.burned.mp4')


def test_background_preparation_does_not_publish_coarse_video_as_exact(manager, monkeypatch):
    row, video, receipt, _ = prepared_job(manager)
    row['artifacts'] = {}; row['status'] = 'ready_for_translation'; manager._save(row)
    calls = []
    def prepare(*a, **kw):
        calls.append(kw)
        return {'prepared_video': str(video), 'prepared_video_range': str(receipt)}
    monkeypatch.setattr(downloads, 'run_download', prepare)
    manager.request_source_video(row['id']); manager.media_futures[row['id']].result(timeout=5)
    result = manager.get(row['id'])
    assert calls[0]['prepare_for_burn'] is True
    assert result['exports']['source_video']['status'] == 'completed'
    assert not result['inputs'].get('video') and 'video' not in result['artifacts']


def test_video_picker_never_returns_internal_prepared_packets(tmp_path):
    (tmp_path/'abcdefghijk.prepared-test.mp4').write_bytes(b'not-an-exact-clip')
    assert downloads._pick_video_file(tmp_path, 'abcdefghijk') is None


def test_production_short_selection_budget_includes_preroll(monkeypatch, tmp_path):
    captured = {}; checks = []
    size = 128*1024**2
    info = {'id': 'abcdefghijk', 'duration': 60, 'filesize': size,
        'formats': [{'url': 'https://cdn.googlevideo.com/source', 'filesize': size,
            'protocol': 'https', 'ext': 'mp4', 'vcodec': 'avc1', 'acodec': 'mp4a', 'height': 720}]}
    monkeypatch.setattr(downloads, '_installed_tool', lambda *a: 'installed')
    def prepare(info, output, start, end, **kw):
        captured.update(kw)
        output.write_bytes(b'prepared')
        output.with_name(output.name+'.range-media.json').write_text('{}')
        return media.RangeMediaResult(output, end-start, 'copy', {'kind': 'compressed-range-v1'})
    monkeypatch.setattr(media, 'try_download_range_clip', prepare)
    monkeypatch.setattr(downloads.subprocess, 'Popen', lambda *a, **kw: pytest.fail('No full download'))
    result = downloads.run_download('https://www.youtube.com/watch?v=abcdefghijk', str(tmp_path),
        download_subtitles=False, download_thumbnail=False, storage_metadata=info,
        clip_options={'clip_start': '00:29.900', 'clip_end': '00:31.900'},
        prepare_for_burn=True, storage_check=checks.append)
    assert captured['max_output_bytes'] >= size/60*(2+29.9+.3)
    assert captured['max_output_bytes'] <= 10*1024**3
    assert checks[0].additional_bytes == captured['max_output_bytes'] + 8*1024**2
    assert 'prepared_video' in result and 'video' not in result


@pytest.mark.parametrize('separate,start,end,origin', [(False, 7.37, 13.21, 0), (True, 7.37, 13.21, 0),
    (False, 0, 3.75, 0), (False, 19.37, 24, 0), (False, 7.37, 13.21, 2), (True, 7.37, 13.21, .5)])
def test_real_preparation_retains_original_decoded_cut_and_audio(monkeypatch, tmp_path,
                                                               separate, start, end, origin):
    ffmpeg = shutil.which('ffmpeg'); ffprobe = shutil.which('ffprobe')
    if not ffmpeg or not ffprobe: pytest.skip('FFmpeg unavailable')
    source = tmp_path/'original.mp4'
    result = subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-y',
        '-f', 'lavfi', '-i', 'testsrc2=size=320x180:rate=30', '-f', 'lavfi', '-i',
        'sine=frequency=700:sample_rate=48000', '-t', '24', '-c:v', 'libx264',
        '-preset', 'ultrafast', '-g', '60', '-c:a', 'aac', str(source)],
        capture_output=True, timeout=20)
    assert result.returncode == 0
    if origin and not separate:
        shifted = tmp_path/'shifted.mp4'
        assert subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-y', '-itsoffset', str(origin),
            '-i', str(source), '-c', 'copy', str(shifted)], capture_output=True, timeout=10).returncode == 0
        source = shifted
    paths = {'video': source}
    if separate:
        video = tmp_path/'video.mp4'; audio = tmp_path/'audio.m4a'
        for target, args in ((video, ['-an']), (audio, ['-vn'])):
            offset = ['-itsoffset', str(origin)] if target==audio and origin else []
            assert subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-y', *offset, '-i', str(source),
                *args, '-c', 'copy', str(target)], capture_output=True, timeout=10).returncode == 0
        paths = {'video': video, 'audio': audio}
    payloads = {name: path.read_bytes() for name, path in paths.items()}
    ranges = []
    class Handler(BaseHTTPRequestHandler):
        def log_message(self, *a): pass
        def do_GET(self):
            name = self.path.lstrip('/'); payload = payloads[name]
            value = self.headers.get('Range', ''); ranges.append(value)
            match = re.fullmatch(r'bytes=(\d+)-(\d+)', value)
            if not match: self.send_error(416); return
            a, b = map(int, match.groups()); data = payload[a:b+1]
            self.send_response(206); self.send_header('Content-Length', str(len(data)))
            self.send_header('Content-Range', f'bytes {a}-{b}/{len(payload)}')
            self.end_headers(); self.wfile.write(data)
    server = ThreadingHTTPServer(('127.0.0.1', 0), Handler); server.daemon_threads = True
    thread = threading.Thread(target=server.serve_forever, daemon=True); thread.start()
    selected = {name: media.HttpMediaSource(name, f'http://127.0.0.1:{server.server_port}/{name}',
        len(payload), name, width=320 if name=='video' else 0, height=180 if name=='video' else 0,
        fps=30 if name=='video' else 0, contains_audio=not separate)
        for name, payload in payloads.items()}
    monkeypatch.setattr(media, 'select_http_mp4_sources', lambda *a: selected)
    monkeypatch.setattr(media, 'select_encoder', lambda *a, **kw: pytest.fail('Preparation must not encode'))
    try:
        result = media.try_download_range_clip({}, tmp_path/'prepared.mp4', start, end,
            ffmpeg_path=ffmpeg, ffprobe_path=ffprobe, max_transfer_bytes=16*1024**2,
            max_output_bytes=8*1024**2, prepare_for_burn=True)
        if origin:
            assert result is None and not (tmp_path/'prepared.mp4').exists()
            return
        receipt = result.video_path.with_name(result.video_path.name+'.range-media.json')
        trim, _ = load_prepared_range(result.video_path, receipt,
            {'clip_enabled': True, 'clip_start_ms': round(start*1000), 'clip_end_ms': round(end*1000)})
        assert result.encoder == 'copy' and result.safe_metrics['video_encode_passes'] == 0
        assert result.duration_seconds == pytest.approx(end-start, abs=.05)
        assert ranges and all(re.fullmatch(r'bytes=\d+-\d+', r) for r in ranges)
        def frames(path):
            decoded = subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-seek_timestamp', '1',
                '-ss', str(start), '-i', str(path), '-frames:v', '3', '-an', '-f', 'rawvideo',
                '-pix_fmt', 'yuv420p', 'pipe:1'], capture_output=True, timeout=10)
            assert decoded.returncode == 0 and len(decoded.stdout) == 320*180*3//2*3
            return hashlib.sha256(decoded.stdout).hexdigest()
        assert frames(result.video_path) == frames(source)
        burner._validate_trim_media(ffprobe, result.video_path, trim, 320, 180, output=False)
        output = tmp_path/'exact.mp4'
        assert subprocess.run([ffmpeg, '-nostdin', '-v', 'error', '-y', '-seek_timestamp', '1',
            '-ss', str(start), '-i', str(result.video_path), '-t', str(end-start),
            '-c:v', 'libx264', '-preset', 'ultrafast', '-c:a', 'aac', str(output)],
            capture_output=True, timeout=15).returncode == 0
        burner._validate_trim_media(ffprobe, output, trim, 320, 180, output=True)
    finally:
        server.shutdown(); server.server_close(); thread.join(timeout=1)
