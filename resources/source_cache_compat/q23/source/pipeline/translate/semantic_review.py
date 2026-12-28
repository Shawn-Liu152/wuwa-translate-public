"""Narrow semantic audit hints, backed by exact canonical source spans.

These patterns do not establish translation correctness or authorize a rewrite.
Paraphrases can trigger a hint; unmatched meanings still need a human audit.
"""
import re
from pipeline.translate.semantic_guidance import (
    VIEWER_EXPERIENCE, JAPANESE_COUSIN, JAPANESE_ADMISSION,
    KOREAN_DEMONSTRATIVE_RELATION,
    SPATIAL_BENEATH, JAPANESE_LOCATION, JAPANESE_UNFINISHED_FOCUS,
)


_OWNERS = {
    'my': '我|俺', 'your': '你|您', 'our': '我们|咱们',
    'his': '他', 'her': '她', 'their': '他们|她们|它们',
    '私': '我', '僕': '我', '俺': '我|俺', 'あなた': '你|您', '君': '你',
    '私たち': '我们|咱们', '僕ら': '我们|咱们', '彼': '他', '彼女': '她',
    '내': '我', '제': '我', '우리': '我们|咱们', '네': '你', '너의': '你',
    '그의': '他', '그녀의': '她',
}
_RELATIONS = {
    'sister': '姐|妹|姊', 'brother': '哥|弟|兄', 'friend': '朋友|友人',
    'teammate': '队友|队员', '姉': '姐|姊', '妹': '妹', '兄': '哥|兄',
    '弟': '弟', '友達': '朋友|友人', 'チームメイト': '队友|队员',
    '누나': '姐', '언니': '姐', '형': '哥|兄', '오빠': '哥|兄',
    '동생': '弟|妹|手足', '친구': '朋友|友人', '팀원': '队友|队员',
}
_POSSESSIVES = {
    'en': re.compile(r'\b(my|your|our|his|her|their)\s+(sister|brother|friend|teammate)s?\b', re.I),
    'ja': re.compile(r'(私たち|僕ら|私|僕|俺|あなた|君|彼女|彼)の(姉|妹|兄|弟|友達|チームメイト)'),
    'ko': re.compile(r'(?<![가-힣])(그녀의|너의|그의|우리|내|제|네)\s*(누나|언니|오빠|형|동생|친구|팀원)'),
}
_DIRECTIVES = {
    'en': re.compile(r'^\s*(?:Please\s+)?(?:Open|Close|Use|Press|Hold|Move|Wait)\b(?!\s+world\b)[^.!?\n]*', re.I),
    'ja': re.compile(r'(?:開けて|閉めて|使って|押して|待って)(?:ください|くれ)?(?=[。！？!?\s]|$)'),
    'ko': re.compile(r'(?:열어|닫아|눌러|기다려|물러나)(?:\s*줘)?(?=[.?!\s]|$)'),
}
_FACTUAL_ACTION = re.compile(r'(?:开的是|关的是|用的是|按的是|已经(?:打开|关闭|开了|关了|用了|按了)|(?:打开|关闭|开|关|用|按)了)')
_SPATIAL_OBJECTS = {
    'table': r'桌(?:子)?', 'bridge': '桥', 'floor': r'地(?:板|面)',
    'surface': '表面', 'stairs': '楼梯', 'window': r'窗(?:户)?',
    'balcony': '阳台', 'bed': '床', 'roof': '屋顶', 'water': r'水(?:面)?',
}
_DOWNWARD_RELATION = r'(?:下(?:面|方|边|侧|部|头)?|底(?:下|部)?|之下|低于)'
_CLAUSE_BOUNDARY = re.compile(r'[，。？！!?,；;\n]')
_LOCATION_TARGETS = {
    '廊下': '走廊', '通路': '通道', '入口': '入口', '部屋': '房间',
    '広場': '广场', '階段': '楼梯', '庭': r'庭(?:院)?',
    'ロビー': r'(?:大厅|大堂)',
}
# Require a posture expression; bare 站 also belongs to nouns such as 车站.
_UNSUPPORTED_POSTURE = re.compile(r'站(?:立|着|在|于)|坐(?:着|在|于)|躺(?:着|在|于)')
_EXPLICIT_SOURCE_CAUSE = re.compile(r'ので|(?:だ|です|た|る|い|ない)から')


def _source_clause(source, match):
    """Keep evidence near this match; another sentence cannot clear its risk."""
    left = max(source.rfind(mark, 0, match.start()) for mark in '。！？!?；;\n') + 1
    right = min((pos for mark in '。！？!?；;\n'
                 if (pos := source.find(mark, match.end())) >= 0), default=len(source))
    return source[left:right]


def _has_downward_relation(source, translated, match):
    tail = source[match.end():]
    referent = re.match(r'\s+(?:the|a|an|this|that)\s+(\w+)\b', tail, re.I)
    object_pattern = _SPATIAL_OBJECTS.get(referent.group(1).lower()) if referent else None
    local = r'[^，。？！!?,；;\n]{0,3}'
    if object_pattern:
        return bool(re.search(rf'(?:{object_pattern}){local}{_DOWNWARD_RELATION}'
                              rf'|{_DOWNWARD_RELATION}{local}(?:{object_pattern})', translated))
    # An unfinished "beneath" has no object to bind. Only a nearby location
    # expression counts; an unrelated action such as 放下来 does not.
    return bool(re.search(rf'(?:在|于|往|向|朝){local}{_DOWNWARD_RELATION}', translated))


def _target_location_has_posture(translated, source_location):
    place = next((target for source, target in _LOCATION_TARGETS.items()
                  if source_location.group(0).startswith(source)), None)
    if not place:
        return False
    return any(re.search(place, clause) and _UNSUPPORTED_POSTURE.search(clause)
               for clause in _CLAUSE_BOUNDARY.split(translated))


def _unfinished_focus_adds_explanation(source, translated, focus):
    """Distinguish preserved source words from an invented focus completion.

    These narrow cues are not a clause alignment or semantic correctness proof.
    A noun/purpose in the source cannot excuse another added causal frame.
    """
    source_clause = _source_clause(source, focus)
    target_clause = _CLAUSE_BOUNDARY.split(translated.rstrip('，。？！!?,；;\n'))[-1]
    cause_budget = len(_EXPLICIT_SOURCE_CAUSE.findall(source_clause))
    purpose_budget = len(re.findall(r'ために|為に', source_clause))
    reason_budget = len(re.findall(r'理由|原因', source_clause))
    for word in re.finditer(r'因为|原因|为了', target_clause):
        prefix = target_clause[:word.start()].rstrip()
        adds_focus = bool(re.search(r'(?:是|原因)$', prefix))
        if word.group() == '原因':
            tail = target_clause[word.end():]
            reason_frame = prefix.endswith('的') and re.match(r'是(?!在)|在于|为|就是', tail)
            if reason_budget == 0 or reason_frame:
                return True
            reason_budget -= 1
        elif word.group() == '因为':
            if adds_focus or cause_budget == 0:
                return True
            cause_budget -= 1
        else:
            if adds_focus or purpose_budget == 0:
                return True
            purpose_budget -= 1
    return False


def semantic_review_signals(source, translated, source_language='en'):
    signals = []

    def add(reason, match, explanation):
        signals.append({'reason': reason, 'source_span': match.group(0), 'explanation': explanation})

    if not source or not translated.strip():
        return signals
    if source_language == 'en':
        spatial = SPATIAL_BENEATH.search(source)
        if spatial and not _has_downward_relation(source, translated, spatial):
            add('spatial_relation_unverified', spatial, 'beneath明示下方方向；请核对译文是否漏掉该空间关系，原文残句仍不猜宾语')
        viewer = VIEWER_EXPERIENCE.search(source)
        if (viewer and not re.search(r"\bI(?:\s+(?:have|had)|'ve|’ve)\s+(?:ever\s+)?seen\b", source, re.I)
                and re.search(r'我[^，。？！!?,；;]{0,10}(?:见过|看过|看到过|见到过)', translated)
                and not re.search(r'(?:你|您)[^，。？！!?,；;]{0,10}(?:见过|看过|看到过|见到过)', translated)):
            add('subject_object_unverified', viewer, '当前片段的见闻主体是you；请核对译文是否错误换成说话人自己')
        negative_result = re.search(r"\b(?:didn't|did not)\s+pull\s+(?!for\b)[A-Z][A-Za-z]+\b", source)
        if negative_result and re.search(r'(?:没|没有)抽(?!到)(?=[\u4e00-\u9fff])', translated):
            add('gacha_attempt_ambiguous', negative_result, '项目抽卡契约要求保留未获得结果；请核对是否改成没有尝试')
        attempt = re.search(r'\b(?:pulled|pulling|pull)\s+for\s+[A-Z][A-Za-z]+\b', source)
        ambiguous = re.search(r'抽了([^\d，。？！!?,；;]{1,10})', translated)
        if attempt and ambiguous:
            local = translated[max(0, ambiguous.start()-12):ambiguous.end()]
            if not re.search(r'为了|想|试着|尝试|准备|打算|去抽|次|几抽|数抽', local):
                add('gacha_attempt_ambiguous', attempt, '原文只明示抽卡尝试；请核对译文是否暗示获得角色')

    if source_language == 'ja':
        location = JAPANESE_LOCATION.search(source)
        if (location and not re.search(r'立(?:つ|って|った|ち)|座(?:る|って|った|り)|坐|寝|横たわ',
                                       _source_clause(source, location))
                and _target_location_has_posture(translated, location)):
            add('unsupported_detail_unverified', location, '原文只明示人在某处；请核对译文姿态是否有对应原文依据')
        focus = JAPANESE_UNFINISHED_FOCUS.search(source)
        if focus and _unfinished_focus_adds_explanation(source, translated, focus):
            add('unfinished_clause_unverified', focus, 'のは后半未完，尚不能指定原因或目的；请保留已明示内容和未完状态')
        cousin = JAPANESE_COUSIN.search(source)
        if cousin and re.search(r'(?:表|堂)(?:哥|姐|弟|妹)', translated):
            add('kinship_specificity_unverified', cousin, '当前堂表亲称谓被指定成性别、长幼或支系；请核对对应原文依据')
        admission = JAPANESE_ADMISSION.search(source)
        if (admission and re.search(r'(?:别|不要|不能|不准)[^，。？！!?,；;]{0,4}(?:进|入)', translated)
                and not re.search(r'让|使|放|装|送|带|拿|把|允许|准许|准进|准入', translated)):
            add('action_direction_unverified', admission, '入れないで的使进入/放入方向可能被改成自己不进入；省略宾语仍须核对')

    if source_language == 'ko':
        for match in KOREAN_DEMONSTRATIVE_RELATION.finditer(source):
            relation = _RELATIONS[match.group(2)]
            owner_relation = rf'(?:那位的|这位的|那个人的|那人的|(?:他|她)(?:的)?)[^，。？！!?,；;]{{0,3}}(?:{relation})'
            if not re.search(owner_relation, translated):
                add('possessive_relation_unverified', match, '原文是那位的亲属或朋友；请核对是否把那位本人改成该亲属')

    directive_pattern = _DIRECTIVES.get(source_language)
    directive = directive_pattern.search(source) if directive_pattern else None
    if directive and _FACTUAL_ACTION.search(translated):
        add('imperative_mood_changed', directive, '原文有动作要求；请核对事实性措辞是否改变请求或指令')

    possessive_pattern = _POSSESSIVES.get(source_language)
    for match in possessive_pattern.finditer(source) if possessive_pattern else ():
        owner, relation = (value.casefold() for value in match.groups())
        # Keep the owner close to its relation. An unrelated pronoun elsewhere
        # in the sentence is not evidence that this ownership survived.
        target_pattern = rf'(?:{_OWNERS[owner]})[^，。？！!?,；;]{{0,4}}(?:{_RELATIONS[relation]})'
        if not re.search(target_pattern, translated):
            add('possessive_relation_unverified', match, '原文明示关系所有格；请核对对应人物关系是否保留')
    return signals
