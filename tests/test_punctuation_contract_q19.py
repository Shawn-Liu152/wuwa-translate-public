"""Display cleanup must preserve meaning-bearing marks and explicit URLs."""
import json

import pytest

from pipeline.long_video import _publish_final
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt, timestamp_to_ms
from pipeline.postprocess.punctuation import normalize_punctuation
from tests.test_subtitle_edits_oct09 import case, request
from tests.test_web_jobs import manager


@pytest.mark.parametrize('text,expected', [
    ('你确定？', '你确定？'), ('等等！', '等等！'),
    ('真的吗?', '真的吗？'), ('太好了!', '太好了！'),
    ('什么?!', '什么？！'), ('你确定？！', '你确定？！'),
    ('我只是...', '我只是…'), ('我只是......', '我只是……'),
    ('我只是…', '我只是…'), ('我只是...但还没说完。', '我只是…但还没说完'),
    ('版本3.1和2.4.1、倍率1.25。', '版本3.1和2.4.1、倍率1.25'),
    ('版本3.1.', '版本3.1'), ('数值1.25.', '数值1.25'), ('3.1', '3.1'),
    ('字幕。', '字幕'), ('字幕.', '字幕'), ('你好,', '你好'),
    ('？', '？'), ('！', '！'), ('...', '…'),
    ('怎么了?\n等等!', '怎么了？\n等等！'),
    ('https://example.invalid/a.b?x=1:y,z&n=3.7#go',
     'https://example.invalid/a.b?x=1:y,z&n=3.7#go'),
    ('http://example.invalid:8080/files/a.', 'http://example.invalid:8080/files/a.'),
    ('www.example.invalid/a?x=1', 'www.example.invalid/a?x=1'),
    ('见https://example.invalid/?x=1，确定吗?', '见https://example.invalid/?x=1，确定吗？'),
    ('访问 https://example.invalid/a! 然后继续!', '访问 https://example.invalid/a! 然后继续！'),
    ('⟪URL_0⟫，等等!', '⟪URL_0⟫，等等！'),
])
def test_cleanup_keeps_existing_meaning_and_is_idempotent(text, expected):
    result = normalize_punctuation(text)
    assert result == expected
    assert normalize_punctuation(result) == result


@pytest.mark.parametrize('with_mapping', [False, True])
@pytest.mark.parametrize('text,expected,url', [
    ('你确定?', '你确定？', None),
    ('太漂亮了!', '太漂亮了！', None),
    ('我只是...', '我只是…', None),
    ('版本3.1上线了。', '版本3.1上线了', None),
    ('版本3.1.', '版本3.1', None),
    ('https://example.invalid/a.b?x=1:y,z&n=3.7#go',
     'https://example.invalid/a.b?x=1:y,z&n=3.7#go',
     'https://example.invalid/a.b?x=1:y,z&n=3.7#go'),
    ('http://example.invalid:8080/files/a.', 'http://example.invalid:8080/files/a.',
     'http://example.invalid:8080/files/a.'),
])
def test_first_and_bulk_publication_preserve_marks_and_atomic_url(
        case, with_mapping, text, expected, url):
    manager, job, root = case
    source = root/'final.zh.en.union.final.srt'
    automatic = root/'final.round2.zh.srt'
    final = root/'final.zh.srt'
    save_srt(str(source), [Subtitle(1, '00:00:00,000', '00:00:02,000', 'A sword!'),
                          Subtitle(2, '00:00:10,000', '00:00:24,000', 'Read this line.')])
    save_srt(str(automatic), [Subtitle(1, '00:00:00,000', '00:00:02,000', '一把迅刀！'),
                             Subtitle(2, '00:00:10,000', '00:00:24,000', text)])
    mapping = root/'final.zh.display-map.json'
    mapping.write_text(json.dumps({'1': [{'start':'00:00:00,000','end':'00:00:02,000'}],
        '2': [{'start':'00:00:10,000','end':'00:00:17,000'},
              {'start':'00:00:17,000','end':'00:00:24,000'}]}), encoding='utf-8')
    if with_mapping:
        job['artifacts'][mapping.name] = str(mapping)
    manager._save(job)
    _publish_final(str(automatic), str(final), str(mapping) if with_mapping else None)
    originals = {p:p.read_bytes() for p in (source, automatic, final, mapping)}

    def untouched_display(path):
        rows = [r for r in parse_srt(str(path)) if timestamp_to_ms(r.start) >= 10000]
        assert ''.join(r.text for r in rows) == expected
        if url is not None:
            assert any(url in r.text for r in rows), 'URL split across display cues'
        return [(r.start, r.end, r.text) for r in rows]

    initial = untouched_display(final)
    body = request(manager.subtitles(job['id']))
    body['items'][0].update(text='一把剑！', reason='只修正第一条普通Sword，不改第二条')
    result = manager.bulk_update_subtitles(job['id'], body)
    assert result['changed_ids'] == [1]
    assert result['items'][0]['effective_text'] == '一把剑！'
    assert result['items'][1]['effective_text'] == text
    assert untouched_display(root/'final.reviewed.zh.srt') == initial
    assert all(p.read_bytes() == data for p, data in originals.items())


@pytest.mark.parametrize('suffix', ['。', '。。'])
def test_display_stop_cleanup_keeps_url_terminal_ascii_dot(suffix):
    from pipeline.postprocess.punctuation import strip_display_full_stops
    url = 'https://example.invalid/a.'
    assert strip_display_full_stops(url + suffix) == url


def test_mapping_cut_keeps_url_dot_without_orphan_sentence_stop():
    from pipeline.display_cues import render_final_subtitles
    url = 'https://example.invalid/a.'
    text = '看' + url + '。再看别处！'
    rows = render_final_subtitles([
        Subtitle(1, '00:00:00,000', '00:00:14,000', text),
    ], {'1': [{'start':'00:00:00,000','end':'00:00:07,000'},
              {'start':'00:00:07,000','end':'00:00:14,000'}]})
    assert any(url in row.text for row in rows)
    assert all(not row.text.startswith(('。', '，', '！', '？')) for row in rows)
    letters = lambda value: ''.join(c for c in value if c.isalnum())
    assert letters(''.join(row.text for row in rows)) == letters(text)
