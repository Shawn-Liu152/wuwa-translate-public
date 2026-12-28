"""Validate localized reviewer suggestions; no model correctness score here."""
import re

ERROR_TYPES = frozenset({'omission', 'addition', 'negation', 'number', 'terminology',
                         'entity', 'subject_object', 'mood', 'ability_willingness',
                         'attempt_result', 'ownership', 'kinship', 'reference', 'word_sense'})
SEVERITIES = frozenset({'minor', 'major', 'critical'})


def validate_review_evidence(item, decision, *, check_model_text=True):
    canonical = str(item.get('source_text', item.get('english', '')))
    original = str(item.get('translated', ''))
    errors = decision.get('errors')
    if not isinstance(errors, list) or not errors:
        return ['missing_error_evidence']
    reasons, patches = [], []
    for error in errors:
        if not isinstance(error, dict):
            reasons.append('invalid_error_evidence')
            continue
        if error.get('type') not in ERROR_TYPES:
            reasons.append('invalid_error_type')
        if error.get('severity') not in SEVERITIES:
            reasons.append('invalid_error_severity')
        span = error.get('source_span')
        if not isinstance(span, str) or not span.strip() or span not in canonical:
            reasons.append('canonical_evidence_invalid')
        wrong, replacement = error.get('translation_span'), error.get('replacement')
        if not isinstance(wrong, str) or not isinstance(replacement, str) or wrong == replacement:
            reasons.append('invalid_translation_patch')
            continue
        start = error.get('translation_start')
        if wrong == '':
            if original != '' or start != 0 or error.get('type') != 'omission':
                reasons.append('unanchored_insertion')
                continue
        elif start is None:
            if original.count(wrong) != 1:
                reasons.append('translation_span_ambiguous')
                continue
            start = original.index(wrong)
        if type(start) is not int or start < 0 or original[start:start+len(wrong)] != wrong or start > len(original):
            reasons.append('translation_span_invalid')
            continue
        patches.append((start, start+len(wrong), replacement))
    patches.sort()
    if any(left[1] > right[0] or left[0] == right[0] for left, right in zip(patches, patches[1:])):
        reasons.append('overlapping_patches')
    if not reasons:
        candidate = original
        for start, end, replacement in reversed(patches):
            candidate = candidate[:start] + replacement + candidate[end:]
        original_compact = re.sub(r'[\W_]+', '', original)
        candidate_compact = re.sub(r'[\W_]+', '', candidate)
        if any(candidate_compact.count(candidate_compact[i:i+8]) > max(1, original_compact.count(candidate_compact[i:i+8]))
               for i in range(max(0, len(candidate_compact)-7))):
            # A structurally valid one-character anchor can copy the surrounding
            # clause into itself. Refuse newly repeated long spans; source-driven
            # intentional repetition can still be handled by a person.
            reasons.append('introduced_repetition')
        if check_model_text and candidate != str(decision.get('text', '')):
            reasons.append('nonminimal_rewrite')
    return sorted(set(reasons))


def apply_review_patches(item, decision):
    """Construct only evidence-validated patches, ignoring free-form rewrites."""
    if validate_review_evidence(item, decision, check_model_text=False):
        raise ValueError('Invalid localized patches')
    original = str(item.get('translated',''))
    patches = []
    for error in decision['errors']:
        span = error['translation_span']
        start = error.get('translation_start', original.index(span) if span else 0)
        patches.append((start,start+len(span),error['replacement']))
    for start,end,replacement in sorted(patches,reverse=True):
        original = original[:start]+replacement+original[end:]
    return original


def localized_review_prompt(instructions):
    instructions['rules'].extend([
        'replace 必须给出 errors：错误类型、严重度、当前 source_text 的逐字 source_span、Round 1 中错误的 translation_span 和最小 replacement。正确中文必须保持原样；text 必须等于按这些不重叠补丁修改 Round 1 的结果。',
        'translation_span 重复出现时给出 translation_start（Unicode 字符从0计数）；非空原译的漏译用邻近中文片段作补丁锚点，不使用空插入。原译完全为空时 omission 可使用空片段和偏移0。',
        'keep 返回 errors=[]；严重度和 confidence 是模型建议，不是人工质量评分。上下文只能使用 context_evidence 中 supported 的原文事实，unresolved 继续人工核对，不可自行细化称谓或指代。',
        'neighbor_before/neighbor_after 同时给出相邻 canonical 原文与 Round 1 中文。跨 ID 的中文可能因语序在相邻行承接：先连读检查，不得因为当前源行未出现就删除必要成分，也不得将相邻行已译内容重复移入本行。需要同时改多个 ID 时保留为人工诊断，不能只发布其中一条。',
        'task_term_evidence 只对绑定的 ID、原文版本及时间有效。语义改写和 confidence 不能获得自动采纳权限；普通词、亲属、指代及所有格的建议继续核对。',
        '成品中文不允许假名或韩文残留。讨论普通词义时，被引用的普通外语词也应译成有原文依据的中文词并保留原引号；不能用“必要引用”返回含残留的 keep。例如 문 表示出入口的门，可仅替换中文中的 문 为门。未知专名仍不得自行音译，保留人工处理。',
    ])
    instructions['output_schema']['results'][0]['errors'] = [{
        'type': 'one of: ' + ', '.join(sorted(ERROR_TYPES)), 'severity': 'minor, major or critical',
        'source_span': 'exact nonempty current source_text span',
        'translation_span': 'exact erroneous Round 1 Chinese span',
        'replacement': 'minimal corrected Chinese span', 'translation_start': 'optional integer offset, required for repeated spans',
    }]
    return instructions
