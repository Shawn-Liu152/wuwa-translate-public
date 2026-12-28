import copy
import pytest
from tools.ai_batch_review_core import build_pack, collect_reviews
from tests.test_ai_batch_review_q22 import view_of, responses_for


def test_selected_targets_keep_full_snapshot_and_local_neighbors():
    view = view_of((2, 7, 11, 15, 20))
    pack = build_pack(view, 'job-a', target_ids=[2, 15], context=1)
    assert [sid for p in pack['packets'] for sid in p['target_ids']] == [2, 15]
    contexts = {row['source_id']: row for p in pack['packets'] for row in p['context_by_target']}
    assert [x['source_id'] for x in contexts[15]['before']] == [11]
    assert [x['source_id'] for x in contexts[15]['after']] == [20]
    result = collect_reviews(view, pack, responses_for(pack), job_id='job-a')
    assert result['coverage']['total'] == 2
    assert result['coverage']['view_total'] == 5
    assert result['coverage']['unreviewed'] == 3
    assert result['quality_accuracy'] is None
    changed = copy.deepcopy(view)
    changed['items'][2]['effective_text'] = '未选中的行也不能偷偷变化'
    with pytest.raises(ValueError, match='stale'):
        collect_reviews(changed, pack, responses_for(pack), job_id='job-a')


@pytest.mark.parametrize('ids', [[], [2, 2], [True], [999], '2', [2.0]])
def test_selection_validation(ids):
    with pytest.raises(ValueError):
        build_pack(view_of(), 'job-a', target_ids=ids)


def test_context_only_replacement_cannot_be_submitted():
    view = view_of()
    pack = build_pack(view, 'job-a', target_ids=[7], context=1)
    responses = responses_for(pack)
    responses[0]['decisions'][0]['source_id'] = 2
    with pytest.raises(ValueError, match='context-only'):
        collect_reviews(view, pack, responses, job_id='job-a')
