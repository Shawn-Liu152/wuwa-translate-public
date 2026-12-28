"""Exercise the primary authenticated download seam with synthetic media."""
import json
from pathlib import Path

from tests.test_single_encode_oct05 import manager
from web import downloads, jobs
from web.prepared_media import load_prepared_range


def test_file_cookie_clip_uses_existing_single_encode_preparation(manager, monkeypatch):
    observed = []
    class GoodQuality:
        usable = True
        def to_dict(self):
            return {'usable': True, 'score': 100}
    monkeypatch.setattr(jobs, '_assess_source', lambda *a, **k: GoodQuality())
    row = manager.create_from_url('https://www.youtube.com/watch?v=abcdefghijk', {
        'reference_strategy': 'youtube', 'download_video': True,
        'burn_after_translation': True, 'youtube_auth': 'file',
        'clip_start': '00:07.370', 'clip_end': '00:13.210',
        'download_thumbnail': False,
    }, youtube_cookie=b'# Netscape HTTP Cookie File\n.youtube.com\tTRUE\t/\tTRUE\t0\tSID\tsynthetic\n')
    def download(url, output_dir, **kwargs):
        observed.append(kwargs)
        assert Path(kwargs['cookies_file']).is_file()
        assert kwargs['cookies_from_browser'] == ''
        root = Path(output_dir)
        source = root/'youtube.en.srt'
        source.write_text('1\n00:00:07,400 --> 00:00:08,400\nHello there\n', encoding='utf-8')
        result = {'youtube_source': str(source), 'youtube_en': str(source)}
        if kwargs.get('prepare_for_burn'):
            video = root/'source.prepared-test.mp4'
            video.write_bytes(b'synthetic compressed packets')
            receipt = root/'range.json'
            receipt.write_text(json.dumps({'schema_version': 1, 'kind': 'compressed-range-v1',
                'original_start_seconds': 7.37, 'requested_end_seconds': 13.21,
                'exact_duration_seconds': 5.84, 'source_duration_seconds': 24,
                'prepared_bytes': video.stat().st_size}), encoding='utf-8')
            result.update(prepared_video=str(video), prepared_video_range=str(receipt))
        else:
            video = root/'video.mp4'
            video.write_bytes(b'synthetic already transcoded clip')
            result['video'] = str(video)
        return result
    monkeypatch.setattr(downloads, 'run_download', download)
    manager._run_download(row['id'], '', row['generation'])
    assert observed[0].get('prepare_for_burn') is True
    assert not Path(observed[0]['cookies_file']).exists()
    ready = manager._load(row['id'])
    assert ready['status'] == 'ready_for_translation'
    assert 'video' not in ready['artifacts'] and not ready['inputs'].get('video')
    video = Path(ready['artifacts']['prepared_video'])
    receipt = Path(ready['artifacts']['prepared_video_range'])
    trim, _ = load_prepared_range(video, receipt, ready['options'])
    assert (trim.start_seconds, trim.duration_seconds) == (7.37, 5.84)
    manager._run_download(row['id'], '', row['generation'])
    assert len(observed) == 1
    assert manager._load(row['id'])['status'] == 'ready_for_translation'
