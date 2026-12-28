"""
Punctuation Normalizer — 中英文标点规范化

职责：
- 将中文译文中残留的英文标点转为中文标点
- 确保字幕格式整洁统一
- 处理末尾多余标点

规则：
  , → ，
  . → （删除末尾句号）
  ! → ！
  ? → ？
  : → ：
  ; → ；
  ... → …
  "..." → "..."
  ' → '（仅在中文环境中）
"""
import re


# A bounded lexical rule, not URL validation or a network lookup. Ambiguous
# adjacent ASCII punctuation stays in the URL; Chinese separators end it.
_URL_RE = re.compile(
    r'''(?<![A-Za-z0-9_])(?:https?://|www\.)[^\s<>"'，。！？；：、]+''',
    re.IGNORECASE,
)


def protected_url_spans(text: str) -> list[tuple[int, int]]:
    return [match.span() for match in _URL_RE.finditer(text)]


def strip_display_full_stops(text: str) -> str:
    """Remove cue-final sentence stops, preserving a complete final URL."""
    value = text.rstrip()
    protected_end = max((end for _, end in protected_url_spans(value)), default=0)
    return value[:protected_end] + re.sub(r'[.。]+$', '', value[protected_end:])


def _normalize_plain(text: str) -> str:
    # Recognize ellipses before ordinary full stops can erase them.
    text = text.replace('...', '…')
    text = re.sub(r'[.。]{3,}', '…', text)
    horizontal_space = r'[^\S\r\n]*'
    text = re.sub(',' + horizontal_space, '，', text)
    text = re.sub(r'(?<!\d)\.(?!\d)' + horizontal_space, '。', text)
    for old, new in (('!', '！'), (r'\?', '？'), (':', '：'), (';', '；')):
        text = re.sub(old + horizontal_space, new, text)
    # Retain the existing repeat-compression policy; preserve mixed marks.
    text = re.sub(r'！{2,}', '！', text)
    return re.sub(r'？{2,}', '？', text)


class PunctuationNormalizer:
    """
    标点规范化器。

    使用方式：
        pn = PunctuationNormalizer()
        fixed = pn.normalize("Hello, World.")  # → "Hello，World"
    """

    def normalize(self, text: str) -> str:
        """
        规范化标点符号。

        规则：
        - 英文逗号 → 中文逗号
        - 英文句号在末尾 → 删除
        - 英文感叹号/问号 → 中文版本
        - 连续多个标点 → 合并

        Args:
            text: 输入文本

        Returns:
            规范化后的文本
        """
        if not text or not text.strip():
            return text

        text = text.strip()
        pieces, cursor = [], 0
        for match in _URL_RE.finditer(text):
            pieces.append(_normalize_plain(text[cursor:match.start()]))
            pieces.append(match.group())
            cursor = match.end()
        # Only the actual unprotected suffix is eligible for trailing cleanup.
        # Question/exclamation marks and ellipses carry meaning and stay.
        tail = _normalize_plain(text[cursor:])
        pieces.append(re.sub(r'[.，。；：、]+$', '', tail))
        return ''.join(pieces).strip()

    def normalize_batch(self, texts: list) -> list:
        """批量处理"""
        return [self.normalize(t) for t in texts]


# 全局单例
_default_normalizer = PunctuationNormalizer()


def normalize_punctuation(text: str) -> str:
    """
    便捷函数：规范化标点。

    Args:
        text: 输入文本

    Returns:
        规范化后的文本
    """
    return _default_normalizer.normalize(text)
