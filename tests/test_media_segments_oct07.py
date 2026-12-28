import json
import shutil
import struct
import subprocess
from pathlib import Path

import pytest

from pipeline import media_segments as m
from pipeline.parser.srt_parser import Subtitle, parse_srt
from pipeline.subtitle_burner import BurnRequest, EncoderChoice, MediaTrim, build_burn_command


def cue(i, a, b, text='测试'):
    return Subtitle(i, m.ms_to_timestamp(a), m.ms_to_timestamp(b), text)


def test_planning_preserves_overlap_cluster_and_full_range():
    cues = [cue(1, 0, 1100), cue(2, 1000, 2200), cue(3, 2000, 3000), cue(4, 3500, 3900)]
    plan = m.plan_processing_segments(cues, 0, 4, 1)
    assert [(s.start_seconds, s.end_seconds) for s in plan] == [(0, 3), (3, 4)]
    assert [s.source_ids for s in plan] == [(1, 2, 3), (4,)]


@pytest.mark.parametrize('a,b,target', [(0, 0, 1), (-1, 3, 1), (0, 3, 0), (0, float('inf'), 1)])
def test_invalid_processing_range(a, b, target):
    with pytest.raises(ValueError):
        m.plan_processing_segments([], a, b, target)


def test_duplicate_ids_rejected():
    with pytest.raises(ValueError):
        m.plan_processing_segments([cue(1, 0, 1), cue(1, 2, 3)], 0, 1)


def test_extract_clips_shifts_keeps_ids_and_multiline(tmp_path):
    output = tmp_path/'cues.srt'
    selected = m.extract_segment_srt([cue(7, 0, 1500, '甲\n乙'), cue(9, 2000, 4500)],
                                    m.ProcessingSegment(1, 1, 3, (7, 9)), output)
    assert [(s.id, s.start, s.end, s.text) for s in parse_srt(str(output))] == [
        (7, '00:00:00,000', '00:00:00,500', '甲\n乙'), (9, '00:00:01,000', '00:00:02,000', '测试')]
    with pytest.raises(ValueError, match='coverage'):
        m.extract_segment_srt(selected, m.ProcessingSegment(1, 0, 3, (7,)), output)


def test_receipts_bind_subtitle_generation_encoder_and_output(tmp_path):
    video = tmp_path/'input.mp4'; video.write_bytes(b'video')
    srt = tmp_path/'input.srt'; srt.write_text('one')
    segment = m.ProcessingSegment(1, 0, 1, (1,))
    first = m.segment_input_fingerprint(video, srt, segment, generation=1)
    assert first != m.segment_input_fingerprint(video, srt, segment, generation=2)
    assert first != m.segment_input_fingerprint(video, srt, segment, generation=1, profile='fast')
    srt.write_text('two')
    assert first != m.segment_input_fingerprint(video, srt, segment, generation=1)
    output = tmp_path/'segment.mp4'; output.write_bytes(b'encoded')
    receipt = tmp_path/'receipts'/'segment.json'
    m.write_segment_receipt(receipt, output, first, segment, encoder='test')
    assert m.validate_segment_receipt(receipt, output, first)
    assert not m.validate_segment_receipt(receipt, output, 'new')
    output.write_bytes(b'changed')
    assert not m.validate_segment_receipt(receipt, output, first)
    receipt.write_text('{')
    assert not m.validate_segment_receipt(receipt, output, first)


def box(kind, payload):
    return struct.pack('>I4s', 8+len(payload), kind) + payload


def test_mp4_edit_offset_empty_edit_and_nonzero_media_pts():
    edits = b'\x00\x00\x00\x00' + struct.pack('>I', 2)
    edits += struct.pack('>Iihh', 100, -1, 1, 0) + struct.pack('>Iihh', 1000, 2048, 1, 0)
    assert m._edit_offset(box(b'edts', box(b'elst', edits)), 48000, 1000) == pytest.approx(.1-2048/48000)
    invalid = b'\x00'*4 + struct.pack('>I', 1) + struct.pack('>Iihh', 1000, 0, 0, 0)
    with pytest.raises(ValueError, match='rate'):
        m._edit_offset(box(b'edts', box(b'elst', invalid)), 48000, 1000)


def test_cancel_prevents_media_creation(tmp_path):
    with pytest.raises(RuntimeError, match='media_cancelled'):
        m.split_by_size(tmp_path/'absent.mp4', tmp_path/'delivery', cancel_check=lambda: True)
    with pytest.raises(RuntimeError, match='media_cancelled'):
        m.concat_segments([tmp_path/'absent.mp4'], tmp_path/'concat.mp4', cancel_check=lambda: True)
    assert not (tmp_path/'delivery').exists()
    assert not (tmp_path/'concat.mp4').exists()


@pytest.mark.parametrize('limit', [True, 0, -1, 16_000_000_001, 3.5])
def test_strict_decimal_size_limit(limit, tmp_path):
    with pytest.raises(ValueError, match='limit'):
        m.plan_size_parts(tmp_path/'absent.mp4', limit)


def test_encode_profiles_and_cuda_download_keep_size_fps(tmp_path):
    request = BurnRequest(tmp_path/'in.mp4', tmp_path/'s.srt', tmp_path/'out.mp4',
                          trim=MediaTrim(2100, 6), profile='fast', hardware_decode=True, concat_safe=True)
    cmd = build_burn_command(request, EncoderChoice('h264_nvenc', True), tmp_path)
    assert cmd[cmd.index('-preset')+1] == 'p2'
    assert cmd[cmd.index('-cq')+1] == '20'
    assert cmd[cmd.index('-vf')+1].startswith('hwdownload,format=nv12,ass=')
    assert '-r' not in cmd and 'scale=' not in ' '.join(cmd)
    assert cmd[cmd.index('-c:a')+1] == 'aac'


def test_real_streamcopy_split_and_concat_frame_audio_coverage(tmp_path):
    if not shutil.which('ffmpeg') or not shutil.which('ffprobe'):
        pytest.skip('Local FFmpeg unavailable')
    source = tmp_path/'synthetic.mp4'
    subprocess.run(['ffmpeg', '-v', 'error', '-nostdin', '-n', '-f', 'lavfi', '-i',
        'testsrc2=size=320x180:rate=60:duration=2', '-f', 'lavfi', '-i',
        'sine=frequency=440:sample_rate=48000:duration=2', '-c:v', 'libx264', '-preset', 'ultrafast',
        '-g', '30', '-bf', '2', '-c:a', 'aac', '-movflags', '+faststart', str(source)], check=True, timeout=30)
    limit = int(source.stat().st_size*.65)
    result = m.split_by_size(source, tmp_path/'parts', max_bytes=limit)
    assert len(result['parts']) >= 2
    assert all(row['bytes'] < limit for row in result['parts'])
    assert all(row['source_frames'] == row['parts_frames'] for row in result['frame_coverage'])
    assert (tmp_path/'parts'/'split-receipt.json').is_file()
    recovered = m.load_split_receipt(source, tmp_path/'parts', limit)
    assert recovered is not None and recovered['parts'] == result['parts']
    concat = m.concat_segments([source, source], tmp_path/'joined.mp4')
    video = next(s for s in concat['probe']['streams'] if s['codec_type'] == 'video')
    audio = next(s for s in concat['probe']['streams'] if s['codec_type'] == 'audio')
    assert int(video['nb_frames']) == 240
    assert float(video['duration']) == pytest.approx(4, abs=.017)
    assert float(audio['duration']) == pytest.approx(4, abs=.023)
    assert not list(tmp_path.glob('.split-*')) and not list(tmp_path.glob('.concat-*'))

@pytest.mark.parametrize('mode', ['oversized', 'cancelled'])
def test_split_never_publishes_unverified_outputs(tmp_path, monkeypatch, mode):
    source = tmp_path/'source.mp4'; source.write_bytes(b'input')
    plan = {'source_bytes': 5, 'source_mtime_ns': source.stat().st_mtime_ns,
            'cuts_seconds': [], 'parts': [{}], 'source_info': {'streams': []}}
    monkeypatch.setattr(m, 'plan_size_parts', lambda *a, **kw: plan)
    monkeypatch.setattr(m, '_probe', lambda *a, **kw: {'streams': []})
    state = {'cancelled': False}
    def run(command, cwd, cancel_check):
        (cwd/'part001.mp4').write_bytes(b'x'*10)
        (cwd/'ffmpeg.log').write_text('')
        state['cancelled'] = mode == 'cancelled'
    monkeypatch.setattr(m, '_run_cancelled', run)
    with pytest.raises((ValueError, RuntimeError)):
        m.split_by_size(source, tmp_path/'delivery', max_bytes=10,
                        cancel_check=lambda: state['cancelled'])
    assert not (tmp_path/'delivery').exists()
    assert not list(tmp_path.glob('.split-*'))
    assert source.read_bytes() == b'input'


def test_concat_rejects_incompatible_streams_without_output(tmp_path, monkeypatch):
    first = tmp_path/'a.mp4'; first.write_bytes(b'a')
    second = tmp_path/'b.mp4'; second.write_bytes(b'b')
    monkeypatch.setattr(m, '_probe', lambda p, *a: {'streams': [
        {'codec_type': 'video', 'codec_name': 'h264', 'width': 1920 if p == first else 1280}]})
    with pytest.raises(ValueError, match='parameters'):
        m.concat_segments([first, second], tmp_path/'joined.mp4')
    assert not (tmp_path/'joined.mp4').exists()


def test_silent_segment_keeps_ass_header_without_fabricating_cues(tmp_path):
    from pipeline.subtitle_burner import write_ass, style_for_resolution, BurnError
    source = tmp_path/'empty.srt'; source.write_text('')
    output = tmp_path/'empty.ass'
    style = style_for_resolution(1920, 1080, font_name='Microsoft YaHei')
    with pytest.raises(BurnError):
        write_ass(source, output, style)
    write_ass(source, output, style, allow_empty=True)
    assert '[Events]' in output.read_text() and 'Dialogue:' not in output.read_text()


@pytest.mark.parametrize('copy_required', [False, True])
def test_segment_storage_probe_reports_real_link_capability(tmp_path, monkeypatch, copy_required):
    from pipeline import subtitle_burner as burner
    source = tmp_path/'input.mp4'; source.write_bytes(b'source')
    subtitle = tmp_path/'input.srt'; subtitle.write_text('')
    if copy_required:
        def no_link(*args):
            raise OSError('cross-volume')
        monkeypatch.setattr(burner.os, 'link', no_link)
    recorded = []
    class StopAfterForecast(Exception):
        pass
    def inspect(info):
        recorded.append(info)
        raise StopAfterForecast()
    with pytest.raises(StopAfterForecast):
        burner.burn_subtitles(BurnRequest(source, subtitle, tmp_path/'out.mp4', concat_safe=True), storage_check=inspect)
    assert recorded[0]['staging_copy_required'] is copy_required
    assert recorded[0]['source_staged'] is False
    assert not list(tmp_path.glob('.subtitle-link-probe-*'))
    assert source.read_bytes() == b'source'
