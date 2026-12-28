"""Preserve independent occurrences and per-cue name evidence."""
import pytest

from pipeline import risk_queue as rq
from pipeline.candidates import SourceCandidate
from pipeline.parser.srt_parser import Subtitle
from pipeline.translate import term_senses as senses


def _queue(source, translation, *, glossary=None, people=None, clean=None, secondary=None):
    cue = Subtitle(1, "00:00:00,000", "00:00:02,000", translation)
    candidate = SourceCandidate(
        "risk", cue.start, cue.end, primary_evidence=source,
        secondary_evidence=secondary or source, canonical_source_text=source,
    )
    return rq.build_risk_queue([candidate], [cue], glossary, people, clean_music=clean)


def test_clean_canonical_source_and_collect_person_evidence_once(monkeypatch):
    cleaned, calls = [], []
    original = rq._effective_source_evidence

    def evidence(*values):
        calls.append(values)
        return original(*values)

    def clean(text):
        cleaned.append(text)
        return text.strip()

    monkeypatch.setattr(rq, "_effective_source_evidence", evidence)
    names = {"One": "一号", "Two": "二号", "Name": "名字", "Three": "三号"}
    item, = _queue("Hello One", "你好，二号", people=names, clean=clean, secondary="Hello Two")
    assert item.term_hints == {"One": "一号", "Two": "二号"}
    assert len(calls) == 1
    assert cleaned.count("Hello One") <= 2
    assert item.secondary_evidence == "Hello Two"


@pytest.mark.parametrize("layout", ["source-local-v2", "source-local-v3"])
def test_nested_terms_share_spans_but_do_not_hide_standalone_sense(layout):
    terms = {"Sword": "迅刀", "Blade": "长刃", "Stun": "眩晕",
             "Long Sword": "长剑", "Heavy Blade": "重刃", "Stun Burst": "冲击"}
    full = "Long  Sword and Heavy Blade and Stun Burst"
    result = senses.scoped_term_hints(full, terms, scope_layout=layout)
    assert result == {"Long Sword": "长剑", "Heavy Blade": "重刃", "Stun Burst": "冲击"}
    result = senses.scoped_term_hints(
        full + ", swords and blade weapon type and stun the enemy", terms, scope_layout=layout,
    )
    assert (result["Sword"], result["Blade"], result["Stun"]) == ("剑", "长刃", "眩晕")


def test_compound_cache_tracks_glossary_changes_and_overlapping_phrases():
    g = {"Sword": "迅刀", "Dark Tide": "黑潮", "Tide": "黑潮"}
    source = "Dark Tide Sword"
    assert senses.literal_term_bindings(source, g) == {"Sword": "剑"}
    g["Tide Sword"] = "潮剑"
    assert senses.literal_term_bindings(source, g) == {}
    assert senses.literal_term_bindings(source + " and a sword", g) == {"Sword": "剑"}


@pytest.mark.parametrize("term,source,lang,found", [
    ("A+B", "a+b!", "en", True), ("Rover", "Rovers", "en", False),
    ("Red Fox", "RED\t  fox", "en", True), ("X", "1X", "ko", False),
    ("Ａ", "A", "ja", True), ("", "A", "ja", False),
    ("금희", "금희가", "ko", True), ("I", "İ", "en", True),
])
def test_boundaries(term, source, lang, found):
    assert rq._contains_term(source, term, lang) is found
