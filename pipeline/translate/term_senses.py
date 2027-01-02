"""Narrow source-local senses; never change the shared glossary or infer aliases."""
import re
from difflib import SequenceMatcher

from pipeline.preprocess.glossary import _english_term_pattern


def _local_only_term(term, target, scope_layout):
    old = ((term.casefold() == 'sword' and target == '迅刀')
           or (term.casefold() == 'stun' and target == '眩晕'))
    return old or (scope_layout in {'source-local-v2', 'source-local-v3'} and
                  ((term.casefold() == 'blade' and target == '长刃')
                   or (term.casefold() == 'tide' and target == '黑潮')
                   or (term.casefold() == 'works' and target == '生效')
                   or (term.casefold() == 'ultimate' and target == '大招')
                   or (term.casefold() == 'launch' and target == '击飞')
                   or (term.casefold() == 'window' and target in {'输出窗口期', '输出窗口', '窗口期'})))


def unscoped_game_terms(glossary, source_language='en', *, scope_layout='source-local-v2'):
    """Remove known polysemes from cross-ID anchors, without changing the DB."""
    if source_language != 'en':
        return dict(glossary or {})
    return {term: target for term, target in (glossary or {}).items()
            if not _local_only_term(term, target, scope_layout)}


def _compound_spans(source, glossary):
    """Collect all overlapping registered phrases, including nested phrases."""
    return [
        match.span()
        for phrase in glossary if len(phrase.split()) >= 2
        for match in _english_term_pattern(phrase).finditer(source)
    ]


def _term_occurrences(source, term):
    pattern = re.escape(term) + ('s?' if term.casefold() in {'sword', 'blade'} else '')
    return list(re.finditer(rf'(?<![A-Za-z0-9]){pattern}(?![A-Za-z0-9])', source, re.I))


def scoped_term_hints(source, glossary, source_language='en', *, scope_layout='source-local-v2'):
    """Use a game class only when this source ID actually says it is a class.

    Generic narrative sword is a sword. Stun inside the compound stun-locked
    is not an independently translatable game keyword. Neither video genre,
    ASR capitalization, nor a different ID provides word-sense evidence.
    """
    hints = dict(glossary or {})
    if source_language == 'ko':
        for term, target in list(hints.items()):
            if term == '아메시스트' and target == '哀莫西什':
                gemstone_ctx = bool(re.search(r'보석|탄생석|자수정|석어|원석|보석말|광물', source))
                character_ctx = bool(re.search(
                    r'캐릭터|공명자|공명\s*해방|스킬|반주|딜러|픽업|버전|오성|5성|응결|대검|'
                    r'전투|형태|분신|팀원|파티|조화\s*유지|메커니즘|공격|피해량|버프|스탯',
                    source,
                ))
                if gemstone_ctx and not character_ctx:
                    hints.pop(term, None)
        return hints
    if source_language != 'en':
        return hints
    compound_spans = None
    for term, target in list(hints.items()):
        if scope_layout in {'source-local-v2', 'source-local-v3'} and _local_only_term(term, target, scope_layout):
            occurrences = _term_occurrences(source, term)
            if occurrences:
                if compound_spans is None:
                    compound_spans = _compound_spans(source, glossary)
                occurrences = [
                    m for m in occurrences
                    if not any(start <= m.start() and m.end() <= end for start, end in compound_spans)
                ]
            if not occurrences:
                hints.pop(term)
                continue
            if term.casefold() == 'blade' and target == '长刃':
                category_flags = [
                    bool(re.match(r'\s+(?:weapon\s+)?(?:type|class|category)\b',
                                  source[match.end():], re.I)
                         or re.search(r'\bweapon\s+(?:type|class|category)\s*(?:is|:|=)\s*(?:a\s+)?$',
                                      source[:match.start()], re.I))
                    for match in occurrences
                ]
                if any(category_flags) and not all(category_flags):
                    # A per-ID map still cannot bind two senses of the same
                    # surface. Leave interpretation to whole-source guidance.
                    hints.pop(term)
                else:
                    if all(category_flags):
                        hints[term] = target
                    else:
                        hints.pop(term)
                continue
            if term.casefold() == 'tide' and target == '黑潮':
                # The registered Dark Tide remains untouched. An isolated
                # short alias cannot infer that lore identity from theme.
                hints.pop(term)
                continue
            if term.casefold() == 'works' and target == '生效':
                # No source-independent verb/noun decision or title invention.
                hints.pop(term)
                continue
        if term.casefold() == 'sword' and target == '迅刀':
            if not re.search(r'(?<![A-Za-z])swords?(?![A-Za-z])', source, re.I):
                hints.pop(term)
                continue
            category = bool(re.search(
                r'\bsword\s+(?:weapon\s+)?(?:type|class|category)\b'
                r'|\bweapon\s+(?:type|class|category)\s*(?:is|:|=)\s*(?:a\s+)?sword\b',
                source, re.I))
            hints[term] = target if category else '剑'
        elif term.casefold() == 'stun' and target == '眩晕':
            combat = bool(re.search(r'\b(?:enemies|enemy|attacks?|damage|debuff|cooldown|duration|resistance)\b', source, re.I))
            compound = bool(re.search(r'\bstun[ -]+lock(?:ed|ing)?\b', source, re.I))
            if compound or not combat:
                hints.pop(term)
        elif term.casefold() == 'build' and target == '配装':
            occurrences = _term_occurrences(source, term)
            if occurrences and all(
                re.match(r'[\s-]+up\b', source[m.end():], re.I) for m in occurrences
            ):
                hints.pop(term)
        elif term.casefold() == 'launch' and target == '击飞':
            combat_launch = bool(re.search(
                r'\b(?:airborne|mid-?air|juggle|knock|enemy|enemies|boss|combo|attack|hit|hits|strike|skill|heavy\s+attack)\b',
                source, re.I,
            ))
            release_launch = bool(re.search(
                r'\b(?:patch|version|banner|phase|beta|game|update|release|until|january|february|march|april|may|june|july|august|september|october|november|december|live|server|day|date)\b',
                source, re.I,
            ))
            if release_launch or not combat_launch:
                hints.pop(term)
        elif term.casefold() == 'window' and target in {'输出窗口期', '输出窗口', '窗口期'}:
            combat_window = bool(re.search(
                r'\b(?:dps|damage|dmg|burst|rotation|combo|buff|debuff|cooldown|cd|'
                r'attack|dodge|parry|counter|stagger|vulnerability|iframe|invincibility|'
                r'boss|uptime|downtime|proc|cast|opening)\b',
                source, re.I,
            ))
            schedule_window = bool(re.search(
                r'\b(?:marketing|drip|beta|release|patch|banner|rerun|schedule|timeline|'
                r'event|update|launch|reveal|valentine|holiday|date|skin|outfit|pre-?load|'
                r'january|february|march|april|may|june|july|august|september|october|'
                r'november|december|browser|app|software|door|glass|curtain)\b',
                source, re.I,
            ))
            if schedule_window or not combat_window:
                hints.pop(term)
        elif term.casefold() == 'ultimate' and target == '大招':
            occurrences = _term_occurrences(source, term)
            combat_nouns = (
                r'skills?|abilities|ability|bursts?|attacks?|damage|dmg|animations?|'
                r'forms?|liberation|resonance|charges?|energy|cooldowns?|cd|'
                r'multipliers?|scaling|buffs?|debuffs?|casts?|combos?|rotations?|'
                r'moves?|finishers?|hits?|procs?|crits?|stacks?|gauges?|bars?'
            )
            if occurrences and all(
                re.match(rf'\s+(?!(?:{combat_nouns})\b)[a-z]{{3,}}\b', source[m.end():], re.I)
                and not re.search(
                    r'\b(?:cast|use|pop|press|charge|spam|trigger|save|hold|cancel|ult)\b',
                    source[:m.start()], re.I,
                )
                for m in occurrences
            ):
                hints.pop(term)
    return hints


def source_phrase_guidance(source, source_language='en', *, scope_layout='source-local-v2'):
    """Give whole-phrase advice, not an unconditional emotional/combat label."""
    if source_language != 'en':
        return []
    guidance = []
    if scope_layout in {'source-local-v2', 'source-local-v3'} and re.search(r'\bblades?\b', source, re.I):
        guidance.append('blade须按完整短语判断刀、剑或刃等普通含义；只有原文明示武器类别才沿用游戏类别，不凭大写或引号指定类别或新专名')
    if scope_layout in {'source-local-v2', 'source-local-v3'}:
        for quote in re.finditer(r'"([^"\n]+)"|“([^”\n]+)”', source):
            phrase = quote.group(1) or quote.group(2)
            words = re.findall(r'[A-Za-z]+', phrase)
            if (len(words) >= 3 and words[-1].casefold() == 'works'
                    and words[0].casefold() not in {
                        'the', 'a', 'an', 'my', 'your', 'his', 'her', 'our', 'their',
                        'this', 'that', 'it', 'he', 'she', 'they', 'we', 'i'}):
                guidance.append('引用的多词短语须整体判断；末尾works可能是名词组成部分，不能直接按谓词生效拆译；引号不确认游戏专名或官方译名')
                break
    if re.search(r'\bstun[ -]+lock(?:ed|ing)?\b', source, re.I):
        guidance.append('stun locked须整体理解：看预告片时可表示看呆了、震住了；实际战斗连续控制才表示被连续眩晕，不能只按Stun词条拆译')
    if re.search(r'\blocked\s+in\b', source, re.I):
        guidance.append('locked in可表示专注、投入、看入迷；没有行动受限的原文依据时，不译成动不了或被锁死')
    return guidance


def _physical_window(source, source_language):
    if source_language != 'en':
        return False
    return bool(
        re.search(r'\bwindows?\b',source,re.I)
        and re.search(r'\b(?:doors?|glass|curtains?|shutters?)\b',source,re.I)
        and re.search(r'\b(?:open|close|shut|clean|wash|break|broken)\b',source,re.I)
        and not re.search(r'\b(?:damage|attack|burst|dps|cooldown|buff|debuff|browser|software|app|input)\b',source,re.I)
    )


def literal_term_bindings(source, glossary, source_language='en', *, source_local=True, scope_layout='source-local-v2'):
    bindings = {term: target for term, target in scoped_term_hints(source, glossary, source_language, scope_layout=scope_layout).items()
                if source_local and term in glossary and target != glossary[term]}
    if _physical_window(source,source_language):
        bindings.update({term:'窗户' for term,target in glossary.items()
                        if term.casefold() == 'window' and target in {'窗口期','输出窗口','输出窗口期'}})
    return bindings


def has_term_translation(term,target,translated,source='',source_language='en',context_evidence=None):
    if target in translated:
        return True
    from pipeline.translate.context_evidence import context_term_bindings
    contextual = context_term_bindings(source, context_evidence, {term:target}, source_language)
    if target == '窗户' and ((term.casefold() == 'window' and _physical_window(source,source_language)) or contextual.get(term) == '窗户'):
        return bool(re.search(r'窗(?!口|期)',translated))
    if (
        source_language == 'en'
        and term.casefold() == 'pull'
        and target == '抽卡'
        and re.search(r'\bpull(?:ing|ed|s)?\s+for\b', source, re.I)
    ):
        return bool(re.search(r'抽(?!屉|象|空|时间|烟|筋|风|泣|打|身|离|签|奖|血|查|样|水|油)', translated))
    return False


def unconfirmed_compound_variants(source,glossary,source_language):
    if source_language == 'ja':
        return _unconfirmed_japanese_gate_variants(source, glossary)
    if source_language != 'ko':
        return []
    variants=[]
    for term in glossary:
        words=term.split()
        if len(words)<2 or len(words[0])<4 or not re.fullmatch(r'[가-힣]+',words[0]):
            continue
        # A long phonetic prefix plus possessive and a different noun is not an
        # exact registry match. Preserve it for human review, without assigning
        # the compound's official target to the unconfirmed paraphrase.
        pattern=r'(?<![가-힣])([가-힣]{4,})의\s+([가-힣]+)'
        for match in re.finditer(pattern,source):
            prefix=match.group(1)
            near=(abs(len(prefix)-len(words[0]))<=1
                  and SequenceMatcher(None,prefix,words[0]).ratio()>=0.8)
            if near and not match.group(2).startswith(words[1]):
                variants.append(match.group())
    return list(dict.fromkeys(variants))


def _unconfirmed_japanese_gate_variants(source, glossary):
    """Flag a nearby long katakana fragment plus gate, without naming it."""
    registered_fragments = [
        fragment for term in glossary
        for fragment in re.findall(r'[ァ-ヶー]{4,}', term)
    ]
    variants = []
    for match in re.finditer(r'(?<![ァ-ヶー])([ァ-ヶー]{4,})の\s*(?:門|ゲート)', source):
        if match.group() in glossary:
            continue
        prefix = match.group(1)
        # Registered names may include another phonetic prefix. Similarity
        # only requests a human check; it never supplies an official target.
        near = any(
            SequenceMatcher(None, prefix, fragment[start:start + size]).ratio() >= 0.8
            for fragment in registered_fragments
            for size in range(max(4, len(prefix) - 1), len(prefix) + 2)
            for start in range(max(0, len(fragment) - size + 1))
        )
        if near:
            variants.append(match.group())
    return list(dict.fromkeys(variants))


def kinship_gender_unverified(source,translated,source_language):
    return bool(
        source_language == 'ko'
        and re.search(r'(?<![가-힣])동생',source)
        and not re.search(r'남동생|여동생|남자|여자|남성|여성',source)
        and re.search(r'弟弟|妹妹',translated)
    )
