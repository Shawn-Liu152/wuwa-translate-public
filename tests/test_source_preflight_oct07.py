import os
import json
from pathlib import Path

import pytest

from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.source_preflight import parse_json3_events, preflight_english_source


def event(start, text, duration=1000):
    return {"tStartMs": start, "dDurationMs": duration,
            "segs": [{"utf8": text}]}


def setup_source(tmp_path, events, cues):
    raw = tmp_path / "raw.json3"
    raw.write_text(json.dumps({"events": events}), encoding="utf-8")
    cleaned = tmp_path / "cleaned.srt"
    save_srt(str(cleaned), cues)
    return raw, cleaned


def test_short_reactions_and_repeated_refusals_stay_in_original_events(tmp_path):
    raw, cleaned = setup_source(tmp_path, [event(1000, "Oh"), event(8000, "No"),
        event(15000, "No"), event(33000, "Oh"), event(35000, "She's here")],
        [Subtitle(1, "00:00:35,000", "00:00:36,000", "She's here")])
    result = preflight_english_source(raw, cleaned, tmp_path / "recovered.srt", tmp_path / "report.json")
    assert result["status"] == "ready"
    cues = parse_srt(result["selected_source"])
    assert [(c.start, c.text) for c in cues] == [
        ("00:00:01,000", "Oh"), ("00:00:08,000", "No"),
        ("00:00:15,000", "No"), ("00:00:33,000", "Oh"),
        ("00:00:35,000", "She's here")]
    bindings = json.loads(Path(result["word_bindings"]).read_text())
    assert len({r["event_index"] for r in bindings["events"]}) == 5


def test_global_matching_cannot_authorize_wrong_event(tmp_path):
    raw, cleaned = setup_source(tmp_path, [event(1000, "Oh"), event(33000, "She's here")],
        [Subtitle(1, "00:00:33,000", "00:00:34,000", "Oh")])
    result = preflight_english_source(raw, cleaned, tmp_path / "recovered.srt", tmp_path / "report.json")
    assert result["status"] == "review_required"
    assert result["selected_source"] == str(cleaned)
    assert not (tmp_path / "recovered.srt").exists()


def test_offsets_bind_each_word_without_text_lookup(tmp_path):
    raw, _ = setup_source(tmp_path, [{"tStartMs": 1000, "dDurationMs": 5000,
        "segs": [{"utf8": "This"}, {"utf8": " is", "tOffsetMs": 500},
                 {"utf8": " 3.7", "tOffsetMs": 1000}]}, event(3000, "This is not 3.7")], [])
    rows = parse_json3_events(raw)
    assert [w["start_ms"] for w in rows[0]["words"]] == [1000, 1500, 2000]
    assert rows[0]["end_ms"] == 3000
    assert rows[1]["words"][0]["event_index"] == 1


def test_invalid_offsets_and_spoken_overlap_require_review(tmp_path):
    raw, cleaned = setup_source(tmp_path, [{"tStartMs": 1000, "dDurationMs": 5000,
        "segs": [{"utf8": "She's"}, {"utf8": " here", "tOffsetMs": 4000}]},
        event(3000, "No")], [])
    result = preflight_english_source(raw, cleaned, tmp_path / "out.srt", tmp_path / "report.json")
    assert any(c["kind"] == "source_time_overlap" for c in result["conflicts"])
    raw.write_text(json.dumps({"events": [{"tStartMs": 1000, "dDurationMs": 1000,
        "segs": [{"utf8": "No", "tOffsetMs": -1}]}]}))
    with pytest.raises(ValueError, match="word_time_invalid"):
        parse_json3_events(raw)


def test_real_original_track_has_only_event_local_word_bindings():
    path = Path(os.getenv("SUBTITLE_SOURCE_REAL_FIXTURE", Path(__file__).resolve().parents[2]/"codex_xNPxmRqjcqQ_20261007/source"))/"xNPxmRqjcqQ.en-orig.json3"
    if not path.is_file():
        pytest.skip("read-only original track unavailable")
    rows = parse_json3_events(path)
    assert len(rows) > 3000
    for row in rows:
        for word in row["words"]:
            assert word["event_index"] == row["event_index"]
            assert word["start_ms"] == row["start_ms"] + word["offset_ms"]
            assert row["start_ms"] <= word["start_ms"] < row["event_end_ms"]


def test_rolling_cleaned_window_matches_original_display_not_spoken_onset(tmp_path):
    raw, cleaned = setup_source(tmp_path, [event(1000, 'Oh yes', duration=5000)],
        [Subtitle(1, '00:00:04,900', '00:00:05,000', 'Oh yes')])
    result = preflight_english_source(raw, cleaned, tmp_path/'out.srt', tmp_path/'report.json')
    assert result['status'] == 'ready'
    restored = parse_srt(result['selected_source'])
    assert [(s.start, s.text) for s in restored] == [('00:00:01,000', 'Oh yes')]


def test_merged_cleaned_caption_matches_two_overlapping_display_events(tmp_path):
    raw, cleaned = setup_source(tmp_path, [event(1000, 'Oh man.', duration=5000),
        event(3000, 'I just got back.', duration=4000)],
        [Subtitle(1, '00:00:03,000', '00:00:05,000', 'Oh man.\nI just got back.')])
    result = preflight_english_source(raw, cleaned, tmp_path/'out.srt', tmp_path/'report.json')
    assert result['status'] == 'ready'
    assert [s.text for s in parse_srt(result['selected_source'])] == ['Oh man.', 'I just got back.']


def test_remote_identical_reaction_cannot_validate_current_display(tmp_path):
    raw, cleaned = setup_source(tmp_path, [event(6000, 'Oh'), event(32000, 'She is here')],
        [Subtitle(1, '00:00:32,000', '00:00:33,000', 'Oh')])
    result = preflight_english_source(raw, cleaned, tmp_path/'out.srt', tmp_path/'report.json')
    assert result['status'] == 'review_required'
    assert result['conflicts'][0]['event_indices'] == [1]
    assert not (tmp_path/'out.srt').exists()


def test_equal_boundary_uses_next_supplied_offset_and_keeps_onsets(tmp_path):
    raw, cleaned = setup_source(tmp_path, [
        {'tStartMs':1000, 'dDurationMs':5000, 'segs':[{'utf8':'All'}, {'utf8':' right', 'tOffsetMs':1000}]},
        {'tStartMs':2000, 'dDurationMs':3000, 'segs':[{'utf8':'then'}, {'utf8':' go', 'tOffsetMs':250}]}], [])
    rows = parse_json3_events(raw)
    assert not rows[0]['timing_conflict']
    assert rows[0]['words'][-1]['start_ms'] == 2000
    assert rows[1]['words'][0]['start_ms'] == 2000
    assert rows[0]['end_ms'] == rows[0]['words'][-1]['end_ms'] == 2250
    assert rows[0]['boundary_tie']['end_evidence'] == 'next_word_offset'


def test_genuine_spoken_crossing_never_generates_negative_word_duration(tmp_path):
    raw, cleaned = setup_source(tmp_path, [
        {'tStartMs':1000, 'dDurationMs':5000, 'segs':[{'utf8':'No'}, {'utf8':' never', 'tOffsetMs':4000}]},
        event(3000, 'Yes')], [])
    result = preflight_english_source(raw, cleaned, tmp_path/'out.srt', tmp_path/'report.json')
    assert result['status'] == 'review_required'
    rows = parse_json3_events(raw)
    assert rows[0]['words'][-1]['start_ms'] == 5000
    assert rows[0]['words'][-1]['end_ms'] == 6000
    assert rows[0]['timing_conflict']
