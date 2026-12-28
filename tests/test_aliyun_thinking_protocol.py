"""Provider-specific request flags never inherit from another hostname."""
import pytest
from pipeline.translate.llm import OpenAICompatibleTranslator


@pytest.mark.parametrize('base_url', [
    'https://ws-synthetic.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
    'https://dashscope.aliyuncs.com/compatible-mode/v1',
])
def test_aliyun_disabled_thinking_uses_official_boolean(base_url):
    translator = OpenAICompatibleTranslator(api_key='synthetic', model='deepseek-v4.1-flash', base_url=base_url, disable_thinking='on')
    payload = translator._build_payload('Synthetic prompt', 128, frozenset(), False)
    assert payload['enable_thinking'] is False
    assert 'thinking' not in payload


def test_lookalike_host_cannot_switch_protocol():
    translator = OpenAICompatibleTranslator(api_key='synthetic',model='deepseek-v4.1-flash',base_url='https://maas.aliyuncs.com.evil.invalid/v1',disable_thinking='on')
    payload=translator._build_payload('Synthetic prompt',128,frozenset(),False)
    assert payload['thinking'] == {'type':'disabled'}
    assert 'enable_thinking' not in payload


def test_aliyun_mode_off_keeps_provider_default():
    translator = OpenAICompatibleTranslator(api_key='synthetic',model='deepseek-v4.1-flash',base_url='https://dashscope.aliyuncs.com/compatible-mode/v1',disable_thinking='off')
    payload=translator._build_payload('Synthetic prompt',128,frozenset(),False)
    assert 'enable_thinking' not in payload and 'thinking' not in payload


def test_aliyun_parameter_rejection_keeps_boolean_name_distinct():
    from pipeline.translate.llm import _parameter_rejected_by_body
    assert _parameter_rejected_by_body('{"error":{"message":"Unsupported parameter enable_thinking"}}') == 'enable_thinking'
    assert _parameter_rejected_by_body('{"error":{"message":"Unsupported parameter thinking"}}') == 'thinking'


@pytest.mark.parametrize('model', [
    'qwen3.8-flash', 'qwen3.8-max', 'qwen3.8-max-0902',
    'qwen3.8-2.4t-a95b', 'qwen3.8-27b',
])
def test_documented_qwen38_models_disable_via_standard_reasoning_effort(model):
    translator = OpenAICompatibleTranslator(
        api_key='synthetic', model=model,
        base_url='https://ws-synthetic.cn-beijing.maas.aliyuncs.com/compatible-mode/v1',
        disable_thinking='on',
    )
    payload = translator._build_payload('Synthetic prompt', 128, frozenset(), False)
    assert payload['reasoning_effort'] == 'none'
    assert 'enable_thinking' not in payload and 'thinking' not in payload


def test_qwen38_lookalike_endpoint_keeps_generic_control():
    translator = OpenAICompatibleTranslator(
        api_key='synthetic', model='qwen3.8-flash',
        base_url='https://maas.aliyuncs.com.evil.invalid/v1', disable_thinking='on',
    )
    payload = translator._build_payload('Synthetic prompt', 128, frozenset(), False)
    assert payload['reasoning_effort'] == 'low'
    assert payload['thinking'] == {'type': 'disabled'}


def test_qwen38_thinking_off_preserves_existing_low_request():
    translator = OpenAICompatibleTranslator(
        api_key='synthetic', model='qwen3.8-flash',
        base_url='https://dashscope.aliyuncs.com/compatible-mode/v1', disable_thinking='off',
    )
    payload = translator._build_payload('Synthetic prompt', 128, frozenset(), False)
    assert payload['reasoning_effort'] == 'low'
    assert 'enable_thinking' not in payload and 'thinking' not in payload
