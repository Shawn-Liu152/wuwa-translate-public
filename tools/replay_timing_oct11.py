"""Read-only replay of real saved media/subtitles; no model, download or encoding."""
import hashlib
import json
import re
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT))

from pipeline.long_video import _publish_final
from pipeline.media_timeline import probe_media_duration_ms
from pipeline.parser.srt_parser import parse_srt, timestamp_to_ms
from pipeline.segment_review import plan_segments


def sha(path):
    h = hashlib.sha256()
    with path.open('rb') as stream:
        for chunk in iter(lambda: stream.read(4 * 1024**2), b''):
            h.update(chunk)
    return h.hexdigest()


def content(rows):
    return re.sub(r'[\s.。]', '', ''.join(c.text for c in rows))


if __name__ == '__main__':
    task, probe, output = Path(sys.argv[1]), sys.argv[2], Path(sys.argv[3])
    output.mkdir(parents=True, exist_ok=True)
    protected = {str(p): sha(p) for p in sorted(task.rglob('*')) if p.is_file()}
    formal = ROOT.parents[1] / 'subtitle_pipeline'
    source_files = ['pipeline/media_timeline.py','pipeline/long_video.py',
        'pipeline/segment_review.py','pipeline/subtitle_burner.py','web/jobs.py',
        'web/segment_delivery.py','tests/test_segment_delivery_guard_oct09.py']
    baseline_source = {name: sha(formal/name) for name in source_files if (formal/name).is_file()}
    video = next(task.glob('*.mp4'))
    bound = probe_media_duration_ms(video, ffprobe_path=probe)
    assert bound == 900234, bound
    source, mapping = task/'final.round2.zh.srt', task/'final.zh.display-map.json'
    before, after = output/'original-replay.zh.srt', output/'media-bounded.zh.srt'
    _publish_final(str(source), str(before), str(mapping))
    _publish_final(str(source), str(after), str(mapping), media_end_ms=bound)
    old, new = parse_srt(str(before)), parse_srt(str(after))
    assert timestamp_to_ms(old[-1].end) == 901680
    assert all(timestamp_to_ms(r.end) <= bound for r in new)
    assert content(old) == content(new)
    rows = parse_srt(str(task/'final.zh.en.union.final.srt'))
    plan = plan_segments(rows, 900, {'duration_seconds':900,'_media_end_ms':bound})
    assert plan[-1]['end_seconds'] == bound/1000
    after_hashes = {str(p): sha(p) for p in sorted(task.rglob('*')) if p.is_file()}
    assert protected == after_hashes
    receipt = {'read_only':True,'model_requests':0,'downloads':0,'video_encode_passes':0,
        'actual_media_end_ms':bound,'unbounded_end_ms':timestamp_to_ms(old[-1].end),
        'bounded_end_ms':timestamp_to_ms(new[-1].end),'old_display_count':len(old),
        'new_display_count':len(new),'normalized_content_preserved':True,
        'protected_task_file_count':len(protected),'protected_task_files':protected,
        'formal_source_baseline_sha256':baseline_source,'segment_plan':plan,
        'original_replay_sha256':sha(before),'bounded_sha256':sha(after),
        'original_automatic_final_sha256':sha(task/'final.zh.srt')}
    (output/'receipt.json').write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
    print(json.dumps({k:v for k,v in receipt.items() if not isinstance(v,(list,dict))},ensure_ascii=False))
