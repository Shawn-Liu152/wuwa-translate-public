import os
"""Read-only actual source check; outputs stay inside isolated pytest scratch."""
from pathlib import Path
import pytest
from pipeline.source_preflight import parse_json3_events, preflight_english_source
from pipeline.parser.srt_parser import parse_srt,timestamp_to_ms


def test_supplied_rolling_source_recovers_without_false_content_conflicts(tmp_path):
    source = Path(os.getenv("SUBTITLE_SOURCE_REAL_FIXTURE", Path(__file__).resolve().parents[2]/"codex_xNPxmRqjcqQ_20261007/source"))
    raw, cleaned = source/'xNPxmRqjcqQ.en-orig.json3', source/'xNPxmRqjcqQ.en.cleaned.srt'
    if not raw.is_file() or not cleaned.is_file():
        pytest.skip('Supplied original track unavailable')
    result = preflight_english_source(raw, cleaned, tmp_path/'restored.srt', tmp_path/'report.json')
    assert result['status'] == 'ready'
    assert result['conflicts'] == []
    assert result['speech_event_count'] == 4526
    assert result['word_segment_count'] == 24834
    assert len(result['boundary_ties']) == 4
    rows = parse_json3_events(raw)
    restored = parse_srt(result['selected_source'])
    assert len(restored) == len(rows)
    for cue, row in zip(restored, rows):
        assert timestamp_to_ms(cue.start) == row['start_ms']
        assert cue.text == row['text']
        assert timestamp_to_ms(cue.end) == row['end_ms']
        assert row['start_ms'] < row['end_ms'] <= row['event_end_ms']
        for word in row['words']:
            assert word['start_ms'] == row['start_ms'] + word['offset_ms']
            assert word['start_ms'] <= word['end_ms'] <= row['event_end_ms']
