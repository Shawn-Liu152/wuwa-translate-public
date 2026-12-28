"""Documented thinking controls; exact hostname boundaries avoid gateway guesses."""
from urllib.parse import urlsplit


_QWEN38_NONE_MODELS = frozenset({
    'qwen3.8-flash', 'qwen3.8-max', 'qwen3.8-max-0902',
    'qwen3.8-2.4t-a95b', 'qwen3.8-27b',
})


def disabled_thinking_parameter(base_url: str, model: str = '') -> tuple[str, object]:
    host = (urlsplit(base_url).hostname or '').lower()
    if host in {'dashscope.aliyuncs.com', 'dashscope-intl.aliyuncs.com'} or host.endswith('.maas.aliyuncs.com'):
        # Model Studio Chat Completions documents none -> disabled for these
        # exact Qwen3.8 models. Workspace endpoints can reject enable_thinking.
        if model in _QWEN38_NONE_MODELS:
            return 'reasoning_effort', 'none'
        return 'enable_thinking', False
    return 'thinking', {'type':'disabled'}
