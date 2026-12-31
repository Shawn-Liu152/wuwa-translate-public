from pathlib import Path

import pytest

from pipeline.preprocess.asr_normalize import load_asr_corrections, scoped_corrections, normalize_asr_text


def normalize(text, lang):
    table = load_asr_corrections(str(Path(__file__).parents[1] / "data/asr_corrections.json"))
    return normalize_asr_text(text, scoped_corrections(table, lang))


@pytest.mark.parametrize("lang,source,target", [
    ("ko", "콜레모스에게", "폴레모스에게"),
    ("ko", "카르티시야는", "카르티시아는"),
    ("ja", "ネオニオンの話", "ネオユニオンの話"),
    ("ja", "スタートウォッチ学園から", "スタートーチ学園から"),
])
def test_bounded_names(lang, source, target):
    assert normalize(source, lang) == target
    assert normalize(target, lang) == target
    assert normalize(source, "ja" if lang == "ko" else "ko") == source


@pytest.mark.parametrize("lang,text", [
    ("ja","名著"), ("ko","사토리스"), ("ja","ネオニオンス"),
    ("ko","콜레모스엘"), ("ko","긴카르티시야"), ("ja","プレスタートウォッチ学園"),
])
def test_other_words_unchanged(lang, text):
    assert normalize(text, lang) == text
