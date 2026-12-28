"""Indexed alignment must keep interval boundaries, order and evidence stable."""
import random

import pytest

from pipeline import candidates as c
from pipeline.long_video import _OverlapIndex
from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp, timestamp_to_ms


def _row(i, start, end, text="Rover"):
    return Subtitle(i, ms_to_timestamp(start), ms_to_timestamp(end), text)


def test_index_spans_keep_input_order_even_on_malformed_intervals():
    rng = random.Random(14)
    rows = [_row(i, rng.randrange(5000), rng.randrange(5000)) for i in range(200)]
    index = _OverlapIndex(rows)
    for _ in range(40):
        start, end = rng.randrange(5000), rng.randrange(5000)
        assert index.spans(start, end) == [
            {"start": x.start, "end": x.end} for x in rows
            if timestamp_to_ms(x.start) < end and timestamp_to_ms(x.end) > start
        ]


@pytest.mark.parametrize("lang", ("en", "ja", "ko"))
def test_alignment_does_not_reparse_each_pair(monkeypatch, lang):
    rows = [_row(i, i * 500, i * 500 + 400) for i in range(160)]
    calls = 0

    def counted(value):
        nonlocal calls
        calls += 1
        return timestamp_to_ms(value)

    monkeypatch.setattr(c, "timestamp_to_ms", counted)
    result = c.build_source_union(rows, rows[::-1], source_language=lang)
    assert len(result) == len(rows)
    assert all(r.secondary_coverage == 1.0 and not r.flags for r in result)
    assert calls <= 8 * len(rows)


def test_first_containing_parent_is_not_always_latest():
    a, b = c.build_source_union([
        _row(1, 0, 2000, "first"), _row(2, 900, 3000, "second"),
        _row(3, 1000, 1800, "long child"),
    ], [])
    assert (a.primary_evidence, a.secondary_evidence) == ("long child", "first")
    assert b.primary_evidence == "second"


@pytest.mark.parametrize("lang,joined", [("ja", "AB"), ("ko", "A B")])
def test_combined_is_time_ordered_and_consumed_once(lang, joined):
    result = c.build_source_union(
        [_row(1, 1000, 3000), _row(2, 2000, 4000)],
        [_row(4, 2000, 3000, "B"), _row(3, 1000, 2000, "A")],
        source_language=lang,
    )
    assert [x.secondary_evidence for x in result] == [joined, ""]
    assert result[0].secondary_start == ms_to_timestamp(1000)
    assert result[0].secondary_end == ms_to_timestamp(3000)


def test_english_best_match_ties_and_exact_repeat_distance():
    a, b = c.build_source_union(
        [_row(1, 0, 2000, "Rover")],
        [_row(3, 1000, 2000, "late"), _row(2, 0, 1000, "early"),
         _row(4, 4000, 4100, "rover"), _row(5, 4001, 4200, "ROVER")],
    )
    assert a.secondary_start == ms_to_timestamp(0)
    assert b.secondary_start == ms_to_timestamp(4001)


def test_reverse_fallback_uses_primary_input_order():
    rows = [_row(1, 200, 2200, "B"), _row(2, 0, 2000, "A")]
    first, second = c.build_source_union(rows, [_row(3, 500, 600, "longer")], source_language="ko")
    assert first.primary_evidence == "A"
    assert second.primary_evidence == "longer"
