import copy
from pathlib import Path

import pytest

from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt
from pipeline.task_evidence import (
    EvidenceError, apply_source_patches, pack_sha256, terms_for_cues,
    validate_pack, write_task_source,
)


def cue(text="Rover met Hsin.", cue_id=1, start="00:00:01,000", end="00:00:03,000"):
    return Subtitle(cue_id, start, end, text)


def pack(**term_overrides):
    term = dict(source="Rover", target="漂泊者", source_quote="Rover met Hsin.",
                evidence_quote="Rover对应漂泊者", evidence_uri="task-local:proof.txt#L1",
                confirmed=True)
    term.update(term_overrides)
    return dict(schema_version=1, terms=[term], source_patches=[])


def patch_pack(**overrides):
    patch = dict(subtitle_id=1, expected_source="prison of fate", source_span="prison",
                 replacement="Prism", evidence_quote="Prism of Fate",
                 evidence_uri="https://example.org/proof", confirmed=True)
    patch.update(overrides)
    return dict(schema_version=1, terms=[], source_patches=[patch])


def test_local_binding_and_whitespace_only():
    cs = [cue("Rover\nmet Hsin."), cue("Walk over there.", 2)]
    valid = validate_pack(pack(), cs, "en")
    assert terms_for_cues(valid, cs[:1], "en") == {"Rover": "漂泊者"}
    assert terms_for_cues(valid, cs[1:], "en") == {}
    assert valid["human_gold"] is False
    assert valid["external_review_required"] is True


@pytest.mark.parametrize("term,code", [
    ({"source_quote": "Rover walked away."}, "E_QUOTE_UNBOUND"),
    ({"source": "over"}, "E_TERM_QUOTE"),
    ({"target": ""}, "E_TEXT"),
    ({"confirmed": "true"}, "E_CONFIRMED"),
    ({"evidence_uri": "file:///C:/secrets"}, "E_URI"),
    ({"evidence_uri": "task-local:../secrets"}, "E_URI"),
    ({"evidence_uri": "task-local:%2e%2e/secrets"}, "E_URI"),
    ({"unexpected": "autoaccept"}, "E_SCHEMA"),
])
def test_reject_unbound_and_malformed_terms(term, code):
    with pytest.raises(EvidenceError, match=code):
        validate_pack(pack(**term), [cue()], "en")


def test_pending_never_injected():
    p = pack(confirmed=False, source_quote="", evidence_quote="", evidence_uri="")
    valid = validate_pack(p, [cue()], "en")
    assert len(valid["pending_terms"]) == 1
    assert terms_for_cues(valid, [cue()], "en") == {}


def test_time_window_does_not_leak():
    p = pack(start_ms=5000, end_ms=8000)
    with pytest.raises(EvidenceError, match="E_QUOTE_UNBOUND"):
        validate_pack(p, [cue()], "en")
    valid = validate_pack(p, [cue(start="00:00:05,000", end="00:00:07,000")], "en")
    assert terms_for_cues(valid, [cue()], "en") == {}


def test_source_hash_binding_excludes_other_quote_context():
    valid = validate_pack(pack(), [cue()], "en")
    assert terms_for_cues(valid, [cue("Rover met Hsin. I disagree.")], "en") == {}


def test_cjk_match_and_language():
    valid = validate_pack(pack(source="心", target="心", source_quote="心月狐"), [cue("心月狐")], "ja")
    assert terms_for_cues(valid, [cue("心月狐")], "ja") == {"心": "心"}
    with pytest.raises(EvidenceError, match="E_LANGUAGE"):
        terms_for_cues(valid, [cue("心月狐")], "en")


def test_summary_and_unknown_terms_are_not_accepted():
    with pytest.raises(EvidenceError, match="E_SCHEMA"):
        validate_pack({"summary": "These names are all correct"}, [cue()], "en")
    with pytest.raises(EvidenceError, match="E_SCHEMA"):
        validate_pack({"terms": ["Rover"]}, [cue()], "en")


def test_conflicting_targets_fail_for_active_cue():
    p = pack()
    p["terms"].append(dict(p["terms"][0], target="别人"))
    with pytest.raises(EvidenceError, match="E_TERM_CONFLICT"):
        validate_pack(p, [cue()], "en")


def test_source_patch_preserves_cues_and_audits():
    cs = [cue("prison of fate")]
    new, records = apply_source_patches(cs, patch_pack())
    assert cs[0].text == "prison of fate"
    assert new[0].text == "Prism of fate"
    assert (new[0].id, new[0].start, new[0].end) == (cs[0].id, cs[0].start, cs[0].end)
    assert records[0]["before_sha256"] != records[0]["after_sha256"]
    assert records[0]["evidence_uri"] == "https://example.org/proof"
    with pytest.raises(EvidenceError, match="E_PATCH_STALE"):
        apply_source_patches(new, patch_pack())


@pytest.mark.parametrize("overrides,code", [
    ({"expected_source": "different"}, "E_PATCH_STALE"),
    ({"source_span": "absent"}, "E_PATCH_SPAN"),
    ({"replacement": "prison"}, "E_PATCH_NOOP"),
    ({"subtitle_id": True}, "E_ID"),
])
def test_patch_guards(overrides, code):
    with pytest.raises(EvidenceError, match=code):
        apply_source_patches([cue("prison of fate")], patch_pack(**overrides))


def test_repeated_and_overlapping_patch_fail_before_mutation():
    cs = [cue("prison of fate")]
    p = patch_pack()
    p["source_patches"].append(dict(p["source_patches"][0]))
    with pytest.raises(EvidenceError, match="E_PATCH_OVERLAP"):
        apply_source_patches(cs, p)
    assert cs[0].text == "prison of fate"
    with pytest.raises(EvidenceError, match="E_PATCH_SPAN"):
        apply_source_patches([cue("prison prison")],
                             patch_pack(expected_source="prison prison"))


def test_fingerprint_changes_with_evidence_and_binding():
    p = pack()
    assert pack_sha256(p) == pack_sha256(copy.deepcopy(p))
    changed = copy.deepcopy(p)
    changed["terms"][0]["evidence_quote"] += " changed"
    assert pack_sha256(p) != pack_sha256(changed)
    first = validate_pack(p, [cue()], "en")
    second = validate_pack(p, [cue(start="00:00:05,000", end="00:00:07,000")], "en")
    assert pack_sha256(first) != pack_sha256(second)


def test_atomic_new_artifact_and_no_partial_output(tmp_path):
    raw = tmp_path / "raw.srt"
    save_srt(str(raw), [cue("prison of fate")])
    before = raw.read_bytes()
    out = tmp_path / "task-source.srt"
    records = write_task_source(out, [cue("prison of fate")], patch_pack(), raw_path=raw)
    assert parse_srt(str(out))[0].text == "Prism of fate"
    assert records
    assert raw.read_bytes() == before
    with pytest.raises(EvidenceError, match="E_OUTPUT_EXISTS"):
        write_task_source(out, [cue("prison of fate")], patch_pack(), raw_path=raw)
    out.unlink()
    bad = patch_pack(expected_source="stale")
    with pytest.raises(EvidenceError, match="E_PATCH_STALE"):
        write_task_source(out, [cue("prison of fate")], bad, raw_path=raw)
    assert not out.exists()


def test_verified_patch_can_bind_term_to_new_quote_only():
    p = patch_pack()
    p["terms"] = [dict(source="Prism", target="宿镜", source_quote="Prism of fate",
                       evidence_quote="Prism of Fate corresponds to 宿镜",
                       evidence_uri="task-local:proof.txt#L2", confirmed=True)]
    original = [cue("prison of fate")]
    normalized = validate_pack(p, original, "en")
    corrected, _ = apply_source_patches(original, normalized)
    assert terms_for_cues(normalized, original, "en") == {}
    assert terms_for_cues(normalized, corrected, "en") == {"Prism": "宿镜"}
    stale = copy.deepcopy(p)
    stale["source_patches"][0]["expected_source"] = "not current"
    with pytest.raises(EvidenceError, match="E_PATCH_STALE"):
        validate_pack(stale, original, "en")
    unrelated = copy.deepcopy(p)
    unrelated["terms"][0]["source_quote"] = "Prism located elsewhere"
    with pytest.raises(EvidenceError, match="E_QUOTE_UNBOUND"):
        validate_pack(unrelated, original, "en")


def test_english_boundary_is_required_even_with_cjk_language():
    with pytest.raises(EvidenceError, match="E_TERM_QUOTE"):
        validate_pack(pack(source="over"), [cue()], "ja")


def test_canonical_microcues_merge_and_reindex_preserves_evidence_scope():
    from pipeline.task_evidence import rebind_terms_to_canonical
    original = [cue(), cue("Then they walked.", 2, "00:00:03,000", "00:00:05,000")]
    verified = validate_pack(pack(), original, "en")
    canonical = [cue("Rover met Hsin. Then they walked.", 42,
                     "00:00:00,500", "00:00:06,000")]
    rebound = rebind_terms_to_canonical(verified, canonical, "en")
    assert terms_for_cues(verified, canonical, "en") == {}
    assert terms_for_cues(rebound, canonical, "en") == {"Rover": "漂泊者"}
    assert rebound["terms"][0]["evidence_bound_cues"] == verified["terms"][0]["bound_cues"]
    assert rebound["terms"][0]["bound_cues"][0]["subtitle_id"] == 42
    assert pack_sha256(verified) != pack_sha256(rebound)


def test_canonical_same_quote_elsewhere_and_repeated_rebinding_cannot_expand_time():
    from pipeline.task_evidence import rebind_terms_to_canonical
    verified = validate_pack(pack(), [cue()], "en")
    merged = [cue("Rover met Hsin.", 9, "00:00:00,000", "00:00:10,000")]
    elsewhere = cue("Rover met Hsin.", 90, "00:01:00,000", "00:01:03,000")
    rebound = rebind_terms_to_canonical(verified, merged + [elsewhere], "en")
    assert terms_for_cues(rebound, [elsewhere], "en") == {}
    # This overlaps the extended merged unit, but not the ORIGINAL evidence cue.
    adjacent = cue("Rover met Hsin.", 91, "00:00:07,000", "00:00:09,000")
    again = rebind_terms_to_canonical(rebound, [adjacent], "en")
    assert again["terms"] == []
    assert again["pending_terms"][0]["pending_reason"]
    assert terms_for_cues(again, [adjacent], "en") == {}


def test_canonical_changed_quote_is_pending_and_hash_guard_remains():
    from pipeline.task_evidence import rebind_terms_to_canonical
    verified = validate_pack(pack(), [cue()], "en")
    changed = [cue("Rover fought Hsin.", 88)]
    rebound = rebind_terms_to_canonical(verified, changed, "en")
    assert rebound["terms"] == []
    assert rebound["pending_terms"][0]["confirmed"] is False
    assert terms_for_cues(rebound, changed, "en") == {}
    good = [cue("Rover met Hsin. Welcome.", 89)]
    bound = rebind_terms_to_canonical(verified, good, "en")
    assert terms_for_cues(bound, [cue("Rover met Hsin. Edited.", 89)], "en") == {}


def test_rebinding_does_not_reapply_source_patches():
    from pipeline.task_evidence import rebind_terms_to_canonical
    p = patch_pack()
    p["terms"] = [dict(source="Prism", target="宿镜", source_quote="Prism of fate",
                       evidence_quote="Prism of Fate / 宿镜",
                       evidence_uri="task-local:proof.txt", confirmed=True)]
    verified = validate_pack(p, [cue("prison of fate")], "en")
    canonical = [cue("Prism of fate and another line.", 17)]
    rebound = rebind_terms_to_canonical(verified, canonical, "en")
    assert rebound["source_patches"] == verified["source_patches"]
    assert terms_for_cues(rebound, canonical, "en") == {"Prism": "宿镜"}
    with pytest.raises(EvidenceError, match="E_REBIND_UNVALIDATED"):
        rebind_terms_to_canonical(p, canonical, "en")


def test_rebound_time_senses_still_conflict_in_one_batch():
    from pipeline.task_evidence import rebind_terms_to_canonical
    original = [cue(), cue(cue_id=2, start="00:00:20,000", end="00:00:23,000")]
    p = pack(start_ms=1000, end_ms=3000)
    p["terms"].append(dict(p["terms"][0], target="另一个称呼", start_ms=20000, end_ms=23000))
    verified = validate_pack(p, original, "en")
    canonical = [cue("Rover met Hsin. Added.", 11), cue("Rover met Hsin. Later.", 12,
                                                       "00:00:20,000", "00:00:24,000")]
    rebound = rebind_terms_to_canonical(verified, canonical, "en")
    assert terms_for_cues(rebound, canonical[:1], "en") == {"Rover": "漂泊者"}
    with pytest.raises(EvidenceError, match="E_TERM_CONFLICT"):
        terms_for_cues(rebound, canonical, "en")
