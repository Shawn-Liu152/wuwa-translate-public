"""Task-local source provenance and conservative grammar recovery."""
import dataclasses
import hashlib
import json

import pytest

from pipeline.preprocess.en_entity_normalize import normalize_en_entities

TERMS = {
    "Weapon": "武器", "Ragunna": "拉古那", "Youhu": "釉瑚",
    "Jingran": "景燃", "Qingxiao": "清宵", "Rover": "漂泊者",
}


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


@pytest.mark.parametrize("source", [
    "Weapons are different.", "Weaponry matters.", "Rovers are vehicles.",
])
def test_productive_english_forms_are_not_stripped(source, tmp_path):
    result = normalize_en_entities(source, glossary=TERMS, data_dir=str(tmp_path))
    assert result.text == source
    assert any(event.decision == "rejected" for event in result.events)


@pytest.mark.parametrize("source", [
    "myRover can wait", "aRover is nearby", "MyRover can wait", "NoRover is nearby",
])
def test_attached_grammar_is_preserved(source, tmp_path):
    result = normalize_en_entities(source, glossary=TERMS, data_dir=str(tmp_path))
    assert result.text == source
    assert any(event.rule == "attached-grammar-protected" for event in result.events)


@pytest.mark.parametrize("source, surface", [
    ("We can pray.", "We can"),
    ("you do good work", "you do"),
    ("we're gonna see", "re gonna"),
    ("we’re gonna see", "re gonna"),
])
def test_protected_close_grammar_has_a_rejection_record(source, surface, tmp_path):
    result = normalize_en_entities(source, glossary=TERMS, data_dir=str(tmp_path))
    assert result.text == source
    rejected = [event for event in result.events if event.decision == "rejected"]
    assert any(event.surface == surface for event in rejected)
    assert all(event.before_sha256 == event.after_sha256 for event in rejected)


def test_repeated_alias_and_possessive_changes_replay_exactly(tmp_path):
    from pipeline.source_change_audit import build_source_change_record

    (tmp_path / "asr_corrections_en.json").write_text(
        json.dumps({"jin Gran": "Jingran"}), encoding="utf-8",
    )
    before = "jin Gran's skill meets jin Gran and Qing Xiao."
    result = normalize_en_entities(before, glossary=TERMS, data_dir=str(tmp_path))
    assert result.text == "Jingran's skill meets Jingran and Qingxiao."
    record = build_source_change_record(
        before, result.text, cue_id=9, stage="en_entity_normalize", events=result.events,
    )
    assert record["before_sha256"] == digest(before)
    assert record["after_sha256"] == digest(result.text)
    assert record["applied_count"] == 3
    assert [event["rule"] for event in record["events"][:2]] == [
        "evidence-alias", "evidence-alias",
    ]
    assert "'s skill" in result.text
    assert "text" not in record
    json.dumps(record)


def test_case_and_punctuation_changes_keep_individual_evidence(tmp_path):
    from pipeline.source_change_audit import build_source_change_record

    before = "jingran meets Xiangli-Yao"
    result = normalize_en_entities(
        before, glossary={"Jingran": "景燃", "Xiangli Yao": "相里要"},
        data_dir=str(tmp_path),
    )
    record = build_source_change_record(before, result.text, cue_id=1,
        stage="en_entity_normalize", events=result.events)
    assert record["applied_count"] == 2
    assert {event["rule"] for event in record["events"]} == {
        "case-normalized", "punctuation-normalized",
    }
    assert all(event["evidence"] for event in record["events"])


def test_applied_and_rejected_events_share_one_valid_chain(tmp_path):
    from pipeline.source_change_audit import build_source_change_record

    before = "We can meet jingran and RoverX with Qing Xiao."
    result = normalize_en_entities(before, glossary=TERMS, data_dir=str(tmp_path))
    assert result.text == "We can meet Jingran and Rover with Qingxiao."
    record = build_source_change_record(before, result.text, cue_id=1,
        stage="en_entity_normalize", events=result.events)
    assert record["applied_count"] == 3
    assert record["rejected_count"] >= 1
    assert {event["rule"] for event in record["events"] if event["decision"] == "applied"} == {
        "case-normalized", "unique-affix-stripping", "exact-split-spelling-normalized",
    }


def test_overlapping_scan_does_not_expand_fuzzy_replacements(tmp_path):
    result = normalize_en_entities("and jin geon", glossary=TERMS, data_dir=str(tmp_path))
    assert result.text == "and jin geon"
    assert any(event.rule == "overlapping-fuzzy-span-protected" for event in result.events)
    exact_split = normalize_en_entities("and Qing Xiao", glossary=TERMS, data_dir=str(tmp_path))
    assert exact_split.text == "and Qingxiao"


def test_generic_asr_change_needs_rule_and_evidence():
    from pipeline.source_change_audit import build_source_change_record

    with pytest.raises(ValueError, match="rule and evidence"):
        build_source_change_record("Old name", "New name", cue_id=1, stage="asr")
    record = build_source_change_record("Old name", "New name", cue_id=1,
        stage="asr", rule="configured-asr-correction", evidence="task-correction-table")
    assert record["changed"] is True
    assert record["applied_count"] >= 1
    assert all(event["rule"] == "configured-asr-correction" for event in record["events"])


def test_event_tampering_cannot_be_persisted(tmp_path):
    from pipeline.source_change_audit import build_source_change_record

    before = "jin Gran is here"
    result = normalize_en_entities(before, glossary=TERMS, data_dir=str(tmp_path))
    assert result.events
    bad_event = dataclasses.replace(result.events[0], before_sha256="0" * 64)
    with pytest.raises(ValueError, match="hash"):
        build_source_change_record(before, result.text, cue_id=1,
            stage="en_entity_normalize", events=(bad_event,))


def test_unicode_offsets_and_later_untracked_change_are_checked(tmp_path):
    from pipeline.source_change_audit import build_source_change_record

    before = "哇！jin Gran is here"
    result = normalize_en_entities(before, glossary=TERMS, data_dir=str(tmp_path))
    record = build_source_change_record(before, result.text, cue_id=1,
        stage="en_entity_normalize", events=result.events)
    assert record["events"][0]["start"] == 2
    with pytest.raises(ValueError, match="final text"):
        build_source_change_record(before, result.text + "?", cue_id=1,
            stage="en_entity_normalize", events=result.events)


def test_snippets_are_bounded_and_full_payload_is_not_saved():
    from pipeline.source_change_audit import build_source_change_record

    record = build_source_change_record("A" * 1000, "B" * 1000, cue_id=1,
        stage="test", rule="fixture-rule", evidence="fixture-evidence")
    event = record["events"][0]
    assert len(event["source_span"]) <= 256
    assert len(event["replacement"]) <= 256
    assert event["source_span_truncated"] is True
    assert event["source_span_sha256"] == digest("A" * 1000)


def test_unchanged_or_unknown_source_still_has_hashes(tmp_path):
    from pipeline.source_change_audit import build_source_change_record

    before = "Unknown name Xyzzqz"
    result = normalize_en_entities(before, glossary=TERMS, data_dir=str(tmp_path))
    record = build_source_change_record(before, result.text, cue_id=1,
        stage="en_entity_normalize", events=result.events)
    assert record["changed"] is False
    assert record["before_sha256"] == record["after_sha256"] == digest(before)
    assert record["events"] == []
