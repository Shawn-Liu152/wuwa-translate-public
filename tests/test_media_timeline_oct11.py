"""Offline media-end contract: no caption/metadata estimates authorize trimming."""
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from pipeline import long_video
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt, timestamp_to_ms
from pipeline.segment_review import plan_segments
from tests.test_web_jobs import manager, _write_job
from tests.test_segment_delivery_oct09 import setup


def cue(start=897601, end=901680, text='搞得我太投入了，我真的要破产了'):
    from pipeline.parser.srt_parser import ms_to_timestamp
    return Subtitle(1, ms_to_timestamp(start), ms_to_timestamp(end), text)


def test_publish_real_tail_preserves_semantic_content(tmp_path):
    source, final = tmp_path/'semantic.srt', tmp_path/'final.srt'
    save_srt(str(source), [cue()])
    original = source.read_bytes()
    long_video._publish_final(str(source), str(final), media_end_ms=900234)
    rows = parse_srt(str(final))
    assert rows[0].text == cue().text
    assert timestamp_to_ms(rows[-1].end) == 900234
    assert source.read_bytes() == original


def test_early_segment_extent_does_not_expand_past_probed_media():
    rows = [cue()]
    segments = plan_segments(rows, 900, {'duration_seconds': 900,
                                       '_media_end_ms': 900234})
    assert segments[-1]['end_seconds'] == 900.234
    assert segments[-1]['source_ids'] == [1]


def test_outside_semantic_start_rejects_without_overwriting(tmp_path):
    source, final = tmp_path/'semantic.srt', tmp_path/'final.srt'
    save_srt(str(source), [cue(900234, 901680)])
    final.write_text('previous delivery', encoding='utf-8')
    with pytest.raises(ValueError, match='起点.*媒体'):
        long_video._publish_final(str(source), str(final), media_end_ms=900234)
    assert final.read_text(encoding='utf-8') == 'previous delivery'


def test_short_tail_can_warn_but_must_not_extend_or_lose_words(tmp_path):
    source, final = tmp_path/'semantic.srt', tmp_path/'final.srt'
    save_srt(str(source), [cue(900200, 900210, '结束')])
    long_video._publish_final(str(source), str(final), media_end_ms=900234)
    rows = parse_srt(str(final))
    assert timestamp_to_ms(rows[0].end) <= 900234
    assert rows[0].text == '结束'


def test_unverified_metadata_does_not_authorize_clipping(tmp_path):
    source, final = tmp_path/'semantic.srt', tmp_path/'final.srt'
    save_srt(str(source), [cue()])
    long_video._publish_final(str(source), str(final))
    assert timestamp_to_ms(parse_srt(str(final))[-1].end) == 901680


def test_reviewed_srt_uses_actual_media_not_metadata(manager, tmp_path, monkeypatch):
    from pipeline import media_timeline
    job = _write_job(manager, tmp_path, status='completed')
    root = Path(job['workspace'])
    semantic = root/'final.round2.zh.srt'
    video = root/'source.mp4'
    video.write_bytes(b'owned probe fixture')
    save_srt(str(semantic), [cue()])
    job['artifacts'] = {semantic.name: str(semantic), 'video': str(video)}
    job['metadata'] = {'duration': 900}
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda *a, **k: 900234)
    manager._write_reviewed_srt(job, [], trigger_burn=False)
    final = root/'final.reviewed.zh.srt'
    first = final.read_bytes()
    manager._write_reviewed_srt(job, [], trigger_burn=False)
    assert final.read_bytes() == first
    assert timestamp_to_ms(parse_srt(str(final))[-1].end) == 900234
    assert parse_srt(str(final))[-1].text == cue().text


@pytest.mark.parametrize('duration', ['NaN', 'Infinity', '-1', '0', None, True])
def test_probe_invalid_duration_is_unknown(tmp_path, monkeypatch, duration):
    from pipeline import media_timeline
    video = tmp_path/'media.mp4'
    video.write_bytes(b'fixture')
    monkeypatch.setattr(media_timeline.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=0, stdout=json.dumps({'format': {'duration': duration}})))
    assert media_timeline.probe_media_duration_ms(video, ffprobe_path='probe') is None


def test_probe_is_local_checks_exit_and_preserves_milliseconds(tmp_path, monkeypatch):
    from pipeline import media_timeline
    video = tmp_path/'media.mp4'
    video.write_bytes(b'fixture')
    calls = []
    def run(command, **kwargs):
        calls.append(command)
        return SimpleNamespace(returncode=0, stdout='{"format":{"duration":"900.234000"}}')
    monkeypatch.setattr(media_timeline.subprocess, 'run', run)
    assert media_timeline.probe_media_duration_ms(video, ffprobe_path='probe') == 900234
    assert calls[0][-1] == str(video)
    monkeypatch.setattr(media_timeline.subprocess, 'run', lambda *a, **k: SimpleNamespace(
        returncode=1, stdout='{"format":{"duration":"900"}}'))
    assert media_timeline.probe_media_duration_ms(video, ffprobe_path='probe') is None


def test_timeline_clamp_does_not_mutate_canonical():
    from pipeline.media_timeline import constrain_media_end
    rows = [cue()]
    bounded = constrain_media_end(rows, 900234)
    assert rows[0].end == '00:15:01,680'
    assert bounded[0].end == '00:15:00,234'
    assert bounded[0].id == rows[0].id


def test_early_outside_semantic_start_rejects():
    with pytest.raises(ValueError, match='起点.*媒体'):
        plan_segments([cue(900234, 901680)], 900, {'_media_end_ms': 900234})


def test_ai_sidecar_materialization_stays_current_after_bounding(manager, tmp_path, monkeypatch):
    from pipeline import media_timeline
    job = _write_job(manager, tmp_path, status='completed')
    root = Path(job['workspace'])
    source, auto = root/'final.zh.en.union.final.srt', root/'final.round2.zh.srt'
    save_srt(str(source), [cue(text='I am going broke')])
    save_srt(str(auto), [cue()])
    video = root/'source.mp4'
    video.write_bytes(b'probe fixture')
    job['artifacts'] = {p.name: str(p) for p in (source, auto)}
    job['artifacts']['video'] = str(video)
    manager._save(job)
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda *a, **k: 900234)
    before = {p.name: p.read_bytes() for p in (source, auto)}
    view = manager.subtitles(job['id'])
    row = view['items'][0]
    payload = {k: view[k] for k in ('generation','canonical_source_sha256',
               'automatic_translation_sha256','edit_version')}
    payload.update(authorization='ai_batch_edit', items=[{
        'source_id': row['source_id'], 'source_sha256': row['source_sha256'],
        'expected_text': row['effective_text'], 'text': '我真的要破产了',
        'reason': '任务内最小修正'}])
    manager.bulk_update_subtitles(job['id'], payload)
    assert manager._subtitle_edits_current(manager._load(job['id']))
    reviewed = root/'final.reviewed.zh.srt'
    receipt = root/'final.zh.subtitle-edits.json'
    snapshot = reviewed.read_bytes(), receipt.read_bytes()
    manager.subtitles(job['id'])
    assert (reviewed.read_bytes(), receipt.read_bytes()) == snapshot
    assert timestamp_to_ms(parse_srt(str(reviewed))[-1].end) == 900234
    assert all((root/name).read_bytes() == content for name, content in before.items())


def test_reviewed_clip_uses_original_coordinate_media_bound(manager, tmp_path, monkeypatch):
    from pipeline import media_timeline
    job = _write_job(manager, tmp_path, status='completed')
    root = Path(job['workspace'])
    semantic, video = root/'final.round2.zh.srt', root/'source.mp4'
    save_srt(str(semantic), [cue(2000, 3680, '保留片尾文字')])
    video.write_bytes(b'clip probe fixture')
    job['options'].update(clip_enabled=True, clip_start_ms=1000, clip_end_ms=3234)
    job['artifacts'] = {semantic.name: str(semantic), 'video': str(video)}
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda *a, **k: 2234)
    manager._write_reviewed_srt(job, [], trigger_burn=False)
    assert parse_srt(str(root/'final.reviewed.zh.srt'))[0].end == '00:00:03,234'
    clipped = parse_srt(str(root/'final.reviewed.clip.zh.srt'))[0]
    assert clipped.end == '00:00:02,234' and clipped.text == '保留片尾文字'


@pytest.mark.parametrize('duration,code', [(None,'media_duration_unknown'),
    (float('nan'),'media_duration_unknown'), (900.234,'subtitle_media_end_invalid')])
def test_burn_gate_rejects_unknown_or_old_unbounded_srt_before_encoding(tmp_path, monkeypatch, duration, code):
    from pipeline import subtitle_burner as burner
    video, subtitles = tmp_path/'source.mp4', tmp_path/'tail.srt'
    video.write_bytes(b'probe fixture')
    save_srt(str(subtitles), [cue()])
    monkeypatch.setattr(burner, 'check_burn_capability', lambda: burner.BurnCapability(
        True, None, None, 'ffmpeg', 'ffprobe', burner.FontChoice('fixture', tmp_path/'font.ttf')))
    monkeypatch.setattr(burner, '_probe_video', lambda *a: (1920,1080,duration))
    monkeypatch.setattr(burner, '_run_ffmpeg', lambda *a, **k: pytest.fail('started encoding'))
    with pytest.raises(burner.BurnError) as error:
        burner.burn_subtitles(burner.BurnRequest(video, subtitles, tmp_path/'out.mp4'),
                              storage_check=lambda *a: None)
    assert error.value.error_code == code
    assert not (tmp_path/'out.mp4').exists()


def test_early_cross_tail_binds_media_derivative_and_reuses_exact_render(setup, monkeypatch):
    from pipeline import subtitle_burner as burner
    manager, workspace, video, subtitle, calls = setup
    save_srt(str(subtitle), [cue()])
    original = subtitle.read_bytes()
    monkeypatch.setattr(burner, '_probe_video', lambda *a: (1920,1080,900.234))
    job = manager._load('segment-case')
    first = manager._encode_segment('segment-case', 2, job, video, None, 1, 0, 901.680, subtitle)
    assert len(calls) == 1
    assert calls[0].trim.duration_seconds == 900.234
    assert timestamp_to_ms(parse_srt(str(calls[0].subtitle_path))[-1].end) == 900234
    assert parse_srt(str(calls[0].subtitle_path))[-1].text == cue().text
    assert subtitle.read_bytes() == original
    second = manager._encode_segment('segment-case', 2, manager._load('segment-case'),
                                    video, None, 1, 0, 901.680, subtitle)
    assert first == second and len(calls) == 1


def test_probe_output_constraint_does_not_change_paid_prompt_context(tmp_path, monkeypatch):
    from pipeline import main, media_timeline
    from tests.test_segment_review_oct09 import setup_review
    rows = [cue(1000, 2680, 'Hello')]
    paths, candidates, data = setup_review(tmp_path, monkeypatch, rows)
    context = {'title': 'source title', 'duration_seconds': 2}
    monkeypatch.setattr(media_timeline, 'probe_media_duration_ms', lambda *a, **k: 2234)
    def union(*args, **kwargs):
        save_srt(args[2], rows)
        return candidates, 1, 1
    monkeypatch.setattr(long_video, '_write_union', union)
    def translate(input_path, output_path, **kwargs):
        assert kwargs['video_context'] == context
        save_srt(output_path, [cue(1000,2680,'你好')])
        return 0
    monkeypatch.setattr(main, 'run_pipeline', translate)
    assert long_video.run_long_video('primary','secondary',paths['final'],'fake','fake',1,
        'wuwa',False,video='owned-media',video_context=context,data_dir=data) == 0
    assert parse_srt(paths['final'])[-1].end == '00:00:02,234'
