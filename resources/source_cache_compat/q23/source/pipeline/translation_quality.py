"""Deterministic checks on synthetic cases; no human quality claims."""
import json
import hashlib
from pathlib import Path
import re
import unicodedata


def normalized_quality_source(source):
    return ''.join(character for character in unicodedata.normalize('NFKC', source).casefold() if character.isalnum())


def load_quality_pack(path):
    payload = json.loads(Path(path).read_text(encoding='utf-8'))
    if (payload.get('schema_version') != 1 or payload.get('synthetic_only') is not True
            or payload.get('human_gold') is not False):
        raise ValueError('Only versioned synthetic, non-human-gold packs are supported')
    cases = payload.get('cases')
    if not isinstance(cases, list) or not cases:
        raise ValueError('Pack must contain cases')
    ids, sources, rows = set(), set(), []
    for row in cases:
        case_id, source, language = row.get('id'), row.get('source'), row.get('language')
        if (not isinstance(case_id, str) or not case_id.strip() or case_id in ids
                or language not in {'en', 'ja', 'ko'}
                or not isinstance(source, str) or not source.strip()):
            raise ValueError('Invalid or duplicate case identity')
        normalized = (language, normalized_quality_source(source))
        if normalized in sources:
            raise ValueError('Duplicate normalized source')
        ids.add(case_id)
        sources.add(normalized)
        rows.append({**row, 'human_gold': False})
    return rows


def _output_index(cases, outputs):
    expected = {row['id'] for row in cases}
    index = {}
    for row in outputs:
        case_id = row.get('case_id')
        if case_id not in expected or case_id in index or not isinstance(row.get('translation'), str):
            raise ValueError('Invalid, extra or duplicate output identity')
        index[case_id] = row
    if set(index) != expected:
        raise ValueError('Missing output identity')
    return index


def _machine_flags(source, translation):
    # These checks are audit hints. Chinese number spellings can be correct.
    if not translation.strip():
        return ['empty_translation']
    source_numbers = set(re.findall(r'\d+(?:\.\d+)?', unicodedata.normalize('NFKC', source)))
    target_numbers = set(re.findall(r'\d+(?:\.\d+)?', unicodedata.normalize('NFKC', translation)))
    if source_numbers and not target_numbers:
        return ['number_not_observable']
    if source_numbers and source_numbers != target_numbers:
        return ['number_mismatch']
    return []


def compare_quality_outputs(cases, before, after):
    """Align every source ID and compare observable flags, never semantic accuracy."""
    baseline, candidate = _output_index(cases, before), _output_index(cases, after)
    rows = []
    for case in cases:
        case_id = case['id']
        old, new = baseline[case_id], candidate[case_id]
        old_flags = _machine_flags(case['source'], old['translation'])
        new_flags = _machine_flags(case['source'], new['translation'])
        rows.append({
            'case_id': case_id, 'language': case['language'], 'source': case['source'],
            'meaning_notes': case.get('meaning_notes', ''),
            'baseline': old['translation'], 'candidate': new['translation'],
            'baseline_flags': old_flags, 'candidate_flags': new_flags,
            'baseline_risk_reasons': old.get('risk_reasons', []),
            'candidate_risk_reasons': new.get('risk_reasons', []),
            'new_flags': sorted(set(new_flags) - set(old_flags)),
            'cleared_flags': sorted(set(old_flags) - set(new_flags)),
            'changed': old['translation'] != new['translation'],
        })
    return {
        'schema_version': 1, 'synthetic_only': True, 'human_gold': False,
        'quality_accuracy': None,
        'summary': {
            'cases': len(rows), 'changed_cases': sum(row['changed'] for row in rows),
            'baseline_machine_flag_cases': sum(bool(row['baseline_flags']) for row in rows),
            'candidate_machine_flag_cases': sum(bool(row['candidate_flags']) for row in rows),
            'new_machine_flag_cases': sum(bool(row['new_flags']) for row in rows),
            'cleared_machine_flag_cases': sum(bool(row['cleared_flags']) for row in rows),
        },
        'rows': rows,
    }


def verify_quality_manifest(path):
    manifest_path = Path(path)
    payload = json.loads(manifest_path.read_text(encoding='utf-8'))
    if payload.get('synthetic_only') is not True or payload.get('human_gold') is not False:
        raise ValueError('Manifest must describe synthetic, non-human-gold data')
    hashes = payload.get('files_sha256')
    if not isinstance(hashes, dict) or not hashes:
        raise ValueError('Missing frozen file checksums')
    for filename, expected in hashes.items():
        if not isinstance(filename, str) or Path(filename).name != filename or filename in {'.', '..'}:
            raise ValueError('Manifest files must be local basenames')
        source_path = manifest_path.parent / filename
        if not source_path.is_file() or hashlib.sha256(source_path.read_bytes()).hexdigest() != expected:
            raise ValueError('Frozen pack checksum mismatch')
    return payload


def load_quality_outputs(path):
    payload = json.loads(Path(path).read_text(encoding='utf-8'))
    if (payload.get('schema_version') != 1 or payload.get('synthetic_only') is not True
            or payload.get('human_gold') is not False or payload.get('status') != 'complete'
            or payload.get('errors') != [] or not isinstance(payload.get('rows'), list)):
        raise ValueError('Only complete synthetic, non-human-gold runs can be compared')
    return payload['rows']


def validate_quality_run_pair(before, after, pack_sha256):
    fields = ('model', 'temperature', 'batch_size', 'thinking', 'pack_sha256')
    if any(field not in before or field not in after or before[field] != after[field] for field in fields):
        raise ValueError('Model, parameters and frozen pack must match')
    if before['pack_sha256'] != pack_sha256:
        raise ValueError('Run uses a different frozen pack')
