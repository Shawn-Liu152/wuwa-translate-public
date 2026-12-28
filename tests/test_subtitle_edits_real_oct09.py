"""Real captured semantic/display replay; no model, media, or original edits."""
import hashlib
import json
import os
import shutil
from pathlib import Path

import pytest

from tests.test_web_jobs import manager, _write_job


def test_three_real_unflagged_sword_corrections_replay(manager, tmp_path, monkeypatch):
    fixture = os.getenv('SUBTITLE_TERM_REAL_FIXTURE')
    audit_path = os.getenv('SUBTITLE_TERM_REAL_AUDIT')
    if not fixture or not audit_path:
        pytest.skip('Captured developmental replay supplied explicitly')
    fixture = Path(fixture)
    audit = json.loads(Path(audit_path).read_text(encoding='utf-8'))
    selected = {46, 83, 122}
    audited = {r['id']:r for r in audit['rows']}
    assert all(not audited[i]['risks'] for i in selected)
    job = _write_job(manager, tmp_path, status='completed')
    task = Path(job['workspace'])
    originals = {}
    for name in ('final.zh.en.union.final.srt', 'final.round2.zh.srt', 'final.zh.display-map.json'):
        originals[name] = (fixture/name).read_bytes()
        shutil.copy2(fixture/name, task/name)
    job['artifacts'] = {name:str(task/name) for name in originals}
    manager._save(job)
    monkeypatch.setattr(manager, '_remember_review_edit', lambda *a, **k: pytest.fail('TM write'))
    before = manager.subtitles(job['id'])
    assert len(before['items']) == 152
    payload = {key:before[key] for key in ('generation', 'canonical_source_sha256',
        'automatic_translation_sha256', 'edit_version')}
    payload.update(authorization='ai_batch_edit',items=[])
    for row in before['items']:
        if row['source_id'] in selected:
            assert 'Sword' in row['source'] and '迅刀' in row['effective_text']
            assert not row['risk_keys']
            payload['items'].append({'source_id':row['source_id'],'source_sha256':row['source_sha256'],
                'expected_text':row['effective_text'],'text':row['effective_text'].replace('迅刀','剑'),
                'reason':'当前原文举剑或锻剑，没有武器类别依据；仅修正普通Sword词义'})
    after = manager.bulk_update_subtitles(job['id'],payload)
    assert set(after['changed_ids']) == selected
    assert after['edit_version'] == 1
    assert manager._subtitle_edits_current(manager._load(job['id']))
    previous = {r['source_id']:r for r in before['items']}
    for row in after['items']:
        if row['source_id'] in selected:
            assert row['effective_text'] == previous[row['source_id']]['effective_text'].replace('迅刀','剑')
        else:
            assert row['effective_text'] == previous[row['source_id']]['effective_text']
        assert row['automatic_text'] == previous[row['source_id']]['automatic_text']
    for name, data in originals.items():
        assert (fixture/name).read_bytes() == data
        assert (task/name).read_bytes() == data
    state=json.loads((task/'final.zh.subtitle-edits.json').read_text(encoding='utf-8'))
    assert len(state['history']) == 3
    assert all(x['human_gold'] is False for x in state['history'])
    receipt = {'scope':'captured semantic/display replay; not a cold translation or quality score',
        'source_ids':sorted(selected),'semantic_rows':len(before['items']), 'actual_model_requests':0,
        'original_unchanged':True,'unchanged_semantic_rows':149,'human_gold':False,
        'canonical_source_sha256':before['canonical_source_sha256'],
        'automatic_translation_sha256':before['automatic_translation_sha256'],
        'reviewed_sha256':hashlib.sha256((task/'final.reviewed.zh.srt').read_bytes()).hexdigest(),
        'materialized_current':True}
    output=os.getenv('SUBTITLE_TERM_REPLAY_RECEIPT')
    if output and not Path(output).exists():
        Path(output).write_text(json.dumps(receipt,ensure_ascii=False,indent=2),encoding='utf-8')
