"""Synthetic retry-policy regressions; no provider or shared data writes."""
import json

import pytest

from pipeline import main
from pipeline.translate.llm import TranslateResult
from tests.test_cancellation import _minimal_pipeline


def _setup(tmp_path, monkeypatch, source_text, rows, translations):
    _minimal_pipeline(monkeypatch)
    source = tmp_path / 'source.srt'
    output = tmp_path / 'output.srt'
    manifest = tmp_path / 'manifest.json'
    source.write_text('1\n00:00:00,000 --> 00:00:02,000\n' + source_text + '\n', encoding='utf-8')

    class Glossary:
        def extract_from_text(self, text, game='wuwa', source_language='en'):
            return {term: target for term, target, category in rows
                    if term.casefold() in text.casefold()}

        def list_all(self, game='wuwa', source_language='en'):
            return [{'source_term': term, 'target_term': target, 'category': category}
                    for term, target, category in rows]

    calls = []

    class Translator:
        def translate(self, batch, **kwargs):
            calls.append([item.id for item in batch])
            text = translations[min(len(calls) - 1, len(translations) - 1)]
            return [TranslateResult(id=item.id, original=item.text, translated=text) for item in batch]

    monkeypatch.setattr(main, 'load_glossary_db', lambda *args, **kwargs: Glossary())
    monkeypatch.setattr(main, 'create_translator', lambda **kwargs: Translator())
    args = dict(model='synthetic', api_key='synthetic', batch_size=1,
                dedupe=False, manifest_path=str(manifest))
    return source, output, manifest, calls, args


@pytest.mark.parametrize('source,term,target,category,translated', [
    ('>> One shot, one kill.', 'One shot', '秒了', 'meta', '一击必杀'),
    ('Launch attack now', 'Launch attack', '击飞攻击', 'combat', '现在发起攻击'),
    ('She is stun-locked by that trailer', 'stun-locked', '连续眩晕', 'combat', '她被那支预告片震住了'),
])
def test_ordinary_multiword_or_hyphenated_expression_does_not_retry(
        tmp_path, monkeypatch, source, term, target, category, translated):
    src, out, manifest, calls, args = _setup(
        tmp_path, monkeypatch, source, [(term, target, category)], [translated])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    assert calls == [[1]]
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    assert saved['options']['term_retry_policy'] == 'classified-pairs-v1'
    assert not saved['batches']['0'].get('validation_events')


def test_hard_target_collision_does_not_promote_an_unrelated_soft_source(tmp_path, monkeypatch):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch,
        'A common phrase', [('Official Name', '同名', 'character'),
                            ('common phrase', '同名', 'meta')], ['一句普通表达'])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    assert calls == [[1]]


@pytest.mark.parametrize('term,target,category', [
    ('Official Name', '正式专名', 'character'),
    ('C6', '六命', 'meta'),
    ('50% bonus', '百分之五十加成', 'combat'),
])
def test_official_names_and_explicit_numeric_ui_still_retry(
        tmp_path, monkeypatch, term, target, category):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch,
        term + ' is here', [(term, target, category)], ['来了', target + '来了'])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    assert calls == [[1], [1]]
    events = json.loads(manifest.read_text(encoding='utf-8'))['batches']['0']['validation_events']
    assert events[0]['kind'] == 'missing_required_terms'


def test_task_confirmed_soft_term_is_required_last(tmp_path, monkeypatch):
    import pipeline.task_evidence as evidence
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch,
        'One shot, one kill.', [('One shot', '秒了', 'meta')], ['一击必杀', '秒了'])
    monkeypatch.setattr(evidence, 'term_evidence_for_cues', lambda pack, cues, lang: {
        cue.id: [{'source': 'one shot', 'target': '秒了'}] for cue in cues})
    assert main.run_pipeline(str(src), str(out), video_context={'task_evidence': {'synthetic': True}}, **args) == 0
    assert calls == [[1], [1]]


@pytest.mark.parametrize('legacy', [False, True])
def test_successful_resume_preserves_policy_and_does_not_call_provider(tmp_path, monkeypatch, legacy):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch,
        'One shot, one kill.', [('One shot', '秒了', 'meta')], ['秒了'])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    if legacy:
        saved['options'].pop('term_retry_policy', None)
        manifest.write_text(json.dumps(saved), encoding='utf-8')
    calls.clear()
    assert main.run_pipeline(str(src), str(out), resume=True, **args) == 0
    assert calls == []
    options = json.loads(manifest.read_text(encoding='utf-8'))['options']
    if legacy:
        assert 'term_retry_policy' not in options
    else:
        assert options['term_retry_policy'] == 'classified-pairs-v1'


@pytest.mark.parametrize('legacy', [False, True])
def test_unfinished_resume_preserves_its_retry_policy(tmp_path, monkeypatch, legacy):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch,
        'One shot, one kill.', [('One shot', '秒了', 'meta')], ['秒了'])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    if legacy:
        saved['options'].pop('term_retry_policy', None)
    saved['batches']['0']['state'] = 'failed'
    saved['batches']['0']['results'] = []
    manifest.write_text(json.dumps(saved), encoding='utf-8')
    calls.clear()
    class OldTranslator:
        def translate(self, batch, **kwargs):
            calls.append([item.id for item in batch])
            return [TranslateResult(id=item.id, original=item.text, translated='一击必杀') for item in batch]
    monkeypatch.setattr(main, 'create_translator', lambda **kwargs: OldTranslator())
    assert main.run_pipeline(str(src), str(out), resume=True, **args) == 0
    assert calls == ([[1], [1], [1]] if legacy else [[1]])
    options = json.loads(manifest.read_text(encoding='utf-8'))['options']
    if legacy:
        assert 'term_retry_policy' not in options
    else:
        assert options['term_retry_policy'] == 'classified-pairs-v1'


def test_unknown_retry_policy_refused_before_provider(tmp_path, monkeypatch):
    src, out, manifest, calls, args = _setup(tmp_path, monkeypatch,
        'Hello', [], ['你好'])
    assert main.run_pipeline(str(src), str(out), **args) == 0
    saved = json.loads(manifest.read_text(encoding='utf-8'))
    saved['options']['term_retry_policy'] = 'unknown'
    manifest.write_text(json.dumps(saved), encoding='utf-8')
    before = manifest.read_bytes()
    calls.clear()
    with pytest.raises(ValueError, match='重试'):
        main.run_pipeline(str(src), str(out), resume=True, **args)
    assert calls == []
    assert manifest.read_bytes() == before


@pytest.mark.parametrize('key,old,new', [
    ('term_retry_policy', None, 'classified-pairs-v1'),
    ('term_retry_policy', 'classified-pairs-v1', None),
    ('source_normalization_policy', None, 'exact-separator-v1'),
    ('source_normalization_policy', 'exact-separator-v1', None),
])
def test_rebase_rejects_cross_policy_migration(tmp_path, key, old, new):
    source = tmp_path / 'source.srt'
    source.write_text('synthetic', encoding='utf-8')
    prior = {'options': {}, 'entries': [], 'batches': {}}
    options = {}
    if old is not None:
        prior['options'][key] = old
    if new is not None:
        options[key] = new
    with pytest.raises(ValueError, match='策略'):
        main._rebase_round_one_manifest(prior, str(source), options, [], [])
