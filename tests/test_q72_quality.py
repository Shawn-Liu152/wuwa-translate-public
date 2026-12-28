"""q72 semantic evidence, draft validation and subtitle timing contracts."""
import json
from pathlib import Path

import pytest

from pipeline import long_video as lv, main
from pipeline.candidates import SourceCandidate
from pipeline.display_cues import _ease_fast_neighbors, _balance_reading_time
from pipeline.local_transcribe import build_windows
from pipeline.parser.srt_parser import Subtitle, save_srt
from pipeline.postprocess.validate import check_review_residue, ValidationError
from pipeline.preprocess.source_arbitration import ArbitrationKnowledge, _extract_entity_candidates
from pipeline.risk_queue import _semantic_marker_issues, build_risk_queue
from pipeline.risk_queue_store import load_round2_results, save_generated_risks
from pipeline.translate.context_evidence import context_resolution_unverified
from pipeline.translate.prompt_builder import load_prompt_builder


def cue(i, text):
    return Subtitle(i, f'00:00:{i:02},000', f'00:00:{i+1:02},000', text)


@pytest.mark.parametrize('language', ['ja', 'ko', 'en'])
def test_hard_terms_bind_to_targets_only(language):
    builder = load_prompt_builder('data', language)
    rows = [cue(1, 'Cartia'), cue(2, 'Fine')]
    assert 'Cartia →' not in builder.build(rows[1:], all_subs=rows)
    assert 'Cartia → 卡提希娅（仅限 ID 1）' in builder.build(rows, all_subs=rows)
    builder.tricky_scope = 'legacy-context'
    assert 'Cartia → 卡提希娅' in builder.build(rows[1:], all_subs=rows)
    assert 'Cartia →' not in builder._target_tricky_terms([cue(3, 'XCartia')])


def test_paid_tricky_prompt_version(tmp_path):
    path = tmp_path / 'm.json'
    assert main._hard_term_scope(path, False, False) == 'target-id-v1'
    path.write_text(json.dumps(dict(schema_version=1, options={})))
    assert main._hard_term_scope(path, True, False) == 'legacy-context'
    path.write_text(json.dumps(dict(schema_version=1, options=dict(hard_term_scope='future'))))
    with pytest.raises(ValueError):
        main._hard_term_scope(path, True, False)


@pytest.mark.parametrize('language,source', [('ko', '만약 실패하면 다시 해'), ('ja', 'もし失敗したら')])
def test_canonical_source_drives_semantic_review(language, source):
    row = cue(1, source)
    candidate = SourceCandidate('x', row.start, row.end, primary_evidence='OK',
                                source_language=language, secondary_evidence=source)
    canonical = lv._canonical_risk_candidates([candidate], [row])
    risk, = build_risk_queue(canonical, [cue(1, '再来。')], {}, source_language=language)
    assert risk.source_text == source
    assert 'condition_marker_missing' in risk.reasons
    assert canonical[0].primary_evidence == 'OK' and not candidate.canonical_source_text
    assert lv._canonical_risk_candidates([candidate], [row, row]) == [candidate]


def test_residue_is_scoped_to_id_and_script():
    items = [dict(subtitle_id=1, review_required=True, reasons=['hangul_residue'], state='review')]
    assert check_review_residue([cue(1, '我是히프리。'), cue(2, '第二句')], items)
    for bad in ([cue(1, '我是히프리カ。')], [cue(1, '正常'), cue(2, '가')]):
        with pytest.raises(ValidationError):
            check_review_residue(bad, items)
    items[0]['state'] = 'resolved'
    with pytest.raises(ValidationError):
        check_review_residue([cue(1, '히프리')], items)


def test_original_entity_spelling_and_copula():
    ko = ArbitrationKnowledge(source_language='ko')
    ja = ArbitrationKnowledge(source_language='ja')
    assert _extract_entity_candidates('도착합니다 히프리였습니다 메카우터가', ko) == ['히프리', '메카우터가']
    assert _extract_entity_candidates('ウルトラメカウター', ja) == ['ウルトラメカウター']
    assert _extract_entity_candidates('メカウター', ja) == ['メカウター']
    assert _extract_entity_candidates('메카우터입니다', ko) == ['메카우터']


@pytest.mark.parametrize('prefix', ['もしもし', 'たとえば', '例えば'])
def test_keep_real_condition_after_greeting(prefix):
    assert 'condition_marker_missing' not in _semantic_marker_issues(prefix + '。', '喂。', 'ja')
    assert 'condition_marker_missing' in _semantic_marker_issues(prefix + '、もし失敗したら', '失败。', 'ja')
    assert context_resolution_unverified('They arrived.', '他们到了。', {}, 'en')


def test_adjust_only_continuous_speech():
    spans = [dict(start=0, end=4500), dict(start=4500, end=5000)]
    pieces = ['一' * 10, '二' * 12]
    times = [0, 4500, 5000]
    balanced = _ease_fast_neighbors(pieces, times, spans)
    assert balanced[0] == 0 and balanced[-1] == 5000 and 3500 <= balanced[1] <= 4100
    spans[1]['start'] += 150
    assert _ease_fast_neighbors(pieces, times, spans) == times
    assert _balance_reading_time(['一' * 6, '二' * 20], [0, 1000, 2000]) == [0, 462, 2000]


def test_long_audio_window_is_covered_without_duplication():
    windows = build_windows([dict(key='long', start='00:00:00,000', end='00:08:00,000')])
    assert windows[0].start_ms == 0 and windows[-1].end_ms == 481500
    assert all(w.end_ms - w.start_ms <= 60000 for w in windows)
    assert all(a.end_ms == b.start_ms for a, b in zip(windows, windows[1:]))


def test_window_evidence_keeps_completed_keys_and_drops_stale_outputs(tmp_path, monkeypatch):
    risk, result = tmp_path / 'risks.json', tmp_path / 'result.json'
    save_generated_risks(risk, [dict(key=str(i), start=cue(i, '').start, end=cue(i, '').end,
                                     needs_audio_evidence=True) for i in (1, 3, 9)])
    def worker(cmd, cancel):
        windows = json.loads(Path(cmd[cmd.index('--windows-json') + 1]).read_text(encoding='utf8'))
        save_srt(windows[0]['output'], [cue(1, 'alpha'), cue(3, 'beta')])
        save_srt(windows[1]['output'], [])
        return 1

    def run(fn):
        monkeypatch.setattr(lv, '_run_cancellable', fn)
        lv._collect_local_evidence('sample.mp4', str(risk), str(result), str(tmp_path), 'medium')
        return {i['key']: i for i in load_round2_results(result)['items']}

    found = run(worker)
    assert found['1']['local_evidence_text'] == 'alpha'
    assert found['3']['local_evidence_text'] == 'beta'
    assert found['9']['state'] == 'failed'
    assert all(not item['local_evidence_text'] and item['state'] == 'failed'
               for item in run(lambda *_: 1).values())


def test_split_evidence_is_reassembled_only_if_all_windows_are_present(tmp_path, monkeypatch):
    risk, result = tmp_path / 'risks.json', tmp_path / 'results.json'
    save_generated_risks(risk, [dict(key='long', start='00:00:00,000', end='00:01:10,000',
                                     needs_audio_evidence=True)])
    for complete in (True, False):
        def worker(cmd, cancel):
            specs = json.loads(Path(cmd[cmd.index('--windows-json') + 1]).read_text(encoding='utf8'))
            save_srt(specs[0]['output'], [cue(1, 'first')])
            if complete:
                save_srt(specs[1]['output'], [Subtitle(2, '00:01:01,000', '00:01:02,000', 'last')])
            return 0 if complete else 1
        monkeypatch.setattr(lv, '_run_cancellable', worker)
        lv._collect_local_evidence('sample.mp4', str(risk), str(result), str(tmp_path), 'medium')
        row, = load_round2_results(result)['items']
        assert row['state'] == ('pending' if complete else 'failed')
        assert lv._local_evidence_text(row) == ('first last' if complete else '')
