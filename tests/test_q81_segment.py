import json
from pathlib import Path

import pytest

from pipeline.parser.srt_parser import parse_srt, timestamp_to_ms
from pipeline.source_preflight import preflight_english_source
from pipeline.video_range import crop_cues


def preflight(tmp, lines, cleaned=""):
    src = tmp / "track.json3"
    out = tmp / "out.srt"
    text = tmp / "clean.srt"
    text.write_text(cleaned or "1\n00:00:00,000 --> 00:00:00,900\nWe\n", encoding="utf8")
    events = []
    clock = 0
    for line in lines:
        words = line.split()
        events.append({"tStartMs": clock, "dDurationMs": len(words)*320,
                       "segs": [{"utf8": " "+w, "tOffsetMs": 320*i}
                                for i, w in enumerate(words)]})
        clock += len(words)*320
    src.write_text(json.dumps({"events":events}), encoding="utf8")
    report = preflight_english_source(src, text, out, tmp/"report.json")
    return report, parse_srt(str(out)) if out.exists() else []


def test_semantic_boundaries_and_crop(tmp_path):
    rows = ["We went into the", "old city today. They found", "a map of the",
            "sea. Then we walked", "home in the dark."]
    result, cues = preflight(tmp_path, rows)
    assert [s.text for s in cues] == [
        "We went into the old city today.", "They found a map of the sea.",
        "Then we walked home in the dark."]
    assert result["segmentation"] == "word-v1"
    data = json.loads(Path(result["word_bindings"]).read_text())
    assert len(data["events"]) == len(rows)
    ids = [(x["event_index"], x["segment_index"]) for c in data["semantic_units"] for x in c["words"]]
    assert ids == [(i,j) for i,row in enumerate(rows) for j,_ in enumerate(row.split())]
    assert all(timestamp_to_ms(a.end)<=timestamp_to_ms(b.start) for a,b in zip(cues,cues[1:]))
    audit = []
    crop_cues(cues, 1500, None, word_bindings=data, audit_out=audit)
    assert audit[0]["preserved_text"] == cues[0].text
    assert audit[0]["before_start_words"][0]["text"].strip()=="We"


def test_keep_authored_and_conflicts(tmp_path):
    rows = ["We got home.", "No!", "Really?", "That was so close."]
    report, cues = preflight(tmp_path, rows)
    assert [s.text for s in cues] == rows
    assert report["segmentation"] == "original-events"
    report, _ = preflight(tmp_path, rows, "1\n00:00:00,000 --> 00:00:00,900\nWrong\n")
    assert report["status"]=="review_required" and not report.get("semantic_unit_count")


def test_word_guards():
    from pipeline.preprocess.word_segmenter import safe_cut
    for left,right in [("the","city"),("and","also"),("I","know"),("we're","about"),
                       ("Mr.","Smith"),("v4.1","update"),("King’s","Guard"),("get","it.")]:
        assert not safe_cut(left,right)
    assert safe_cut("here,","but")



def test_cli_blocks_conflict_before_translation(tmp_path):
    from pipeline.main import run_pipeline
    lines = ["It was an amazing", "day for the new", "team at last."]
    preflight(tmp_path, lines, "1\n00:00:00,000 --> 00:00:00,900\nWrong\n")
    with pytest.raises(ValueError, match="JSON3"):
        run_pipeline(str(tmp_path/"clean.srt"),str(tmp_path/"zh.srt"),source_json3=str(tmp_path/"track.json3"),dry_run=True)
