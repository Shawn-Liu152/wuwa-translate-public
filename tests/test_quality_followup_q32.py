"""Q32 public seams: offline follow-up selection and budget admission only."""
import copy
import hashlib
import json

import pytest

from tools.quality_followup import admission, build_plan

def admit(p, current_view, job_id, elapsed_seconds, estimated_next_seconds):
    return admission(p, current_view, job_id, elapsed_seconds, estimated_next_seconds,
                     expected_plan_sha256=p["plan_sha256"])


def view():
    sources = ["You have seen it.", "I did not go.", "Froolova is here.",
               "Froolova left.", "froolova returned.", "The unusually long sentence includes several different clauses."]
    items = []
    for sid, source in enumerate(sources, 1):
        items.append(dict(source_id=sid, start=f"00:00:{sid:02d},000",
                          end=f"00:00:{sid+1:02d},000", source=source,
                          source_sha256=hashlib.sha256(source.encode()).hexdigest(),
                          automatic_text=f"当前译文{sid}", effective_text=f"当前译文{sid}",
                          risk_keys=[f"r{sid}"] if sid in (2, 3, 4, 5) else []))
    return dict(generation=1, edit_version=0, canonical_source_sha256="a"*64,
                automatic_translation_sha256="b"*64, items=items)


def risks(v):
    result = []
    for row in v["items"]:
        if not row["risk_keys"]:
            continue
        sid = row["source_id"]
        result.append(dict(key=f"r{sid}", subtitle_id=sid, source_text=row["source"],
                           start=row["start"], end=row["end"], state="pending",
                           reasons=["negation_missing"] if sid == 2 else ["unknown_entity"],
                           contextual_entities=[] if sid == 2 else ["Froolova" if sid < 5 else "froolova"]))
    return result


def plan(**options):
    v = view()
    return build_plan(v, "job-q32", risks(v), 200, **options)


def test_prioritizes_semantics_reserves_unalarmed_sample_and_never_approves():
    v = view()
    r = risks(v)
    before = copy.deepcopy((v, r))
    p = build_plan(v, "job-q32", r, 200)
    assert (v, r) == before
    assert 2 in p["selected_ids"]
    assert len(set(p["selected_ids"]) & {1, 6}) >= 1
    assert not (set(p["selected_ids"]) & {3, 4, 5})
    assert p["human_gold"] is False
    assert p["automatic_submission"] is False
    assert p["coverage"]["reviewed"] == 0
    assert p["coverage"]["total"] == 6
    assert "accuracy" not in p["coverage"]
    assert p["budget"]["allowed_seconds"] == 30
    assert p["budget"]["estimated_seconds"] == 14
    assert p == build_plan(v, "job-q32", r, 200)
    assert p["pack"]["snapshot_sha256"] == p["snapshot_sha256"]
    packet_targets = [i for packet in p["pack"]["packets"] for i in packet["target_ids"]]
    assert packet_targets == sorted(p["selected_ids"])


def test_same_exact_surface_is_a_pending_group_not_an_alias_or_translation():
    p = plan()
    groups = {g["surface"]: g for g in p["source_groups"]}
    assert {o["source_id"] for o in groups["Froolova"]["occurrences"]} == {3, 4}
    assert {o["source_id"] for o in groups["froolova"]["occurrences"]} == {5}
    for group in groups.values():
        assert group["status"] == "pending_source"
        assert group.get("target") is None
        assert group.get("identity_confirmed", False) is False
    assert {d["source_id"] for d in p["deferred"]} >= {3, 4, 5}


@pytest.mark.parametrize("baseline", [None, 0])
def test_unknown_or_zero_budget_keeps_every_row_unreviewed(baseline):
    v = view()
    p = build_plan(v, "job-q32", risks(v), baseline)
    assert p["selected_ids"] == []
    assert p["pack"] is None
    assert {d["source_id"] for d in p["deferred"]} == set(range(1, 7))
    assert p["coverage"]["reviewed"] == 0
    assert admit(p, v, "job-q32", 0, 1)["admitted"] is False


def test_budget_cannot_afford_one_request_does_not_pretend_sample_was_reviewed():
    p = plan(budget_ratio=.01)
    assert p["selected_ids"] == []
    assert p["pack"] is None
    assert p["coverage"]["reviewed"] == 0
    assert p["deferred"]


def test_one_slot_explicitly_defers_sampling_but_keeps_semantic_priority():
    p = plan(max_units=1)
    assert p["selected_ids"] == [2]
    assert {d["source_id"] for d in p["deferred"]} == {1, 3, 4, 5, 6}


@pytest.mark.parametrize("field,value", [("key", "alien"), ("subtitle_id", 1),
    ("source_text", "stale source"), ("english", "stale legacy source"),
    ("start", "00:00:00,000"), ("end", "00:00:59,000"),
    ("source_sha256", "c"*64)])
def test_stale_or_cross_row_risk_is_rejected(field, value):
    v = view()
    r = risks(v)
    r[0][field] = value
    with pytest.raises(ValueError):
        build_plan(v, "job-q32", r, 200)


@pytest.mark.parametrize("field,value", [("translation_wall_seconds", True),
    ("translation_wall_seconds", -1), ("translation_wall_seconds", float("nan")),
    ("budget_ratio", True), ("budget_ratio", -1), ("budget_ratio", float("inf")),
    ("estimated_unit_seconds", 0), ("estimated_unit_seconds", float("nan")),
    ("request_overhead_seconds", -1), ("request_overhead_seconds", True),
    ("max_units", True), ("max_units", 0), ("sample_size", 0), ("sample_size", True)])
def test_invalid_budget_and_sampling_options_are_rejected(field, value):
    v = view()
    options = {field: value}
    baseline = options.pop("translation_wall_seconds", 200)
    with pytest.raises(ValueError):
        build_plan(v, "job-q32", risks(v), baseline, **options)


def test_admission_checks_actual_elapsed_without_turning_estimate_into_guarantee():
    v = view()
    p = plan()
    good = admit(p, v, "job-q32", 15, 14)
    assert good["admitted"] is True
    assert good["remaining_seconds"] == 15
    assert admit(p, v, "job-q32", 20, 14)["admitted"] is False
    assert admit(p, v, "job-q32", 31, 1)["admitted"] is False


@pytest.mark.parametrize("elapsed,next_seconds", [(True, 1), (-1, 1),
    (float("nan"), 1), (1, True), (1, -1), (1, float("inf"))])
def test_admission_rejects_invalid_actual_timing(elapsed, next_seconds):
    with pytest.raises(ValueError):
        admit(plan(), view(), "job-q32", elapsed, next_seconds)


def test_admission_rebuilds_plan_and_binds_omitted_rows_risks_and_job():
    v = view()
    p = plan()
    stale = copy.deepcopy(v)
    stale["items"][3]["effective_text"] = "未选行也已修改"
    with pytest.raises(ValueError):
        admit(p, stale, "job-q32", 0, 1)
    with pytest.raises(ValueError):
        admit(p, v, "other-job", 0, 1)
    for mutate in (lambda q: q["budget"].update(allowed_seconds=100000),
                   lambda q: q.update(selected_ids=[1]),
                   lambda q: q["source_groups"][0].update(status="resolved"),
                   lambda q: q["risks"][0].update(reasons=[])):
        forged = copy.deepcopy(p)
        mutate(forged)
        with pytest.raises(ValueError):
            admission(forged, v, "job-q32", 0, 1, expected_plan_sha256=p["plan_sha256"])


def test_sample_uses_full_unalarmed_pool_and_full_view_binding():
    v = view()
    for row in v["items"]:
        row["risk_keys"] = []
    p = build_plan(v, "job-q32", [], 200)
    assert len(p["selected_ids"]) == 1
    assert p["selected_ids"][0] in range(1, 7)
    # A changed unselected row must change the whole-view identity as well.
    changed = copy.deepcopy(v)
    other = next(row for row in changed["items"] if row["source_id"] not in p["selected_ids"])
    other["effective_text"] = "变化后的当前译文"
    q = build_plan(changed, "job-q32", [], 200)
    assert p["snapshot_sha256"] != q["snapshot_sha256"]
    assert p["risks_sha256"] == q["risks_sha256"]
    json.dumps(p, ensure_ascii=False, allow_nan=False)


def test_admission_requires_externally_frozen_plan_fingerprint():
    p = plan()
    with pytest.raises((TypeError, ValueError)):
        admission(p, view(), "job-q32", 0, 1)
    with pytest.raises(ValueError):
        admission(p, view(), "job-q32", 0, 1, expected_plan_sha256="0"*64)
    forged = copy.deepcopy(p)
    forged["budget"]["allowed_seconds"] = 9999
    forged["plan_sha256"] = "f"*64
    with pytest.raises(ValueError):
        admission(forged, view(), "job-q32", 0, 1,
                  expected_plan_sha256=p["plan_sha256"])


def test_legacy_colon_entity_reasons_group_only_literal_source_surfaces():
    v = view()
    r = risks(v)
    # Actual historical schema has no contextual_entities field.
    for entry in r:
        entry.pop("contextual_entities", None)
        sid = entry["subtitle_id"]
        if sid in (3, 4):
            entry["reasons"] = ["unknown_entity:Froolova, InventedName"]
        elif sid == 5:
            entry["reasons"] = ["suspected_name:froolova"]
    p = build_plan(v, "job-q32", r, 200)
    groups = {g["surface"]: g for g in p["source_groups"]}
    assert {o["source_id"] for o in groups["Froolova"]["occurrences"]} == {3, 4}
    assert {o["source_id"] for o in groups["froolova"]["occurrences"]} == {5}
    assert "InventedName" not in groups
    assert all(g.get("target") is None for g in groups.values())
    assert all(g["identity_confirmed"] is False for g in groups.values())


def test_forged_name_payload_falls_back_to_sentence_and_chinese_hallucination_is_not_source():
    v = view()
    r = risks(v)
    for entry in r:
        entry.pop("contextual_entities", None)
        if entry["subtitle_id"] == 3:
            entry["reasons"] = ["unknown_entity:InventedName", "hallucinated_entity:当前译文3"]
        elif entry["subtitle_id"] == 4:
            entry["reasons"] = ["entity_source_unverified:Froolova"]
    p = build_plan(v, "job-q32", r, 200)
    groups = {g["surface"]: g for g in p["source_groups"]}
    assert v["items"][2]["source"] in groups
    assert "InventedName" not in groups
    assert "当前译文3" not in groups
    assert {o["source_id"] for o in groups["Froolova"]["occurrences"]} == {4}


def test_different_literal_name_spellings_never_become_automatic_aliases():
    v = view()
    changed_row = v["items"][3]
    changed_row["source"] = "Frulova left."
    changed_row["source_sha256"] = hashlib.sha256(changed_row["source"].encode()).hexdigest()
    r = risks(v)
    for entry in r:
        entry.pop("contextual_entities", None)
        if entry["subtitle_id"] == 3:
            entry["reasons"] = ["unknown_entity:Froolova"]
        elif entry["subtitle_id"] == 4:
            entry["reasons"] = ["unknown_entity:Frulova"]
    p = build_plan(v, "job-q32", r, 200)
    groups = {g["surface"]: g for g in p["source_groups"]}
    assert {o["source_id"] for o in groups["Froolova"]["occurrences"]} == {3}
    assert {o["source_id"] for o in groups["Frulova"]["occurrences"]} == {4}
    assert all(g["status"] == "pending_source" for g in groups.values())


@pytest.mark.parametrize('state',['resolved','verified','auto_resolved','advisory'])
def test_handled_risks_do_not_reenter_the_limited_followup_queue(state):
    v=view();r=risks(v)
    for entry in r:entry['state']=state
    p=build_plan(v,'job-q32',r,200)
    assert p['source_groups']==[]
    assert not set(p['selected_ids']) & {2,3,4,5}
    assert p['risks']==r  # Full risk binding remains, even for handled entries.
    forged=copy.deepcopy(r);forged[0]['source_text']='stale resolved source'
    with pytest.raises(ValueError):build_plan(v,'job-q32',forged,200)


def test_pending_risk_on_same_cue_remains_when_another_risk_is_handled():
    v=view();r=risks(v)
    r[1]['state']='resolved'
    extra=copy.deepcopy(r[1]);extra.update(key='r3-pending',state='pending')
    r.append(extra);v['items'][2]['risk_keys'].append('r3-pending')
    p=build_plan(v,'job-q32',r,200)
    assert {o['source_id'] for group in p['source_groups'] for o in group['occurrences']}=={3,4,5}
    group=next(g for g in p['source_groups'] if g['surface']=='Froolova')
    assert next(o for o in group['occurrences'] if o['source_id']==3)['risk_keys']==['r3-pending']
    assert 2 in p['selected_ids']
