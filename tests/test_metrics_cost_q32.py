import copy
import pytest
from web.metrics_cost import normalize_stage_cost


def test_unknown_model_has_no_zero_bill_and_does_not_mutate_source():
    raw={'cost':0.0,'tokens_in':500,'tokens_out':50}
    before=copy.deepcopy(raw)
    result=normalize_stage_cost(raw,'qwen3.8-flash')
    assert raw == before
    assert result['cost'] is None
    assert result['cost_status'] == 'unknown'
    assert result['pricing']['estimable'] is False
    assert result['tokens_in'] == 500


def test_observed_usage_overrides_legacy_token_totals_for_reference_only():
    raw={'cost':0.0,'tokens_in':1,'tokens_out':2,
         'request_stats':{'tokens_in':300,'tokens_out':40,'usage_incomplete':False}}
    result=normalize_stage_cost(raw,'deepseek-v4-flash')
    assert result['pricing']['tokens_in'] == 300
    assert result['pricing']['tokens_out'] == 40
    assert result['pricing']['updated_at']
    assert result['cost'] is None
    assert result['cost_status'] == 'reference_estimate'
    assert result['actual_bill_known'] is False


@pytest.mark.parametrize('bad',[None,True,-1,float('nan'),float('inf'),'10'])
def test_invalid_usage_never_becomes_free_bill(bad):
    result=normalize_stage_cost({'tokens_in':bad,'tokens_out':20},'deepseek-v4-flash')
    assert result['cost'] is None
    assert not result['pricing']['estimable']


def test_incomplete_usage_cannot_be_priced_from_partial_counts():
    result=normalize_stage_cost({'tokens_in':300,'tokens_out':20,
        'request_stats':{'tokens_in':300,'tokens_out':20,'usage_incomplete':True}},'deepseek-v4-flash')
    assert not result['pricing']['estimable']
    assert result['pricing']['reason'] == 'usage_incomplete'
