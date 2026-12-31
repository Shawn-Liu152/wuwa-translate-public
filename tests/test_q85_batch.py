import pytest
from pipeline.main import _balance_short_japanese
from pipeline.parser.srt_parser import Subtitle


def batch(end="。", size=52):
    return [[Subtitle(i, "00:00:00,000", "00:00:01,000", "あ" * size + end) for i in range(24)]]


def test_short_japanese_parallel_layout_is_stable():
    source = batch()
    new = _balance_short_japanese(source, "ja", 4, None)
    assert list(map(len, new)) == [12, 12]
    assert new[0] + new[1] == source[0]
    assert _balance_short_japanese(source, "ja", 1, {"ja_sentence_split": "v1"}) == new
    assert _balance_short_japanese(source, "ja", 8, {}) == source
    with pytest.raises(ValueError):
        _balance_short_japanese(source, "ja", 8, {"ja_sentence_split": "v2"})


@pytest.mark.parametrize("lang,workers,groups", [
    ("ja", 1, batch()), ("ko", 2, batch()), ("en", 2, batch()),
    ("ja", 4, batch(end="の")), ("ja", 4, batch(size=12)), ("ja", 3, batch() * 2),
    ("ja", 3, []),
])
def test_small_or_already_parallel_batches_stay_intact(lang, workers, groups):
    assert _balance_short_japanese(groups, lang, workers, None) is groups
