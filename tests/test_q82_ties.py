import copy
import json

import pytest

from pipeline.preprocess.word_segmenter import semantic_units
from pipeline.source_preflight import parse_json3_events, preflight_english_source


def make_rows(tmp_path, times=(0, 300, 600, 900), step=900):
    rows = ["We reached home safely.", "Then we went into", "the old city at",
            "night. We finally met", "our friends near town."]
    path = tmp_path / "words.json3"
    events = [{"tStartMs": i*step, "dDurationMs": 1250, "segs": [
        {"utf8":" "+token, "tOffsetMs": offset} for token,offset in zip(row.split(),times)
    ]} for i,row in enumerate(rows)]
    path.write_text(json.dumps({"events":events}), encoding="utf-8")
    return parse_json3_events(path)


def check(rows):
    saved = copy.deepcopy(rows)
    out = semantic_units({"events":rows})
    assert out and rows == saved
    assert [w for u in out for w in u["words"]] == [w for r in rows for w in r["words"]]
    assert all(a["end_ms"] <= b["start_ms"] for a,b in zip(out,out[1:]))
    for u in out:
        assert u["start_ms"] == u["words"][0]["start_ms"] < u["end_ms"]
        assert u["end_ms"] == max(w["end_ms"] for w in u["words"])
    return out


def test_ties_do_not_cut_even_at_full_stop(tmp_path):
    rows = make_rows(tmp_path)
    assert sum("boundary_tie" in r for r in rows)==4
    out = check(rows)
    assert "safely. Then" in out[0]["text"]
    assert sum(len(c["words"]) for c in out) == 20


def test_real_offset_pattern_and_mixed_segments(tmp_path):
    rows = make_rows(tmp_path, times=(0,319,600,900))
    rows[2]["words"][1]["text"] = " old stone"
    rows[2]["text"] = rows[2]["text"].replace("old", "old stone")
    assert "old stone" in " ".join(u["text"] for u in check(rows))


def test_overlapping_end_evidence_cannot_be_cut_early(tmp_path):
    rows = make_rows(tmp_path)
    rows[0]["words"][-1]["end_ms"] = rows[0]["end_ms"] = 2150
    rows[0]["boundary_tie"]["end_ms"] = 2150
    rows[0]["event_end_ms"] = 2150
    assert check(rows)[0]["end_ms"] >= 2150


@pytest.mark.parametrize("fault", ["unbound", "inversion", "mismatch", "zero", "text", "coarse"])
def test_invalid_input_falls_back(tmp_path, fault):
    rows = make_rows(tmp_path)
    if fault == "unbound":
        rows[0].pop("boundary_tie")
    elif fault == "inversion":
        rows[1]["words"][0]["start_ms"] -= 1
    elif fault == "mismatch":
        rows[0]["boundary_tie"]["start_ms"] -= 1
    elif fault == "zero":
        rows[2]["words"][1]["end_ms"] = rows[2]["words"][1]["start_ms"]
    elif fault == "text":
        rows[0]["text"] += " x"
    else:
        for r in rows:
            r["words"] = [{"text":r["text"],"start_ms":r["start_ms"],"end_ms":r["end_ms"]}]
    assert semantic_units({"events":rows}) == []


def test_inversion_is_blocking(tmp_path):
    rows = make_rows(tmp_path, step=899)
    assert rows[0]["timing_conflict"] and not semantic_units({"events":rows})
    src = tmp_path/"clean.srt"
    src.write_text("1\n00:00:00,000 --> 00:00:00,600\nWe reached\n",encoding="utf-8")
    result = preflight_english_source(tmp_path/"words.json3",src,tmp_path/"out.srt",tmp_path/"r.json")
    assert result["status"] == "review_required" and not (tmp_path/"out.srt").exists()


def test_unpartitionable_tie_run(tmp_path):
    rows = make_rows(tmp_path)
    for i in range(8):
        rows.extend(copy.deepcopy(rows[:5]))
    assert not semantic_units({"events":rows})



def test_archived_single_boundary_offsets(tmp_path):
    # Six original offset vectors from the long English JSON3. No private text.
    times = [
        (469520,473599,[0,320,560,720,880,1200,1360,1679,1920]),
        (471520,476560,[0,959,1280,1440,1600,1840,2000]),
        (473599,479039,[0,241,1040,1361,2081,2401,2641,2961]),
        (476560,480800,[0,319,479,720,960,2240]),
        (479039,483280,[0,81,241,481,641,880,1041,1361,1600]),
        (480800,484705,[0,160,1280,1519,1760,1920,2079,2399]),
    ]
    events = [{"tStartMs":start, "dDurationMs":end-start,
               "segs":[{"utf8":f" token{i}", "tOffsetMs":offset}
                       for i,offset in enumerate(offsets)]} for start,end,offsets in times]
    f = tmp_path/"real.json3"
    f.write_text(json.dumps({"events":events}),encoding="utf8")
    rows = parse_json3_events(f)
    assert sum("boundary_tie" in r for r in rows)==1
    units = check(rows)
    assert any(sum(w["start_ms"]==476560 for w in u["words"])==2 for u in units)
    assert len(units)>1
