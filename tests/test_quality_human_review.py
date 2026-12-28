import copy
import pytest
from pipeline.quality_human_review import prepare_review, human_metrics, validate_labels


def fixture(tmp_path):
    cases = [{'id': 'a', 'language': 'en', 'source': 'Cannot jump.'}]
    runs = {
        'baseline': {'status': 'complete', 'rows': [{'case_id': 'a', 'source': 'Cannot jump.', 'round1': '不愿跳', 'translation': '不愿跳', 'risk_reasons': []}]},
        'candidate': {'status': 'complete', 'rows': [{'case_id': 'a', 'source': 'Cannot jump.', 'round1': '不愿跳', 'translation': '不能跳', 'risk_reasons': ['negation_missing']}]},
    }
    manifest = prepare_review(cases, runs, tmp_path/'review')
    labels = [{**row, 'source_usable': 'yes', 'correct': 'yes' if row['translation'] == '不能跳' else 'no',
               'severity': 'none' if row['translation'] == '不能跳' else 'major', 'needs_review': 'no' if row['translation'] == '不能跳' else 'yes',
               'error_types': 'ability_willingness', 'source_span': 'Cannot', 'review_notes': '示例测试数据，非真实审计',
               'reviewer': 'test-fixture-only', 'reviewed_at': '2026-10-01T12:00:00+08:00'} for row in manifest['observations']]
    return manifest, labels


def test_blank_labels_cannot_be_scored(tmp_path):
    m, _ = fixture(tmp_path)
    with pytest.raises(ValueError, match='incomplete'):
        validate_labels(m, m['observations'])


def test_dedup_and_actual_repair_metrics(tmp_path):
    m, rows = fixture(tmp_path)
    assert len(m['observations']) == 2 and len(m['uses']) == 4
    metrics = human_metrics(m, rows)
    assert metrics['candidate_repaired'] == 1 and metrics['candidate_degraded'] == 0
    assert metrics['runs']['candidate']['reviewer_repaired'] == 1
    assert metrics['runs']['baseline']['missed_risks'] == 1
    assert metrics['runs']['candidate']['false_risks'] == 0
    assert metrics['runs']['candidate']['risk_recall'] == 1.0
    assert metrics['candidate_comparison_by_cohort']['other-en']['repaired'] == 1


@pytest.mark.parametrize('field,value', [('source', 'Can jump.'), ('translation', 'new'), ('reviewer','Codex'), ('reviewed_at','2026-10-01T12:00:00'), ('source_span','unrelated')])
def test_tampering_and_invalid_human_fields_refused(tmp_path, field, value):
    m, rows = fixture(tmp_path)
    rows[0][field] = value
    with pytest.raises(ValueError):
        validate_labels(m, rows)


def test_missing_or_duplicate_not_partial_accuracy(tmp_path):
    m, rows = fixture(tmp_path)
    with pytest.raises(ValueError, match='Missing'):
        validate_labels(m, rows[:1])
    with pytest.raises(ValueError, match='duplicate'):
        validate_labels(m, rows+[copy.deepcopy(rows[0])])
