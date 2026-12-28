"""Offline proof that only unambiguous explicit IDs permit partial reuse."""
import pytest

from pipeline.parser.srt_parser import Subtitle
from pipeline.translate.llm import BaseTranslator, TranslateResult


def parse(response, ids=(119, 120, 130)):
    batch = [Subtitle(id=sid, start="00:00:01,000", end="00:00:02,000",
                      text=f"Source {sid}") for sid in ids]
    return BaseTranslator._parse_response(None, response, batch)


def test_valid_missing_tail_preserves_batch_shape_and_proof():
    results = parse("[119] 第一条\n[120] 第二条")
    assert [row.id for row in results] == [119, 120, 130]
    assert [row.translated for row in results] == ["第一条", "第二条", ""]
    assert all(row.response_shape_valid for row in results)


def test_explicit_empty_placeholders_are_missing_without_breaking_mapping():
    results = parse('[119] 第一条\n[120] \n[130]')
    assert [row.translated for row in results] == ['第一条', '', '']
    assert all(row.response_shape_valid for row in results)


@pytest.mark.parametrize("response", [
    "[119] 第一条\n[120] 第二条\n[130] 第三条",
    "  [ 119 ]: 第一条\n\n[130]：第三条\n",
    "[120] 第二条",
    "[119] 第一条\r\n[130] 第三条\r\n",
])
def test_existing_explicit_id_format_remains_valid(response):
    assert all(row.response_shape_valid for row in parse(response))


@pytest.mark.parametrize("response", [
    "[119] 第一条\n[119] 重复",
    "[118] 未知\n[119] 第一条",
    "[120] 第二条\n[119] 第一条",
    "- [119] 第一条",
    "[119] 第一条\n正文续行",
    "[119]\n正文",
    "[119] 第一条 [120] 第二条",
    "[119] 第一条 [ID:120] 第二条",
    "[119] 第一条\r续行",
    "[119] 第一条\u2028续行",
    "[ID:119] 第一条",
    "[١١٩] 第一条",
    "[１１９] 第一条",
    "```\n[119] 第一条\n```",
    "说明\n[119] 第一条",
    "[119] ",
    "", "\n\t", None, 42, ["[119] 第一条"],
])
def test_ambiguous_response_never_authorizes_partial_reuse(response):
    results = parse(response)
    assert len(results) == 3
    assert not any(row.response_shape_valid for row in results)


def test_duplicate_batch_ids_cannot_authorize_reuse():
    assert not any(row.response_shape_valid for row in parse("[119] 第一条", (119, 119)))


def test_manually_constructed_results_default_to_no_proof():
    assert TranslateResult(119, "source", "译文").response_shape_valid is False


def test_legacy_duplicate_parse_still_returns_last_text_without_proof():
    results = parse("[119] 第一条\n[119] 重复")
    assert results[0].translated == "重复"
    assert not any(row.response_shape_valid for row in results)
