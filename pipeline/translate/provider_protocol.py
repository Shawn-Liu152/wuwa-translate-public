"""Documented thinking controls; exact hostname boundaries avoid gateway guesses."""
from urllib.parse import urlsplit


_QWEN38_NONE_MODELS = frozenset({
    'qwen3.8-flash', 'qwen3.8-max', 'qwen3.8-max-0902',
    'qwen3.8-2.4t-a95b', 'qwen3.8-27b',
})

# Exact mainland-China LLM API endpoints that should connect directly rather than
# detouring through an overseas YouTube download proxy (international endpoints
# such as dashscope-intl.aliyuncs.com or api.openai.com are intentionally excluded).
_DOMESTIC_DIRECT_HOSTS = frozenset({
    'api.deepseek.com',
    'dashscope.aliyuncs.com',
    'open.bigmodel.cn',
    'api.moonshot.cn',
    'api.siliconflow.cn',
    'api.baichuan-ai.com',
    'api.minimax.chat',
    'api.minimaxi.com',
    'api.lingyiwanwu.com',
    'qianfan.baidubce.com',
    'hunyuan.cloud.tencent.com',
    'api.xf-yun.com',
    'spark-api-open.xf-yun.com',
})
_DOMESTIC_DIRECT_SUFFIXES = (
    '.maas.aliyuncs.com',
    '.volces.com',
)


def is_domestic_direct_llm_host(base_url: str) -> bool:
    """Return True only for documented China-mainland LLM endpoints."""
    host = (urlsplit(base_url or '').hostname or '').rstrip('.').lower()
    if not host:
        return False
    if host in _DOMESTIC_DIRECT_HOSTS:
        return True
    return any(host.endswith(suffix) and len(host) > len(suffix) for suffix in _DOMESTIC_DIRECT_SUFFIXES)


def disabled_thinking_parameter(base_url: str, model: str = '') -> tuple[str, object]:
    host = (urlsplit(base_url).hostname or '').lower()
    if host in {'dashscope.aliyuncs.com', 'dashscope-intl.aliyuncs.com'} or host.endswith('.maas.aliyuncs.com'):
        # Model Studio Chat Completions documents none -> disabled for these
        # exact Qwen3.8 models. Workspace endpoints can reject enable_thinking.
        if model in _QWEN38_NONE_MODELS:
            return 'reasoning_effort', 'none'
        return 'enable_thinking', False
    return 'thinking', {'type':'disabled'}
