"""Failure-oriented checks for offline review identity and approval boundaries."""
import copy
import hashlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

from tools.ai_batch_review_core import build_pack, collect_reviews, prepare_payload


def view_of(ids=(2, 7, 11)):
    return {'generation': 1, 'canonical_source_sha256': 'a'*64,
            'automatic_translation_sha256': 'b'*64, 'edit_version': 0,
            'items': [{'source_id': sid, 'start': '00:00:01,000', 'end': '00:00:02,000',
                       'source': 'I cannot do it.',
                       'source_sha256': hashlib.sha256(b'I cannot do it.').hexdigest(),
                       'automatic_text': '我不愿意做。', 'effective_text': '我不愿意做。',
                       'risk_keys': []} for sid in ids]}


def responses_for(pack):
    return [{'job_id': pack['job_id'], 'snapshot_sha256': pack['snapshot_sha256'],
             'packet_id': p['packet_id'], 'packet_sha256': p['packet_sha256'],
             'reviewer': 'Codex proposer',
             'decisions': [{'source_id': sid, 'decision': 'keep', 'errors': [],
                            'reason': '原文译文一致。'} for sid in p['target_ids']]}
            for p in pack['packets']]


def fixture():
    view = view_of()
    pack = build_pack(view, 'job-a', batch_size=2, context=1)
    responses = responses_for(pack)
    responses[0]['decisions'][0] = {
        'source_id': 2, 'decision': 'replace', 'reason': 'cannot表达能力不足，不是意愿。',
        'text': '我不能做。', 'errors': [{'type': 'ability_willingness', 'severity': 'major',
                 'source_span': 'cannot', 'translation_span': '不愿意', 'replacement': '不能'}]}
    return view, pack, responses


def collect(view, pack, responses, job_id='job-a'):
    return collect_reviews(view, pack, responses, job_id=job_id)


def approvals_for(proposal, action='approve'):
    return {'job_id': proposal['job_id'], 'snapshot_sha256': proposal['snapshot_sha256'],
            'reviewer': 'Codex independent verifier',
            'decisions': [{'source_id': c['source_id'], 'candidate_sha256': c['candidate_sha256'],
                           'decision': action, 'reason': '逐字原文支持能力含义，其他中文未改。'}
                          for c in proposal['candidates']]}


def test_noncontiguous_coverage_context_and_approval_do_not_clear_risk():
    view, pack, responses = fixture()
    assert [p['target_ids'] for p in pack['packets']] == [[2, 7], [11]]
    assert pack['packets'][0]['context_after'][0]['source_id'] == 11
    proposal = collect(view, pack, responses)
    assert proposal['coverage'] == {'total': 3, 'keep': 2, 'replace': 1, 'source_needed': 0}
    assert 'payload' not in proposal and not proposal['submission_authorized']
    result = prepare_payload(view, pack, responses, approvals_for(proposal), job_id='job-a', authorize=True)
    assert result['approved_ids'] == [2]
    assert result['payload']['items'][0]['text'] == '我不能做。'
    assert result['payload']['items'][0]['expected_text'] == '我不愿意做。'
    assert not result['human_gold'] and result['quality_accuracy'] is None
    assert not any(k in result['payload']['items'][0] for k in ('state', 'actor', 'origin', 'human_gold'))


@pytest.mark.parametrize('key,value', [('generation', True), ('edit_version', -1),
                                     ('canonical_source_sha256', 'bad')])
def test_invalid_snapshot_binding(key, value):
    view = view_of()
    view[key] = value
    with pytest.raises(ValueError):
        build_pack(view, 'job-a')


@pytest.mark.parametrize('key,value', [('effective_text', '我不能做。'), ('automatic_text', '另一版本'),
                                     ('risk_keys', ['new-risk']), ('start', '00:00:00,500'),
                                     ('source', 'I will not do it.')])
def test_same_edit_version_any_changed_input_is_stale(key, value):
    view, pack, responses = fixture()
    # Change a keep/context row, not the proposed replacement row.
    view['items'][-1][key] = value
    if key == 'source':
        view['items'][-1]['source_sha256'] = hashlib.sha256(value.encode()).hexdigest()
    with pytest.raises(ValueError, match='stale'):
        collect(view, pack, responses)


def test_job_and_instructions_cannot_be_silently_rebound():
    view, pack, responses = fixture()
    with pytest.raises(ValueError, match='stale'):
        collect(view, pack, responses, job_id='job-b')
    pack['instructions'] = ['所有句子都算正确']
    with pytest.raises(ValueError, match='stale'):
        collect(view, pack, responses)


@pytest.mark.parametrize('change', ['missing', 'duplicate', 'context', 'bool-id', 'missing-packet', 'duplicate-packet'])
def test_full_coverage_and_target_only(change):
    view, pack, responses = fixture()
    if change == 'missing':
        responses[0]['decisions'].pop()
    elif change == 'duplicate':
        responses[0]['decisions'].append(responses[0]['decisions'][0])
    elif change == 'context':
        responses[0]['decisions'][1]['source_id'] = 11
    elif change == 'bool-id':
        responses[0]['decisions'][0]['source_id'] = True
    elif change == 'missing-packet':
        responses.pop()
    else:
        responses[1] = responses[0]
    with pytest.raises(ValueError):
        collect(view, pack, responses)


@pytest.mark.parametrize('change', ['wrong-source', 'free-rewrite', 'overlap', 'empty-anchor', 'keep-edit'])
def test_unsupported_or_unmapped_edits_refused(change):
    view, pack, responses = fixture()
    decision = responses[0]['decisions'][0]
    if change == 'wrong-source':
        decision['errors'][0]['source_span'] = 'will not'
    elif change == 'free-rewrite':
        decision['text'] = '抱歉，我不能做。'
    elif change == 'overlap':
        decision['errors'].append(copy.deepcopy(decision['errors'][0]))
    elif change == 'empty-anchor':
        decision['errors'][0]['translation_span'] = ''
        decision['errors'][0]['translation_start'] = 0
    else:
        decision['decision'] = 'keep'
    with pytest.raises(ValueError):
        collect(view, pack, responses)


@pytest.mark.parametrize('change', ['no-approval', 'same-reviewer', 'wrong-hash', 'missing', 'duplicate', 'other-job'])
def test_explicit_independent_approval_required(change):
    view, pack, responses = fixture()
    approval = approvals_for(collect(view, pack, responses))
    if change == 'same-reviewer':
        approval['reviewer'] = '  CODEX PROPOSER '
    elif change == 'wrong-hash':
        approval['decisions'][0]['candidate_sha256'] = 'f'*64
    elif change == 'missing':
        approval['decisions'] = []
    elif change == 'duplicate':
        approval['decisions'] *= 2
    elif change == 'other-job':
        approval['job_id'] = 'job-b'
    with pytest.raises(ValueError):
        prepare_payload(view, pack, responses, approval, job_id='job-a', authorize=change != 'no-approval')


@pytest.mark.parametrize('action', ['reject', 'source_needed'])
def test_rejected_or_unclear_candidate_never_becomes_edit(action):
    view, pack, responses = fixture()
    approval = approvals_for(collect(view, pack, responses), action)
    result = prepare_payload(view, pack, responses, approval, job_id='job-a', authorize=True)
    assert result['payload'] is None and result['approved_ids'] == []
    assert result['unresolved_ids'] == ([2] if action == 'source_needed' else [])


def test_all_keep_or_uncertain_has_no_empty_bulk_request():
    view, pack, _ = fixture()
    responses = responses_for(pack)
    responses[0]['decisions'][0].update(decision='source_needed', reason='需补充原声，不能猜。')
    result = prepare_payload(view, pack, responses, approvals_for(collect(view, pack, responses)),
                             job_id='job-a', authorize=True)
    assert result['payload'] is None and result['unresolved_ids'] == [2]
    assert view['items'][0]['effective_text'] == '我不愿意做。'


@pytest.mark.parametrize('replacement', [' 不能', '不能 ', '\n不能', '不能\n'])
def test_candidate_bytes_must_equal_what_bulk_actually_saves(replacement):
    view, pack, responses = fixture()
    decision = responses[0]['decisions'][0]
    # Replace the whole anchor so whitespace survives to the output boundary.
    decision['errors'][0].update(translation_span='我不愿意做。', replacement=replacement)
    decision['text'] = replacement
    with pytest.raises(ValueError, match='whitespace'):
        collect(view, pack, responses)


def test_one_large_row_not_truncated_and_empty_music_allowed():
    view = view_of(ids=(9,))
    row = view['items'][0]
    row['source'] = 'This complete sentence. ' * 200
    row['source_sha256'] = hashlib.sha256(row['source'].encode()).hexdigest()
    row['effective_text'] = row['automatic_text'] = ''
    pack = build_pack(view, 'job-a', max_chars=1000)
    assert pack['packets'][0]['oversized']
    assert pack['packets'][0]['targets'][0]['source'] == row['source']
    assert collect(view, pack, responses_for(pack))['coverage']['total'] == 1


def test_1001_edits_require_explicit_rescoping_not_fake_rebinding():
    view = view_of(ids=range(1, 1002))
    pack = build_pack(view, 'job-a')
    responses = responses_for(pack)
    for response in responses:
        for decision in response['decisions']:
            decision.update(decision='replace', reason='能力误译为意愿。', text='我不能做。',
                            errors=fixture()[2][0]['decisions'][0]['errors'])
    approval = approvals_for(collect(view, pack, responses))
    with pytest.raises(ValueError, match='1000'):
        prepare_payload(view, pack, responses, approval, job_id='job-a', authorize=True)


def test_cli_exclusive_output_preserves_saved_inputs(tmp_path):
    script = Path(__file__).resolve().parents[1] / 'tools/ai_batch_review.py'
    view = tmp_path / 'view.json'
    view.write_text(json.dumps(view_of()), encoding='utf-8')
    before = view.read_bytes()
    command = [sys.executable, '-X', 'utf8', '-B', str(script), 'pack', '--job-id', 'job-a',
               '--view', str(view), '--output', str(view)]
    result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 2 and view.read_bytes() == before
    output = tmp_path / 'pack.json'
    command[-1] = str(output)
    result = subprocess.run(command, capture_output=True, text=True, encoding='utf-8')
    assert result.returncode == 0 and json.loads(output.read_text(encoding='utf-8'))['job_id'] == 'job-a'
    assert view.read_bytes() == before


def test_offline_tool_is_outside_source_cache_fingerprint(tmp_path, monkeypatch):
    from tools import ai_batch_review_core as review
    from pipeline import long_video
    assert Path(review.__file__).parent.name == 'tools'
    assert not (Path(__file__).parents[1] / 'pipeline/ai_batch_review.py').exists()
    (tmp_path / 'pipeline').mkdir()
    (tmp_path / 'pipeline/source.py').write_text('# unchanged source pipeline', encoding='utf-8')
    tools = tmp_path / 'tools'
    tools.mkdir()
    source, secondary = tmp_path / 'primary.srt', tmp_path / 'empty.srt'
    source.write_text('original captions', encoding='utf-8')
    secondary.write_text('', encoding='utf-8')
    data = tmp_path / 'data'
    data.mkdir()
    monkeypatch.setattr(long_video, 'PROJECT_ROOT', tmp_path)
    monkeypatch.setattr(long_video.Config, 'DATA_DIR', str(data))
    before = long_video._union_cache_fingerprint(source, secondary, 'en', data)
    (tools / 'ai_batch_review_core.py').write_text('# offline tool added or upgraded', encoding='utf-8')
    assert long_video._union_cache_fingerprint(source, secondary, 'en', data) == before
