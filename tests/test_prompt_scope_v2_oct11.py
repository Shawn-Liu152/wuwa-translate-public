"""A new layout is opt-in for new work; paid v1 work must remain resumable."""
import json
import pytest
from pipeline.main import _round_one_term_scope


def test_new_word_scope_v2_does_not_upgrade_paid_v1_or_legacy(tmp_path):
    path = tmp_path / 'manifest.json'
    # New work uses v3; every already-paid layout still resumes unchanged.
    assert _round_one_term_scope(str(path), False, False) == 'source-local-v2'
    for layout in ('source-local-v1', 'source-local-v2', 'legacy-global-v1'):
        path.write_text(json.dumps({'schema_version': 1, 'options': {'prompt_term_scope': layout}}), encoding='utf-8')
        assert _round_one_term_scope(str(path), True, False) == layout
        assert _round_one_term_scope(str(path), True, True) == 'source-local-v2'
    path.write_text(json.dumps({'schema_version': 1, 'options': {}}), encoding='utf-8')
    assert _round_one_term_scope(str(path), True, False) == 'legacy-global-v1'
    path.write_text(json.dumps({'schema_version': 1, 'options': {'prompt_term_scope': 'future-unknown'}}), encoding='utf-8')
    with pytest.raises(ValueError):
        _round_one_term_scope(str(path), True, False)
