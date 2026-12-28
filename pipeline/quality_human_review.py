"""Offline review with blank judgments and immutable observation identities."""
import csv
import hashlib
import json
from datetime import datetime
from pathlib import Path

LABEL_FIELDS = ('source_usable', 'correct', 'severity', 'needs_review', 'error_types',
                'source_span', 'review_notes', 'reviewer', 'reviewed_at')
MACHINE_FIELDS = ('observation_id', 'case_id', 'language', 'source', 'context', 'translation',
                  'source_sha256', 'translation_sha256')
AUTOMATED = {'human', 'ai', 'assistant', 'chatgpt', 'codex', 'llm', 'model', 'hermes', 'deepseek', 'gpt'}


def digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


def observation(case, translation):
    context = json.dumps(case.get('context') or [], ensure_ascii=False, separators=(',', ':'))
    source_hash = digest(json.dumps([case['language'], case['source'], context], ensure_ascii=False))
    translation_hash = digest(translation)
    return {'observation_id': digest(source_hash+translation_hash), 'case_id': case['id'],
            'language': case['language'], 'source': case['source'], 'context': context,
            'translation': translation, 'source_sha256': source_hash, 'translation_sha256': translation_hash}


def prepare_review(cases, runs, destination):
    """Deduplicate identical outputs, retaining all run/round uses in a manifest."""
    destination = Path(destination)
    destination.mkdir(exist_ok=False)
    by_id = {case['id']: case for case in cases}
    rows, uses = {}, []
    for run_name, run in runs.items():
        if run.get('status') != 'complete' or run.get('errors'):
            raise ValueError('Incomplete model run cannot enter review')
        if {row['case_id'] for row in run['rows']} != set(by_id) or len(run['rows']) != len(by_id):
            raise ValueError('Run case coverage differs')
        for output in run['rows']:
            case = by_id[output['case_id']]
            if output['source'] != case['source']:
                raise ValueError('Run source changed')
            for stage, field in (('round1', 'round1'), ('final', 'translation')):
                row = observation(case, output[field])
                rows[row['observation_id']] = row
                uses.append({'run': run_name, 'stage': stage, 'case_id': case['id'],
                             'observation_id': row['observation_id'], 'flagged': bool(output.get('risk_reasons'))})
    manifest = {'schema_version': 1, 'status': 'awaiting_genuine_human_review',
                'human_reviewed': False, 'observations': list(rows.values()), 'uses': uses}
    (destination/'manifest.json').write_text(json.dumps(manifest, ensure_ascii=False, indent=2)+'\n', encoding='utf-8')
    with (destination/'review.csv').open('w', newline='', encoding='utf-8-sig') as stream:
        writer = csv.DictWriter(stream, fieldnames=MACHINE_FIELDS+LABEL_FIELDS)
        writer.writeheader()
        writer.writerows({**row, **{field: '' for field in LABEL_FIELDS}} for row in rows.values())
    return manifest


def validate_labels(manifest, labelled_rows):
    expected = {row['observation_id']: row for row in manifest['observations']}
    result, source_usability = {}, {}
    for row in labelled_rows:
        identity = row.get('observation_id')
        if identity not in expected or identity in result:
            raise ValueError('Unknown/duplicate observation')
        if any(row.get(field) != expected[identity][field] for field in MACHINE_FIELDS):
            raise ValueError('Immutable source/output fields changed')
        if any(not str(row.get(field, '')).strip() for field in ('source_usable','correct','severity','needs_review','review_notes','reviewer','reviewed_at')):
            raise ValueError('Genuine review incomplete')
        if any(row[field] not in {'yes', 'no'} for field in ('source_usable','correct','needs_review')):
            raise ValueError('Invalid human boolean')
        if row['severity'] not in {'none','minor','major','critical'}:
            raise ValueError('Invalid human severity')
        if (row['correct'] == 'yes') != (row['severity'] == 'none'):
            raise ValueError('Correctness/severity conflict')
        reviewer = row['reviewer'].strip().casefold()
        if reviewer in AUTOMATED or any(token in reviewer for token in ('codex','chatgpt','deepseek','hermes','gpt-')):
            raise ValueError('Automated/generic reviewer identity refused')
        if datetime.fromisoformat(row['reviewed_at'].replace('Z','+00:00')).tzinfo is None:
            raise ValueError('Review timestamp needs timezone')
        if row['correct'] == 'no' and (not row.get('error_types') or not row.get('source_span') or row['source_span'] not in row['source']):
            raise ValueError('Wrong output needs exact source evidence and error type')
        source_key = row['source_sha256']
        if source_key in source_usability and source_usability[source_key] != row['source_usable']:
            raise ValueError('Conflicting source usability judgments')
        source_usability[source_key] = row['source_usable']
        result[identity] = row
    if set(result) != set(expected):
        raise ValueError('Missing genuine labels')
    return result


def human_metrics(manifest, labelled_rows, baseline='baseline', candidate='candidate'):
    labels = validate_labels(manifest, labelled_rows)
    index = {(use['run'], use['stage'], use['case_id']): use for use in manifest['uses']}
    summaries = {}
    languages = {row['case_id']:row['language'] for row in manifest['observations']}
    def cohort(case_id):
        pieces = case_id.split('-')
        split = 'context' if '-context-' in case_id else pieces[0] if pieces[0] in {'regression','holdout'} else 'other'
        return split+'-'+languages[case_id]
    for run in sorted({key[0] for key in index}):
        uses = [use for use in manifest['uses'] if use['run'] == run and use['stage'] == 'final']
        evaluable = [use for use in uses if labels[use['observation_id']]['source_usable'] == 'yes']
        summaries[run] = {
            'evaluable_cases': len(evaluable),
            'correct': sum(labels[use['observation_id']]['correct'] == 'yes' for use in evaluable),
            'severe_errors': sum(labels[use['observation_id']]['severity'] in {'major','critical'} for use in evaluable),
            'missed_risks': sum(labels[use['observation_id']]['needs_review'] == 'yes' and not use['flagged'] for use in evaluable),
            'false_risks': sum(labels[use['observation_id']]['needs_review'] == 'no' and use['flagged'] for use in evaluable),
            'reviewer_repaired': 0, 'reviewer_degraded': 0,
        }
        summaries[run]['accuracy'] = summaries[run]['correct']/len(evaluable) if evaluable else None
        # Risk flags describe Round 1 detection. Judging them against a repaired
        # final would misclassify successful detections as false positives.
        summaries[run]['missed_risks'] = 0
        summaries[run]['false_risks'] = 0
        true_positive = 0
        groups = {}
        for use in evaluable:
            before = labels[index[(run,'round1',use['case_id'])]['observation_id']]
            after = labels[use['observation_id']]
            needed = before['needs_review'] == 'yes'
            summaries[run]['missed_risks'] += needed and not use['flagged']
            summaries[run]['false_risks'] += not needed and use['flagged']
            true_positive += needed and use['flagged']
            summaries[run]['reviewer_repaired'] += before['correct'] == 'no' and after['correct'] == 'yes'
            summaries[run]['reviewer_degraded'] += before['correct'] == 'yes' and after['correct'] == 'no'
            group = groups.setdefault(cohort(use['case_id']), {'cases':0,'correct':0,'severe_errors':0,
                                      'missed_risks':0,'false_risks':0,'reviewer_repaired':0,'reviewer_degraded':0})
            group['cases'] += 1
            group['correct'] += after['correct'] == 'yes'
            group['severe_errors'] += after['severity'] in {'major','critical'}
            group['missed_risks'] += needed and not use['flagged']
            group['false_risks'] += not needed and use['flagged']
            group['reviewer_repaired'] += before['correct'] == 'no' and after['correct'] == 'yes'
            group['reviewer_degraded'] += before['correct'] == 'yes' and after['correct'] == 'no'
        fp, fn = summaries[run]['false_risks'], summaries[run]['missed_risks']
        summaries[run]['risk_precision'] = true_positive/(true_positive+fp) if true_positive+fp else None
        summaries[run]['risk_recall'] = true_positive/(true_positive+fn) if true_positive+fn else None
        summaries[run]['cohorts'] = groups
        for group in groups.values():
            group['accuracy'] = group['correct']/group['cases']
    repaired, degraded, comparisons = 0, 0, {}
    if baseline in summaries and candidate in summaries:
        for case_id in {key[2] for key in index if key[:2] == (baseline,'final')}:
            old = labels[index[(baseline,'final',case_id)]['observation_id']]
            new = labels[index[(candidate,'final',case_id)]['observation_id']]
            if old['source_usable'] == new['source_usable'] == 'yes':
                repaired += old['correct'] == 'no' and new['correct'] == 'yes'
                degraded += old['correct'] == 'yes' and new['correct'] == 'no'
                group = comparisons.setdefault(cohort(case_id), {'cases':0,'repaired':0,'degraded':0})
                group['cases'] += 1
                group['repaired'] += old['correct'] == 'no' and new['correct'] == 'yes'
                group['degraded'] += old['correct'] == 'yes' and new['correct'] == 'no'
    return {'human_reviewed': True, 'runs': summaries, 'candidate_repaired': repaired, 'candidate_degraded': degraded,
            'candidate_comparison_by_cohort': comparisons}
