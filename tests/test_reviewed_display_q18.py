"""Cross-publication regressions for local edits and unchanged render segments."""
import json

import pytest

from pipeline.long_video import _publish_final
from pipeline.media_segments import ProcessingSegment, segment_input_fingerprint
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from tests.test_subtitle_edits_oct09 import case, request
from tests.test_web_jobs import manager
from web.segment_delivery import cut_display


@pytest.mark.parametrize('mapping_enabled', [False, True])
@pytest.mark.parametrize('second_text,second_end', [
    ('再见。', '00:00:12,000'),
    ('这是一条持续时间过长而且内容非常密集的字幕，需要稳定拆成几条更容易阅读的字幕',
     '00:00:24,000'),
])
def test_local_edit_preserves_initial_display_of_untouched_segment(
        case, mapping_enabled, second_text, second_end):
    manager, job, root = case
    automatic = root/'final.round2.zh.srt'
    source = root/'final.zh.en.union.final.srt'
    final = root/'final.zh.srt'
    translated = [Subtitle(1, '00:00:00,000', '00:00:02,000', '你好。'),
                  Subtitle(2, '00:00:10,000', second_end, second_text)]
    save_srt(str(automatic), translated)
    save_srt(str(source), [Subtitle(1, '00:00:00,000', '00:00:02,000', 'Hello.'),
                           Subtitle(2, '00:00:10,000', second_end, 'Goodbye.')])
    mapping = root/'final.zh.display-map.json'
    mapping.write_text(json.dumps({str(row.id): [{'start': row.start, 'end': row.end}]
                                   for row in translated}), encoding='utf-8')
    if mapping_enabled:
        job['artifacts'][mapping.name] = str(mapping)
    manager._save(job)
    _publish_final(str(automatic), str(final), str(mapping) if mapping_enabled else None)
    originals = {p: p.read_bytes() for p in (automatic, source, final, mapping)}
    video = root/'synthetic.mp4'
    video.write_bytes(b'offline unchanged video identity')

    def signatures(path):
        result = []
        for index, start, end in ((1, 0, 10), (2, 10, 30)):
            local = root/f'local-{index}.srt'
            cut_display(path, local, start, end)
            segment = ProcessingSegment(index, start, end,
                tuple(row.id for row in parse_srt(str(local))))
            result.append((local.read_bytes(), segment_input_fingerprint(
                video, local, segment, generation='content-cache-v1')))
        return result

    before = signatures(final)
    body = request(manager.subtitles(job['id']))
    body['items'][0].update(text='您好。', reason='仅修正第一条，第二条不改')
    result = manager.bulk_update_subtitles(job['id'], body)
    after = signatures(root/'final.reviewed.zh.srt')
    assert result['changed_ids'] == [1]
    assert before[0] != after[0]
    assert before[1] == after[1], 'untouched segment changed during reviewed publication'
    assert result['items'][1]['effective_text'] == second_text
    assert all(path.read_bytes() == data for path, data in originals.items())


def test_null_mapping_does_not_silently_publish_edits(case):
    manager, job, root = case
    mapping = root/'final.zh.display-map.json'
    mapping.write_text('null', encoding='utf-8')
    job['artifacts'][mapping.name] = str(mapping)
    manager._save(job)
    original = (root/'final.zh.srt').read_bytes()
    with pytest.raises(ValueError, match='display mapping'):
        manager.bulk_update_subtitles(job['id'], request(manager.subtitles(job['id'])))
    assert not (root/'final.zh.subtitle-edits.json').exists()
    assert not (root/'final.reviewed.zh.srt').exists()
    assert (root/'final.zh.srt').read_bytes() == original


def test_initial_publish_rejects_null_mapping_without_replacing_final(case):
    _, _, root = case
    mapping = root/'invalid.display-map.json'
    mapping.write_text('null', encoding='utf-8')
    final = root/'final.zh.srt'
    original = final.read_bytes()
    with pytest.raises(ValueError, match='display mapping'):
        _publish_final(str(root/'final.round2.zh.srt'), str(final), str(mapping))
    assert final.read_bytes() == original
