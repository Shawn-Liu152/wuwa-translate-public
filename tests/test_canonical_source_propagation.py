from pipeline.candidates import SourceCandidate, preferred_source_text
from pipeline.long_video import _write_union
from pipeline.parser.srt_parser import Subtitle, save_srt, parse_srt


def test_union_canonical_source_is_also_the_risk_source(tmp_path, monkeypatch):
    from pipeline.preprocess import en_entity_normalize
    source=tmp_path/'source.srt'
    union=tmp_path/'union.srt'
    raw='Open the gate, not the Strider Gate.'
    canonical='Open the gate, not the Stridergate.'
    save_srt(str(source),[Subtitle(1,'00:00:00,000','00:00:02,000',raw)])
    original=en_entity_normalize.normalize_en_entities
    monkeypatch.setattr(en_entity_normalize,'normalize_en_entities',lambda text: original(text,glossary={'Stridergate':'隧门'}))
    candidates,_,_=_write_union(str(source),str(source),str(union),source_language='en')
    assert parse_srt(str(union))[0].text == canonical
    assert candidates[0].primary_evidence == raw
    assert preferred_source_text(candidates[0]) == canonical


def test_legacy_candidate_without_canonical_field_still_uses_primary():
    candidate=SourceCandidate(key='1',start='00:00:00,000',end='00:00:02,000',primary_evidence='Synthetic legacy source')
    assert preferred_source_text(candidate) == 'Synthetic legacy source'
