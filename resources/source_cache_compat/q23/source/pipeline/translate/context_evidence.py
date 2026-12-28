"""Conservative canonical context references; never infer a nearest pronoun link.

Facts are source excerpts, not new glossary entries or approved translations.
Only explicit named facts and local definitions bind to an exact current anchor.
"""
import hashlib
import json
import re


def _digest(text):
    return hashlib.sha256(text.encode('utf-8')).hexdigest()


_PATTERNS = {
    'en': [
        ('gender', re.compile(r'(?<![\w])(?P<anchor>[A-Z][a-z]{2,}) is a (?P<value>woman|man)\b')),
        ('kinship', re.compile(r"(?<![\w])(?P<anchor>[A-Z][a-z]{2,}) is (?P<value>[A-Z][a-z]{2,}'s (?:older|younger) (?:sister|brother))\b")),
        ('word_sense', re.compile(r'Here, (?P<anchor>[a-z]+) means (?P<value>[^.!?]+)', re.I)),
        ('reference', re.compile(r"By ['\"](?P<anchor>[^'\"]+)['\"], I mean (?P<value>[A-Z][a-z]{2,})\b")),
    ],
    'ja': [
        ('gender', re.compile(r'(?P<anchor>[ァ-ヶー]{2,})は(?P<value>女性|男性)(?:です|だ)')),
        ('kinship', re.compile(r'(?P<anchor>[ァ-ヶー]{2,})は(?P<value>[ァ-ヶー]{2,}の(?:姉|妹|兄|弟))(?:です|だ)')),
        ('word_sense', re.compile(r'ここで(?P<anchor>[^、。「」]+)とは(?P<value>[^。]+)を意味する')),
        ('reference', re.compile(r'「(?P<anchor>[^」]+)」とは(?P<value>[一-龥ァ-ヶー]{2,})のこと(?:です|だ)')),
    ],
    'ko': [
        ('gender', re.compile(r'(?P<anchor>[가-힣]{2,}?)(?:는|은) (?P<value>여자|남자)(?:입니다|예요|이에요)')),
        ('kinship', re.compile(r'(?P<anchor>[가-힣]{2,}?)(?:는|은) (?P<value>[가-힣]{2,}의 (?:누나|언니|여동생|형|오빠|남동생))(?:입니다|예요|이에요)')),
        ('word_sense', re.compile(r'여기서 (?P<anchor>[가-힣]+)(?:은|는) (?P<value>[^.!?]+?)(?:을|를) 뜻해요')),
        ('reference', re.compile(r"['\"](?P<anchor>[^'\"]+)['\"](?:은|는) (?P<value>[가-힣]{2,})(?:를|을) 가리켜요")),
    ],
}
_REFERENCE = {'en': r'\b(?:they|them|he|she|his|her|my sibling)\b',
              'ja': r'あの人|その人|彼女|彼|きょうだい',
              'ko': r'그 사람|그녀|그의|동생'}


def _anchor_match(text, anchor, language):
    if language == 'en':
        return re.search(r'(?<![\w])' + re.escape(anchor) + r'(?![\w])', text, re.I)
    if language == 'ja' and re.fullmatch(r'[ァ-ヶー]+', anchor):
        return re.search(r'(?<![ァ-ヶー])'+re.escape(anchor)+r'(?![ァ-ヶー])',text)
    if language == 'ko':
        return re.search(r'(?<![가-힣])'+re.escape(anchor)+r'(?=$|\s|[.!?,]|(?:은|는|이|가|을|를|의|에게|만|도|과|와)(?=$|\s|[.!?,]))',text)
    return re.search(re.escape(anchor),text)


def build_context_evidence(batch, all_subs, source_language, *, radius=6):
    """Return exact, hashed canonical references for each target subtitle ID.

    Contradictory facts remain unresolved. Speaker-relative my/your kinship is
    deliberately excluded from cross-cue bindings because speaker IDs are absent.
    """
    all_subs = list(all_subs or batch)
    positions = {sub.id: i for i, sub in enumerate(all_subs)}
    if len(positions) != len(all_subs):
        raise ValueError('Duplicate canonical context IDs')
    result = {}
    for target in batch:
        pos = positions.get(target.id)
        if pos is None or all_subs[pos].text != target.text:
            raise ValueError('Target differs from canonical context')
        facts = []
        for sub in all_subs[max(0, pos-radius):pos+radius+1]:
            for kind, pattern in _PATTERNS.get(source_language, []):
                for match in pattern.finditer(sub.text):
                    # Substrings inside negated, hypothetical, quoted or
                    # interrogative claims do not establish an affirmative fact.
                    if sub.text[:match.start()].strip() or sub.text[match.end():].strip(' .。!！'):
                        continue
                    anchor = match.group('anchor')
                    target_match = _anchor_match(target.text, anchor, source_language)
                    if target_match:
                        facts.append({'kind': kind, 'anchor': anchor, 'value': match.group('value'),
                                      'source_id': sub.id, 'source_span': match.group(),
                                      'source_sha256': _digest(sub.text), 'target_span': target_match.group()})
        supported, unresolved = [], []
        for fact in facts:
            values = {row['value'] for row in facts if (row['kind'], row['anchor']) == (fact['kind'], fact['anchor'])}
            if len(values) > 1:
                unresolved.append({'reason': 'conflicting_context', 'evidence': fact})
            else:
                supported.append(fact)
        if re.search(_REFERENCE.get(source_language, r'(?!)'), target.text, re.I) and not any(row['kind'] == 'reference' for row in supported):
            unresolved.append({'reason': 'reference_link_unproven', 'source_id': target.id,
                               'source_span': target.text, 'source_sha256': _digest(target.text)})
        result[target.id] = {'target_sha256': _digest(target.text), 'supported': supported, 'unresolved': unresolved}
    return result


def format_context_evidence(evidence, *, layout='audit-json-v1'):
    if layout not in {'audit-json-v1', 'source-quotes-v1'}:
        raise ValueError('Unknown prompt evidence layout')
    if not any(row['supported'] or row['unresolved'] for row in evidence.values()):
        return ''
    lines = ['【有原文依据的上下文】',
             'supported 仅为原文事实片段，不能创造译名或把其他 ID 翻入当前句；unresolved 不得细化性别、年龄、所属或指代。']
    for target_id, row in evidence.items():
        if layout == 'audit-json-v1':
            lines.append(f'目标 [{target_id}]: ' + json.dumps(row, ensure_ascii=False))
            lines.extend(f"证据 [{fact['source_id']}]: {fact['source_span']}" for fact in row['supported'])
            continue
        if not row['supported'] and not row['unresolved']:
            continue
        lines.append(f'目标 ID={target_id}（仅限本句）：')
        def fact_line(fact):
            # No source hashes or duplicated full objects in the model input.
            return json.dumps({key: fact[key] for key in
                ('kind', 'anchor', 'value', 'source_id', 'source_span', 'target_span')}, ensure_ascii=False)
        lines.extend('supported：' + fact_line(fact) for fact in row['supported'])
        for fact in row['unresolved']:
            if 'evidence' in fact:
                lines.append('unresolved：' + fact['reason'] + '；' + fact_line(fact['evidence']))
            else:
                lines.append('unresolved：' + fact['reason'] + '；原文=' + json.dumps(fact['source_span'], ensure_ascii=False))
    return '\n'.join(lines) + '\n\n'


def context_term_bindings(source, evidence, glossary, language):
    """Use only explicit literal definitions; do not export new registry aliases."""
    if re.search(r'\bdamage\b|\bburst\b|\bdps\b', source, re.I):
        return {}
    mappings = {'en': {'window': ('glass window', '窗户'), 'charge': ('phone battery', '充电')},
                'ja': {'窓': ('ガラスの窓', '窗户')},
                'ko': {'창': ('유리창', '窗户'), '불': ('조명', '灯')}}
    result = {}
    for fact in (evidence or {}).get('supported', []):
        spec = mappings.get(language, {}).get(fact['anchor'].casefold())
        if fact['kind'] != 'word_sense' or not spec or spec[0].casefold() not in fact['value'].casefold():
            continue
        if not _anchor_match(source, fact['anchor'], language):
            continue
        terms = [term for term in glossary if term.casefold() == fact['anchor'].casefold()]
        for term in terms or [fact['anchor']]:
            # An explicit ordinary-word definition is local evidence even if
            # the game registry has no entry. This never changes the registry.
            result[term] = spec[1]
    return result


def context_resolution_unverified(source, translation, evidence, language):
    """Narrow manual signals for unsupported semantic specificity."""
    if any(row['reason'] == 'conflicting_context' for row in (evidence or {}).get('unresolved', [])):
        return True
    if language == 'en':
        if re.search(r'\bbrother\b', source, re.I) and not re.search(r'兄|哥|弟|手足', translation):
            return True
        if re.search(r'\bsister\b', source, re.I) and not re.search(r'姐|妹|手足', translation):
            return True
        if re.search(r'\bsibling\b', source, re.I) and re.search(r'哥哥|姐姐|弟弟|妹妹', translation):
            return True
        if re.search(r'\b(?:sister|brother)\b',source,re.I) and not re.search(r'\b(?:older|younger|elder|little|big)\b',source,re.I) and re.search(r'哥哥|姐姐|弟弟|妹妹',translation):
            return not any(row['kind'] == 'kinship' for row in (evidence or {}).get('supported', []))
        if re.search(r'\bthey\b',source,re.I) and re.search(r'他们|她们|它们',translation):
            # Supported reference patterns name one person. Such evidence does
            # not authorize plural Chinese; absent a link, retain the manual
            # singular-they check as before.
            return True
        if re.search(r'\bsibling\b',source,re.I) and re.search(r'他们|她们|它们',translation):
            return True
    if language == 'ja' and re.search(r'きょうだい|兄弟',source) and re.search(r'哥哥|姐姐|弟弟|妹妹',translation):
        return True
    return False
