"""Application authority is independent of a model's confidence or error label.

Automatic scope: a single unambiguous numeric token, or a still-literal source
term with an exact current task attestation. General semantic proposals are
diagnostics. A valid span proves location, not the correctness of a rewrite.
"""
import hashlib
import re

POLICY_VERSION = 'task-attested-literal-and-single-number-v2'

# These suffixes change the quantity represented by a bare integer token.
# This is a conservative authority boundary, not a unit conversion engine.
_NUMBER_SCALE_SUFFIX = re.compile(
    r'^\s*[-‐‑–]?\s*(?:[十百千万萬亿億兆십백천만억조]'
    r'|(?:hundred|thousand|million|billion|trillion|dozen)s?(?![A-Za-z])'
    r'|[kmbt](?![A-Za-z]))',
    re.IGNORECASE,
)


def _source(item):
    return str(item.get('source_text', item.get('english', '')))


def _literal_term_patchable(source, original, proof):
    term, target = proof['source'], proof['target']
    pattern = (r'(?<![A-Za-z0-9_])' + re.escape(term) + r'(?![A-Za-z0-9_])'
               if re.search(r'[A-Za-z]', term) else re.escape(term))
    return (original.count(term) == 1 and len(list(re.finditer(pattern, original))) == 1
            and target not in original and source.count(term) == 1)


def _plain_single_number(text):
    matches = list(re.finditer(r'\d+', text))
    if len(matches) != 1:
        return None
    match = matches[0]
    if _NUMBER_SCALE_SUFFIX.match(text[match.end():]):
        return None
    left = text[match.start()-1:match.start()] if match.start() else ''
    right = text[match.end():match.end()+1]
    if ((left and (left.isascii() and left.isalnum() or left in '+-.,/:'))
            or (right and (right.isascii() and right.isalnum() or right in '.,/:'))):
        return None
    return match.group()


def bound_term_evidence(item):
    source = _source(item)
    digest = hashlib.sha256(source.encode('utf-8')).hexdigest()
    result = []
    for proof in item.get('task_term_evidence') or []:
        if (not isinstance(proof, dict) or proof.get('authority') != 'task_attested'
                or proof.get('subtitle_id') != item.get('subtitle_id')
                or proof.get('start') != item.get('start')
                or proof.get('end') != item.get('end')
                or proof.get('source_sha256') != digest):
            continue
        term, target, quote = [proof.get(key) for key in ('source', 'target', 'source_quote')]
        if (not all(isinstance(value, str) and value.strip() for value in (term, target, quote))
                or not proof.get('evidence_quote') or not proof.get('evidence_uri')
                or ' '.join(quote.split()) not in ' '.join(source.split())):
            continue
        pattern = (r'(?<!\w)' + re.escape(term) + r'(?!\w)'
                   if re.search(r'[A-Za-z]', term) else re.escape(term))
        if re.search(pattern, quote) is not None:
            result.append(proof)
    return result


def application_route(item):
    prefixes = {str(reason).split(':', 1)[0] for reason in item.get('reasons') or []}
    if (item.get('review_input_conflict') or item.get('needs_audio_evidence')
            or prefixes.intersection({'source_unresolved', 'canonical_review_input_conflict'})):
        return 'source_evidence_needed'
    original = str(item.get('translated', ''))
    source_number, old_number = _plain_single_number(_source(item)), _plain_single_number(original)
    if ('number_mismatch' in prefixes and source_number is not None
            and old_number is not None and source_number != old_number):
        return 'proven_patch'
    for proof in bound_term_evidence(item):
        if _literal_term_patchable(_source(item), original, proof):
            return 'proven_patch'
    return 'diagnostic_only'


def patch_proofs(item, decision):
    """Every proposed patch must fit the bounded independently checked scope."""
    if application_route(item) == 'source_evidence_needed':
        return [], ['source_evidence_needed']
    errors = decision.get('errors')
    if not isinstance(errors, list) or not errors:
        return [], ['independent_patch_proof_missing']
    source, original = _source(item), str(item.get('translated', ''))
    proofs = []
    for error in errors:
        if not isinstance(error, dict):
            return [], ['independent_patch_proof_missing']
        span, wrong, replacement = [error.get(key) for key in ('source_span', 'translation_span', 'replacement')]
        if (error.get('type') == 'number' and len(errors) == 1
                and _plain_single_number(source) == span == replacement
                and _plain_single_number(original) == wrong
                and isinstance(span, str) and span.isascii() and span.isdigit()
                and isinstance(wrong, str) and wrong.isascii() and wrong.isdigit()
                and wrong != replacement):
            proofs.append({'kind': 'single_numeric_token', 'source_span': span,
                           'translation_span': wrong, 'replacement': replacement})
            continue
        matching = [proof for proof in bound_term_evidence(item)
                    if error.get('type') in {'entity', 'terminology', 'word_sense'}
                    and proof['source'] == wrong and proof['target'] == replacement
                    and isinstance(span, str) and span in source and proof['source'] in span
                    and _literal_term_patchable(source, original, proof)]
        if len(matching) == 1:
            proof = matching[0]
            proofs.append({'kind': 'task_attested_literal_term', **proof})
            continue
        return [], ['independent_patch_proof_missing']
    return proofs, []


def deterministic_decision(item):
    """Prepare a bounded patch locally; no model is needed to substitute tokens."""
    if application_route(item) != 'proven_patch':
        return None
    source, original = _source(item), str(item.get('translated', ''))
    errors = []
    prefixes = {str(reason).split(':', 1)[0] for reason in item.get('reasons') or []}
    source_number, old_number = _plain_single_number(source), _plain_single_number(original)
    if ('number_mismatch' in prefixes and source_number is not None
            and old_number is not None and source_number != old_number):
        errors = [{'type': 'number', 'severity': 'major', 'source_span': source_number,
                   'translation_span': old_number, 'replacement': source_number}]
    else:
        for proof in bound_term_evidence(item):
            term, target = proof['source'], proof['target']
            # Do not replace a substring of another name or choose between
            # multiple occurrences. The attestation identifies an exact term.
            if _literal_term_patchable(source, original, proof):
                errors.append({'type': 'terminology', 'severity': 'major',
                               'source_span': term, 'translation_span': term, 'replacement': target})
    if not errors:
        return None
    from pipeline.translate.review_evidence import apply_review_patches
    decision = {'id': item['subtitle_id'], 'decision': 'replace', 'confidence': 1.0,
                'reason': '本地逐字证据修正；不使用模型自评分作为正确性依据',
                'errors': errors, 'origin': 'deterministic_evidence'}
    try:
        decision['text'] = apply_review_patches(item, decision)
    except ValueError:
        return None
    return decision
