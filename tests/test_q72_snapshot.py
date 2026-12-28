"""Correction tables must respect both the language and the task snapshot."""
import json
import os
import sqlite3
from contextlib import closing
from pathlib import Path

import pytest

from pipeline.long_video import _write_union
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.preprocess import en_entity_normalize as en
from pipeline.preprocess.source_arbitration import ArbitrationKnowledge


def _union(root, text, lang):
    src = str(root / 'src.srt')
    dest = str(root / 'union.srt')
    save_srt(src, [Subtitle(1, '00:00:00,000', '00:00:02,000', text)])
    _write_union(src, src, dest, lang, data_dir=str(root))
    return parse_srt(dest)[0].text


@pytest.mark.parametrize('lang,source,want', [
    ('ko', 'TEAMS DREAMS AMS ams를 AMS2 Aimeis', 'TEAMS DREAMS 에이메스 에이메스를 AMS2 에이메스'),
    ('ja', 'TEAMS DREAMS AMS ams Aimeis エイムス', 'TEAMS DREAMS AMS ams Aimeis エイメス'),
    ('ko', '금이를 만나서 금이 가다 エイムス', '금희를 만나서 금이 가다 エイムス'),
    ('ja', '금이를 만나서 エイムス', '금이를 만나서 エイメス'),
])
def test_scoped_union_and_arbitration(tmp_path, lang, source, want):
    table = Path('data/asr_corrections.json').read_bytes()
    (tmp_path / 'asr_corrections.json').write_bytes(table)
    knowledge = ArbitrationKnowledge.from_data_dir(str(tmp_path), source_language=lang)
    assert knowledge.normalize_via_corrections(source) == want
    assert _union(tmp_path, source, lang) == want


def test_snapshot_replacement_same_size_and_timestamp(tmp_path):
    table = tmp_path / 'asr_corrections_en.json'
    for word in ['First', 'Other']:
        table.write_text(json.dumps({'TestVariant': word}), encoding='utf8')
        os.utime(table, (1234567890, 1234567890))
        assert en._load_en_corrections(str(tmp_path)) == {'TestVariant': word}
        assert _union(tmp_path, 'The TestVariant arrived.', 'en') == f'The {word} arrived.'
        audit = (tmp_path / 'union.srt.source-changes.json').read_text(encoding='utf8')
        assert 'asr_normalize_primary' in audit


def test_glossary_changed_in_place(tmp_path):
    with closing(sqlite3.connect(tmp_path / 'glossary.db')) as db:
        db.execute('CREATE TABLE glossary(source_language, target_language, source_term, target_term)')
        for name in ['WordOne', 'WordTwo']:
            db.execute('DELETE FROM glossary')
            db.execute("INSERT INTO glossary VALUES ('en','zh-CN',?,?)", (name, '测试'))
            db.commit()
            text = name.lower()
            assert en.normalize_en_entities(text, data_dir=str(tmp_path)).text == name
            assert _union(tmp_path, text, 'en') == name


@pytest.mark.parametrize('lang,source,want', [
    ('ja', 'AMS エイムス', 'LOCAL エイムス'),
    ('ko', 'AMS 금이를', 'LOCAL 금이를'),
])
def test_task_table_does_not_fall_back_to_shipped_rules(tmp_path, lang, source, want):
    (tmp_path / 'asr_corrections.json').write_text('{"AMS":"LOCAL"}', encoding='utf8')
    assert _union(tmp_path, source, lang) == want


def test_table_only_snapshot_does_not_create_database(tmp_path):
    (tmp_path / 'asr_corrections.json').write_text('{"AMS":"LOCAL"}', encoding='utf8')
    _union(tmp_path, 'AMS 입니다', 'ko')
    assert not (tmp_path / 'glossary.db').exists()


def test_read_only_arbitration_seeds_without_editing_user_database(tmp_path):
    from pipeline.preprocess.glossary import GlossaryDB
    from pipeline.preprocess.source_arbitration import arbitrate_candidates
    from pipeline.candidates import SourceCandidate

    db = tmp_path / 'glossary.db'
    GlossaryDB(str(db)).insert('架空市', '自定义', game='wuwa', category='location',
                              source_language='ja')
    before = db.read_bytes()
    terms = [dict(source=x, target=y, category='location')
             for x, y in [('架空市', '不覆盖'), ('場所', '地点')]]
    (tmp_path / 'ja_place_terms.json').write_text(json.dumps(dict(
        source_language='ja', target_language='zh-CN', terms=terms)), encoding='utf8')
    knowledge = ArbitrationKnowledge.from_data_dir(str(tmp_path), source_language='ja')
    assert knowledge.source_to_target['架空市'] == '自定义'
    assert knowledge.source_to_target['場所'] == '地点'
    cue = SourceCandidate('test', '00:00:00,000', '00:00:02,000', primary_evidence='場所です')
    assert arbitrate_candidates([cue], source_language='ja', data_dir=str(tmp_path))
    assert db.read_bytes() == before


def test_independent_english_snapshots(tmp_path):
    from concurrent.futures import ThreadPoolExecutor
    tasks = []
    for name in ('Alpha', 'Beta'):
        root = tmp_path / name
        root.mkdir()
        with closing(sqlite3.connect(root / 'glossary.db')) as db:
            db.execute('CREATE TABLE glossary(source_language, target_language, source_term, target_term)')
            db.execute("INSERT INTO glossary VALUES ('en','zh-CN',?,?)", (name, '测试'))
            db.commit()
        (root / 'asr_corrections_en.json').write_text(json.dumps({'Foo': name}), encoding='utf8')
        tasks.append(en.snapshot_normalizer(str(root)))
    with ThreadPoolExecutor(max_workers=2) as pool:
        assert list(pool.map(lambda fn: fn('Foo').text, tasks * 4)) == ['Alpha', 'Beta'] * 4


def test_preparation_refuses_mixed_snapshots(tmp_path, monkeypatch):
    from pipeline.preprocess import asr_normalize as asr
    table = tmp_path / 'asr_corrections_en.json'
    table.write_text('{"Song":"Before"}', encoding='utf8')
    normalize = asr.normalize_asr_text

    def switch_table(text, corrections):
        table.write_text('{"Song":"After"}', encoding='utf8')
        return normalize(text, corrections)

    monkeypatch.setattr(asr, 'normalize_asr_text', switch_table)
    with pytest.raises(ValueError, match='快照'):
        _union(tmp_path, 'Song is here.', 'en')
    assert not (tmp_path / 'union.srt.prepare-cache.json').exists()
    assert not (tmp_path / 'union.srt').exists()


def test_changed_place_table_invalidates_japanese_cache(tmp_path):
    from pipeline.long_video import _union_cache_fingerprint
    source = str(tmp_path / 'src.srt')
    Path(source).write_bytes(b'fixture')
    def fingerprint():
        return _union_cache_fingerprint(source, source, 'ja', str(tmp_path))
    old = fingerprint()
    (tmp_path / 'ja_place_terms.json').write_text('{"terms":[]}', encoding='utf8')
    assert fingerprint() != old


def test_scoped_alias_order_and_replacement_literal():
    from pipeline.preprocess.asr_normalize import normalize_asr_text
    pairs = {'AMS': 'X', 'AMS B': r'Y\1', 'X': 'Z'}
    knowledge = ArbitrationKnowledge(asr_corrections=pairs)
    for func in (knowledge.normalize_via_corrections, lambda text: normalize_asr_text(text, pairs)):
        assert func('AMS B ams TEAMS') == r'Y\1 Z TEAMS'


def test_english_guard_keeps_glossary_and_uses_only_english_aliases(tmp_path):
    from pipeline.preprocess.glossary import GlossaryDB

    db = tmp_path / 'glossary.db'
    GlossaryDB(str(db)).insert('FirstName', '名字', game='wuwa', source_language='en')
    db_bytes = db.read_bytes()
    (tmp_path / 'asr_corrections_en.json').write_text('{"OldName":"FirstName"}', encoding='utf8')
    (tmp_path / 'asr_corrections.json').write_text('{"OldName":"Other"}', encoding='utf8')
    knowledge = ArbitrationKnowledge.from_data_dir(str(tmp_path), source_language='en')
    assert knowledge.source_to_target['FirstName'] == '名字'
    assert '名字' in knowledge.known_target_terms
    assert knowledge.normalize_via_corrections('OldName') == 'FirstName'
    assert db.read_bytes() == db_bytes
