import pytest

from pipeline.parser.srt_parser import Subtitle
from pipeline.candidates import SourceCandidate
from pipeline.risk_queue import build_risk_queue
from pipeline.preprocess.english_asr import english_alerts
from pipeline.job_context import job_options, grouped_snapshot
from pipeline.preprocess.asr_normalize import normalize_asr_text, load_asr_corrections


def rows(*texts):
    return [Subtitle(i, f"00:00:0{i},000", f"00:00:0{i+1},000", text)
            for i, text in enumerate(texts, 1)]


@pytest.mark.parametrize("text", ["they aren'athed.", "Postman anthropocene", "game in terms of law",
                                  "she didn’thought that", "Rovo", "Peace civilization logo",
                                  "going to whatever it graves is play the rising again"])
def test_raw_asr(text):
    source = rows(text)
    evidence = english_alerts(source)
    assert evidence and source[0].text == text
    cue = source[0]
    risks = build_risk_queue([SourceCandidate("a", cue.start, cue.end, text)], rows("待核对"),
                             english_alerts=evidence)
    assert "asr_context_unverified" in risks[0].reasons
    assert any(row["source_span"] in text for row in risks[0].semantic_evidence)


@pytest.mark.parametrize("text", ["O'Brien isn't here. It's yours. I'd've gone. Y'all.",
                                  "in terms of law, a game court case", "A postman arrived.",
                                  "in terms of law, actually.", "Peace and law", "we got Shona a present"])
def test_clean_asr(text):
    assert not english_alerts(rows(text))


def test_cross_span_and_corrections():
    assert len(english_alerts(rows("A Postman", "anthropocene again"))) == 1
    terms = load_asr_corrections(source_language="en")
    assert normalize_asr_text("Rovo Postman anthropocene New Fed law Peace", terms) == (
        "Rover Post-Lament Anthropocene New Federation law Peace")
    assert normalize_asr_text("Rovos New Federal New Fed rates", terms) == "Rovos New Federal New Fed rates"


def test_groups_are_local_and_readonly():
    cues = rows("Meet Amethyst and ROVER with Reze", "Amethyst AMETHYST Reze ROVER",
                "THE LAST LIGHT", "THE LAST LIGHT")
    items = [{"key":"k", "subtitle_id":i} for i in [1, 3]]
    result = grouped_snapshot(items, cues, {"Rover":"漂泊者", "Reze":"蕾塞"})
    assert len(result) == 2 and len(items[0]) == 2
    group, = result[0]["unknown_entity_groups"]
    assert group["count"] == 3 and group["subtitle_ids"] == [1, 2]
    assert group["key"] == "amethyst"
    assert result[1]["unknown_entity_groups"][0]["key"] == "the last light"


@pytest.mark.parametrize("bad", ['[]', '{"A":"甲","a":"乙"}', {"a":"\n"}, {"x":1}, {"x": "y"*101}])
def test_reject_invalid(bad):
    with pytest.raises(ValueError):
        job_options(None, bad)


def test_job_terms():
    assert job_options(None,None) == {}
    assert job_options(" 版本 ", '{"A":"甲"}') == {"video_context":"版本", "job_glossary_overrides":{"A":"甲"}}



def test_no_duplicate_rolling_alerts():
    src = [Subtitle(1,"00:00:00,000","00:00:02,000","saw Rovo"),
           Subtitle(2,"00:00:02,000","00:00:02,010","saw Rovo"),
           Subtitle(3,"00:00:02,010","00:00:03,100","saw Rovo today")]
    only, = english_alerts(src)
    assert (only["start_ms"], only["end_ms"]) == (0, 3100)


def test_groups_bounded_and_task_hash():
    from pipeline.long_video import _evidence_fingerprint
    cues = [Subtitle(i, "", "", "Reze") for i in range(500)]
    item, = grouped_snapshot([{"subtitle_id": 128}], cues, {})
    group, = item["unknown_entity_groups"]
    assert len(group["subtitle_ids"]) == 64 and group["ids_truncated"] and group["count"] == 500
    assert _evidence_fingerprint([], {"video_context":"x"}) != _evidence_fingerprint([], {"video_context":"y"})
