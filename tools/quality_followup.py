"""Pure offline selective review planning; estimates confer no review authority.

No model, network, file, risk, glossary, or task writes. A frozen external plan
fingerprint detects changes; it is neither a signature nor authorization.
"""
from __future__ import annotations

import copy
import math
import re

from tools.ai_batch_review_core import BINDING_KEYS, _hash, _snapshot, build_pack

VERSION = 'quality-followup-plan-v1'
SEMANTIC = frozenset({
    'empty_translation', 'number_mismatch', 'negation_missing',
    'condition_marker_missing', 'semantic_marker_missing', 'incomplete_fragment',
    'subject_object_unverified', 'possessive_relation_unverified',
    'action_direction_unverified', 'spatial_relation_unverified',
    'kinship_specificity_unverified', 'unfinished_clause_unverified',
    'unsupported_detail_unverified', 'context_resolution_unverified',
    'gacha_attempt_ambiguous', 'term_mismatch', 'hallucinated_entity',
})
SOURCE_NEEDED = frozenset({
    'unknown_entity', 'suspected_name', 'entity_source_unverified',
    'source_unresolved', 'text_conflict', 'canonical_review_input_conflict',
    'source_classification_unverified',
})


def _number(value, label, *, positive=False):
    if (type(value) not in (int, float) or not math.isfinite(value)
            or value < 0 or positive and value == 0):
        raise ValueError(f'Invalid {label}')
    return float(value)


def _integer(value, label, low, high):
    if type(value) is not int or not low <= value <= high:
        raise ValueError(f'Invalid {label}')
    return value


def _job(job_id):
    if not isinstance(job_id, str) or not job_id.strip() or len(job_id) > 128:
        raise ValueError('Invalid job ID')


def _risk_rows(risks, rows):
    if not isinstance(risks, list):
        raise ValueError('Invalid risks')
    # Canonical JSON validation rejects nonfinite numbers and nonserializable data.
    _hash(risks)
    by_id, seen, output = {r['source_id']: r for r in rows}, set(), []
    for risk in risks:
        if not isinstance(risk, dict):
            raise ValueError('Invalid risk entry')
        sid, key = risk.get('subtitle_id'), risk.get('key')
        if (type(sid) is not int or sid not in by_id or not isinstance(key, str)
                or not key or key in seen or key not in by_id[sid]['risk_keys']):
            raise ValueError('Risk key/subtitle binding mismatch')
        seen.add(key)
        row = by_id[sid]
        missing = False
        source_fields = [name for name in ('source_text', 'english', 'source') if name in risk]
        if not source_fields:
            missing = True
        for name in source_fields:
            if risk[name] != row['source']:
                raise ValueError('Risk source mismatch')
        for name in ('start', 'end', 'source_sha256'):
            if name in risk and risk[name] != row[name]:
                raise ValueError('Risk source/time binding mismatch')
        if any(name not in risk for name in ('start', 'end')):
            missing = True
        reasons = risk.get('reasons', [])
        if not isinstance(reasons, list) or any(not isinstance(x, str) for x in reasons):
            raise ValueError('Invalid risk reasons')
        entities = risk.get('contextual_entities') or []
        if not isinstance(entities, list) or any(not isinstance(x, str) for x in entities):
            raise ValueError('Invalid contextual entities')
        output.append((row, risk, {x.split(':', 1)[0] for x in reasons}, missing))
    return output


def build_plan(view, job_id, risks, translation_wall_seconds, *, budget_ratio=.15,
               estimated_unit_seconds=2., request_overhead_seconds=10.,
               max_units=12, sample_size=1):
    """Select semantic targets plus hashed unalarmed samples, preserving all todos.

    The plan has <=12 targets. Every resulting packet incurs request overhead;
    callers must budget further independent verification explicitly in admission.
    Missing source/time evidence becomes pending_source and cannot authorize edits.
    """
    _job(job_id)
    snapshot = _snapshot(view)
    baseline = (None if translation_wall_seconds is None else
                _number(translation_wall_seconds, 'translation wall seconds'))
    ratio = _number(budget_ratio, 'budget ratio')
    if ratio > 1:
        raise ValueError('Invalid budget ratio')
    unit = _number(estimated_unit_seconds, 'estimated unit seconds', positive=True)
    overhead = _number(request_overhead_seconds, 'request overhead seconds')
    _integer(max_units, 'max units', 1, 12)
    _integer(sample_size, 'sample size', 1, 12)
    risk_rows = _risk_rows(risks, snapshot['items'])
    snapshot_hash = _hash({'job_id': job_id, **snapshot})
    allowed = None if baseline is None else baseline * ratio
    if allowed is not None and not math.isfinite(allowed):
        raise ValueError('Budget overflow')
    # Loop over at most twelve targets rather than overflow-prone huge division.
    capacity = sum(1 for n in range(1, max_units + 1)
                   if allowed is not None and overhead + n * unit <= allowed)
    pending, semantic, row_reasons, groups = set(), set(), {}, {}
    for row, risk, reasons, missing in risk_rows:
        # Validate/bind every risk above, but do not reopen handled findings or
        # spend the limited semantic budget on non-actionable advisory rows.
        # This routing decision changes no stored state or delivery permission.
        if risk.get('state') in {'resolved','verified','auto_resolved','advisory'}:
            continue
        sid = row['source_id']
        row_reasons.setdefault(sid, set()).update(reasons)
        if missing or risk.get('needs_audio_evidence') or reasons & SOURCE_NEEDED:
            pending.add(sid)
            surfaces = [x for x in risk.get('contextual_entities') or []
                        if x.strip() and x in row['source']]
            # Historical queues encode literal source candidates in reason payloads.
            # These are location hints only; hallucinated_entity often names Chinese
            # output and must never be mined as a source entity.
            for reason in risk.get('reasons', []):
                prefix, separator, payload = reason.partition(':')
                if separator and prefix in {'unknown_entity', 'suspected_name',
                                             'entity_source_unverified'}:
                    for candidate_surface in payload.split(','):
                        candidate_surface = candidate_surface.strip()
                        if candidate_surface and candidate_surface in row['source']:
                            surfaces.append(candidate_surface)
            # No candidate name is invented from spelling or from current Chinese.
            # A full-source todo is still useful when no literal surface is supplied.
            if not surfaces:
                surfaces = [row['source']]
            for surface in dict.fromkeys(surfaces):
                group = groups.setdefault(surface, dict(surface=surface,
                    status='pending_source', identity_confirmed=False, target=None,
                    evidence_needed='核验原声/原文及专名来源；重复出现不确认身份或译名',
                    occurrences=[]))
                occurrence = dict(source_id=sid, source_sha256=row['source_sha256'],
                    start=row['start'], end=row['end'], risk_keys=[risk['key']],
                    source_span=surface, observed_translation=row['effective_text'])
                group['occurrences'].append(occurrence)
        elif reasons & SEMANTIC or risk.get('semantic_evidence'):
            semantic.add(sid)
    semantic -= pending
    rows = snapshot['items']
    order = {r['source_id']: i for i, r in enumerate(rows)}
    ranked_semantic = sorted(semantic, key=lambda sid: order[sid])
    unalarmed = [r['source_id'] for r in rows
                if not r['risk_keys'] and r['effective_text'].strip()]
    unalarmed.sort(key=lambda sid: (_hash({'snapshot': snapshot_hash, 'source_id': sid}), sid))
    # Semantics retains first priority. Reserve a sample when at least two slots
    # exist; the one-slot case explicitly leaves sampling deferred.
    sample_count = min(sample_size, len(unalarmed),
                       max(0, capacity - (1 if ranked_semantic else 0)))
    chosen_semantic = ranked_semantic[:max(0, capacity-sample_count)]
    selected_sample = unalarmed[:sample_count]
    selected = sorted(chosen_semantic + selected_sample, key=lambda sid: order[sid])
    pack = None
    estimated = 0.
    # Character limits may create multiple packets. Rebuild with actual context,
    # account for every request, and never admit an oversized/truncated packet.
    while selected:
        candidate = build_pack(view, job_id, target_ids=selected, context=2, batch_size=12)
        predicted = len(candidate['packets']) * overhead + len(selected) * unit
        if (allowed is not None and predicted <= allowed
                and not any(packet.get('oversized') for packet in candidate['packets'])):
            pack, estimated = candidate, predicted
            break
        # Preserve first semantic priority and at least one sample when two slots
        # remain; at one slot semantics wins and sampling is explicitly deferred.
        semantic_left = [sid for sid in selected if sid in semantic]
        sample_left = [sid for sid in selected if sid not in semantic]
        drop = (semantic_left[-1] if len(semantic_left) > 1 else
                sample_left[-1] if sample_left else selected[-1])
        selected.remove(drop)
    chosen_semantic = [sid for sid in selected if sid in semantic]
    selected_sample = [sid for sid in selected if sid not in semantic]
    chosen = set(selected)
    deferred = []
    for row in rows:
        sid = row['source_id']
        if sid in chosen:
            continue
        reason = ('pending_source' if sid in pending else
                  'budget_unknown' if baseline is None else
                  'budget_unavailable' if capacity == 0 else
                  'budget_or_unit_limit' if sid in semantic else
                  'sample_not_selected' if sid in unalarmed else 'not_selected')
        deferred.append(dict(source_id=sid, reason=reason,
                             risk_keys=list(row['risk_keys']), reviewed=False))
    result = dict(protocol=VERSION, job_id=job_id, snapshot_sha256=snapshot_hash,
        binding={key: snapshot[key] for key in BINDING_KEYS},
        risks_sha256=_hash(risks), risks=copy.deepcopy(risks),
        options=dict(translation_wall_seconds=baseline, budget_ratio=ratio,
                     estimated_unit_seconds=unit, request_overhead_seconds=overhead,
                     max_units=max_units, sample_size=sample_size),
        selected_ids=selected,
        selected=[dict(source_id=sid,
                       selection_reasons=(sorted(row_reasons.get(sid, []))
                                          if sid in semantic else ['unalarmed_hash_sample']))
                  for sid in selected],
        deferred=deferred, source_groups=list(groups.values()), pack=pack,
        coverage=dict(total=len(rows), selected=len(selected), reviewed=0,
                      semantic_selected=len(chosen_semantic), sample_selected=len(selected_sample),
                      deferred=len(deferred), requested_sample=sample_size,
                      sample_status='planned' if selected_sample else 'no_review_selected'),
        budget=dict(allowed_seconds=allowed, estimated_seconds=estimated,
                    estimate_only=True, hard_runtime_guarantee=False,
                    state='unknown' if baseline is None else 'available' if capacity else 'unavailable'),
        human_gold=False, automatic_submission=False,
        authorization=False)
    result['plan_sha256'] = _hash(result)
    return result


def admission(plan, current_view, job_id, elapsed_seconds, estimated_next_seconds, *,
              expected_plan_sha256):
    """Validate frozen plan integrity and remaining estimate; never approve edits.

    The runner must freeze expected_plan_sha256 separately before execution. An
    attacker controlling both that value and the plan can replace the plan: this
    is not a signature, identity assertion, or review/submission authorization.
    """
    elapsed = _number(elapsed_seconds, 'elapsed seconds')
    next_seconds = _number(estimated_next_seconds, 'estimated next seconds')
    if (not isinstance(plan, dict) or not isinstance(expected_plan_sha256, str)
            or re.fullmatch(r'[0-9a-f]{64}', expected_plan_sha256) is None
            or plan.get('plan_sha256') != expected_plan_sha256):
        raise ValueError('Frozen plan fingerprint mismatch')
    options = plan.get('options')
    if not isinstance(options, dict):
        raise ValueError('Invalid plan options')
    try:
        rebuilt = build_plan(current_view, job_id, plan.get('risks'), **options)
    except TypeError as error:
        raise ValueError('Invalid plan options') from error
    if rebuilt != plan or rebuilt['plan_sha256'] != expected_plan_sha256:
        raise ValueError('Plan changed or current view is stale')
    allowed = rebuilt['budget']['allowed_seconds']
    remaining = None if allowed is None else max(0., allowed-elapsed)
    admitted = bool(rebuilt['selected_ids'] and remaining is not None
                    and elapsed < allowed and next_seconds <= remaining)
    return dict(admitted=admitted, remaining_seconds=remaining,
                reason='within_estimated_budget' if admitted else 'no_remaining_review_budget',
                estimate_only=True, hard_runtime_guarantee=False, authorization=False,
                human_gold=False, automatic_submission=False)



