"""Conservative task-local proper-name candidate discovery."""
from __future__ import annotations

import re
import unicodedata
from difflib import SequenceMatcher
from functools import lru_cache


@lru_cache(maxsize=1024)
def _english_term_pattern(source: str) -> re.Pattern:
    """Cache only glossary spelling, never text, targets or entity decisions."""
    return re.compile(rf"(?<![A-Za-z0-9]){re.escape(source)}(?![A-Za-z0-9])", re.IGNORECASE)


_EN_TITLE_RUN = re.compile(r"\b[A-Z][a-z]{2,}(?:[ -][A-Z][a-z]{2,})*\b")
_EN_URL = re.compile(r"(?:https?://|www\.)\S+", re.IGNORECASE)
_EN_CONTEXTUAL_ENTITY_CUE = re.compile(
    r"(?:sponsored\s+by|sponsor(?:ed)?|brought\s+to\s+you\s+by|"
    r"thanks\s+to|check\s+out|visit|download|try|use(?:\s+code)?)"
    r"[\s:,-]{0,12}$",
    re.IGNORECASE,
)
_EN_STOPWORDS = {
    "A", "Actually", "An", "And", "Because", "Boss", "But", "Check", "Dps",
    "Boy", "Brother", "Dad", "Dude", "Everyone", "Father", "Finally",
    "Friend", "Get", "Girl", "Guy", "Guys", "He", "Her", "Hello", "Here", "How", "Hp",
    "I", "It", "Look", "Make", "Man", "Maybe", "My", "No", "Oh", "Okay",
    "Kid", "Mom", "Mother", "Our", "Please", "See", "She", "Sister", "Someone",
    "Take", "That", "The", "Their", "Then", "There", "Think",
    "These", "They", "This", "Those", "Today", "Tomorrow", "Watch", "We", "What",
    "When", "Where", "Who", "Why", "Woman", "Wow", "Yes", "You", "Your",
    # 2026-08-10 EN 审计（lWgwc_xNzrg）：句首大写普通词误报校准。
    # 感叹词/虚词/常见名在任何位置都不是实体证据，直接进 stopword。
    "Bro", "God", "Hey", "Jesus", "Jim", "Like", "Lily", "Rome",
}

# 单个 Title Case token 的普通词判定（casefolded）：普通英文词 + 常见
# 人名。字幕断句与标点经常产生非句首大写；真实体（Rulah 等 glossary 外、
# 大写且非词典词的 ASR 变体/人名/地名）不在此列，必须保留。
_EN_COMMON_SINGLE_WORDS = frozenset({
    # Closed-class words in sentence/ASR starts are not unknown-name evidence.
    # Exact verified glossary names are resolved before this fallback filter.
    "all", "just", "now", "not", "even", "are", "have", "did", "also",
    "got", "can", "once", "after", "does", "has", "had", "was", "were",
    "will", "would", "could", "should", "must", "might", "over", "under",
    "before", "during", "since", "until", "within", "without", "about",
    "goat",
    # Conversational starters / interjections / discourse markers
    "absolutely", "alright", "anyway", "anyways", "apparently", "basically",
    "besides", "bye", "certainly", "clearly", "correct", "definitely",
    "exactly", "fine", "fortunately", "frankly", "gee", "geez", "gosh",
    "great", "hi", "honestly", "hopefully", "however", "indeed", "listen",
    "luckily", "meanwhile", "moreover", "nevertheless", "nice", "nonetheless",
    "nope", "obviously", "otherwise", "perhaps", "precisely", "probably",
    "really", "regardless", "right", "sadly", "seriously", "sorry", "sure",
    "thanks", "thank", "therefore", "thus", "unfortunately", "wait",
    "welcome", "well", "yeah", "yep", "whoa", "oops", "ouch", "yikes",
    "aha", "huh", "hmm", "phew", "dang", "damn", "heck", "crap", "shoot",
    "ugh",
    # Common verbs (imperative / declarative sentence starts)
    "agree", "aim", "answer", "ask", "attack", "begin", "believe", "break", "bring",
    "build", "buy", "call", "catch", "change", "choose", "come", "cook",
    "count", "create", "cry", "dance", "decide", "defend", "die", "do",
    "draw", "dream", "drink", "drive", "drop", "eat", "end", "enjoy",
    "escape", "explain", "feel", "feels", "fight", "find", "finish", "fix",
    "fly", "follow", "forget", "forgive", "give", "go", "grab", "guess",
    "happen", "happens", "hate", "hear", "help", "hide", "hold", "hope",
    "hurt", "join", "jump", "keep", "kill", "know", "laugh", "learn",
    "leave", "let", "live", "looks", "lose", "love", "meet", "move", "need",
    "notice", "open", "pay", "pick", "play", "point", "pray", "prepare",
    "protect", "pull", "push", "put", "question", "quit", "reach", "read",
    "realize", "relax", "remember", "return", "run", "save", "say", "search",
    "sell", "send", "seems", "share", "shout", "show", "sing", "sit",
    "sleep", "smile", "sounds", "speak", "spend", "stand", "start", "stay",
    "stop", "study", "suppose", "swim", "talk", "teach", "tell", "throw",
    "touch", "travel", "try", "turns", "understand", "use", "visit", "wake",
    "walk", "want", "warn", "wear", "wish", "win", "wonder", "work", "worry",
    "write",
    # Common nouns / pronouns / determiners (sentence-initial)
    "anybody", "anyone", "anything", "attention", "back", "bottom", "chance", "child",
    "children", "city", "day", "death", "door", "earth", "everybody",
    "everything", "family", "fire", "floor", "front", "game", "ground",
    "group", "half", "hand", "head", "heart", "home", "hour", "house",
    "idea", "joy", "kind", "king", "land", "life", "light", "line", "lot",
    "madam", "money", "month", "morning", "mountain", "music", "name", "night", "sir",
    "nobody", "nothing", "number", "ocean", "one", "part", "peace", "people",
    "person", "place", "plan", "point", "power", "problem", "question",
    "rain", "reason", "rest", "road", "room", "sea", "side", "sky",
    "something", "son", "song", "soul", "sound", "space", "star", "stars",
    "story", "street", "sun", "sword", "table", "team", "thing", "things",
    "time", "top", "town", "tree", "trouble", "truth", "turn", "voice",
    "war", "water", "way", "week", "wind", "window", "winter", "word",
    "words", "world", "year", "yesterday",
    # Common adjectives / adverbs
    "afraid", "again", "ago", "almost", "alone", "along", "already",
    "always", "amazing", "angry", "another", "any", "around", "away",
    "awesome", "bad", "beautiful", "better", "big", "black", "blue",
    "brave", "bright", "busy", "calm", "careful", "certain", "cheap",
    "clean", "clear", "close", "cold", "cool", "crazy", "cute", "dark",
    "dead", "dear", "different", "difficult", "dirty", "down", "dry", "dumb",
    "early", "easy", "empty", "enough", "every", "excited", "expensive",
    "fair", "false", "fast", "few", "final", "first", "foreign", "free",
    "full", "fun", "funny", "future", "gentle", "glad", "golden", "good",
    "green", "happy", "hard", "healthy", "heavy", "high", "holy", "hot", "huge",
    "hungry", "important", "impossible", "interesting", "large", "last",
    "late", "lazy", "loud", "lovely", "low", "lucky", "main", "many",
    "merry", "modern", "more", "most", "much", "narrow", "near",
    "necessary", "new", "normal", "old", "only", "other", "own", "perfect",
    "plain", "possible", "pretty", "proud", "quick", "quiet", "rare",
    "ready", "real", "red", "rich", "round", "safe", "same", "scared",
    "second", "serious", "sharp", "short", "shy", "sick", "silent",
    "simple", "slow", "small", "smart", "soft", "special", "strange",
    "strong", "stupid", "sweet", "tall", "terrible", "thick", "thin",
    "third", "tired", "together", "tough", "true", "ugly", "united",
    "unknown", "unusual", "up", "useful", "usual", "warm", "weak", "weird",
    "wet", "white", "whole", "wide", "wild", "wise", "wonderful", "wrong",
    "yellow", "young",
    # Number words
    "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "hundred", "thousand", "million", "billion",
    # Days / months
    "monday", "tuesday", "wednesday", "thursday", "friday", "saturday",
    "sunday", "january", "february", "march", "april", "june", "july",
    "august", "september", "october", "november", "december",
    # Common given names (sentence-initial vocatives; never game entities)
    "jim", "john", "tom", "bob", "jack", "joe", "bill", "dan", "sam",
    "max", "ben", "ken", "tim", "ron", "don", "phil", "rick", "nick",
    "mark", "mike", "dave", "steve", "frank", "george", "henry", "harry",
    "peter", "paul", "mary", "jane", "ann", "amy", "sue", "beth", "kate",
    "lucy", "lily", "emma", "anna", "sarah", "mia", "zoe", "ella", "nora",
    "ivy", "ruby", "rose", "grace", "claire", "alice", "olivia", "sophia",
    "emily", "hannah", "molly", "holly", "sally", "nancy", "linda", "karen",
    "laura", "julie", "amanda", "jessica", "ashley", "heather", "melissa",
    "rebecca", "stephanie", "nicole", "jennifer", "michelle", "tiffany",
    "vanessa", "danielle", "erica", "lauren", "megan", "rachel", "samantha",
    "taylor", "victoria", "allison", "brooke", "chelsea", "jasmine",
    "morgan", "natasha", "shannon", "veronica",
    # 2026-12-07 q65 live audit (Y9jXmDNEnIU): ordinary slang, conjunctions,
    # gerunds, body/everyday/holiday nouns that appear capitalized at cue/sentence
    # starts or after '>>' speaker markers (explicitly excludes test-bound
    # contextual-ordinary words like colors/purple/hang/swords/pew/barrel/plow).
    "cuz", "cos", "unless", "whatever", "whenever", "wherever", "whoever",
    "whichever", "though", "although", "whereas", "whether", "instead",
    "except", "despite", "toward", "towards", "across", "through",
    "throughout", "behind", "beside", "between", "beyond", "inside",
    "outside", "above", "below", "beneath", "against", "among", "amongst",
    "onto", "into", "upon", "neither", "either", "both", "each", "such",
    "else", "none", "somewhere", "anywhere", "everywhere", "nowhere",
    "somehow", "anyhow", "anytime", "yup", "nah", "gonna", "wanna", "gotta",
    "kinda", "sorta", "lemme",
    "speaking", "airbrushing", "painting", "drawing", "looking", "going",
    "coming", "waiting", "trying", "playing", "watching", "getting",
    "making", "taking", "giving", "saying", "telling", "thinking", "feeling",
    "running", "walking", "moving", "using", "doing", "being", "having",
    "seeing", "hearing", "starting", "ending", "working", "fighting",
    "pulling", "saving", "showing", "holding", "keeping", "leaving",
    "bringing", "calling", "asking", "adding", "changing", "turning",
    "opening", "closing", "sitting", "standing", "jumping", "falling",
    "flying", "shooting", "hitting", "killing", "dying", "winning", "losing",
    "laughing", "crying", "screaming", "smiling", "reading", "writing",
    "cooking", "eating", "drinking", "sleeping", "waking", "driving",
    "talking", "listening", "checking", "testing", "fixing", "building",
    "creating", "missing", "hoping", "wishing", "wanting", "needing",
    "loving", "hating", "knowing", "guessing", "assuming",
    "literally", "totally", "completely", "especially", "eventually",
    "currently", "recently", "lately", "usually", "mostly", "barely",
    "hardly", "nearly", "simply", "purely", "truly", "fully", "directly",
    "fairly", "quite", "rather", "somewhat", "suddenly", "instantly",
    "immediately", "thankfully", "quickly", "slowly", "carefully",
    "quietly", "loudly",
    "eye", "eyes", "skin", "hair", "face", "ear", "ears", "nose", "mouth",
    "lips", "teeth", "neck", "arm", "arms", "leg", "legs", "foot", "feet",
    "finger", "fingers", "ankle", "ankles", "shoulder", "shoulders", "chest",
    "waist", "knee", "knees", "body", "mind", "brain", "bone", "bones",
    "tears", "laughter", "scream", "desk", "chair", "bed", "wall", "walls",
    "ceiling", "roof", "stairs", "mirror", "glass", "phone", "screen",
    "camera", "video", "videos", "clip", "clips", "stream", "streams",
    "chat", "comment", "comments", "channel", "episode", "season", "chapter",
    "trailer", "showcase", "gameplay", "animation", "animations", "rainbow",
    "perfume", "makeup", "book", "books", "clothes", "dress", "shoes",
    "boots", "hat", "coat", "jacket", "shirt", "pants", "skirt", "bag",
    "box", "card", "cards", "ring", "key", "keys", "gift", "gifts", "party",
    "holiday", "holidays", "christmas", "halloween", "thanksgiving",
    "easter", "birthday", "weekend", "weekday", "tonight", "afternoon",
    # 2026-12-08 q69 live audit (2f5faa5c0a99): sentence-initial ordinary English
    # words and standalone "discord" (Tacet Discord resolves via glossary first).
    "smash", "touches", "dirt", "blaze", "purged", "yet", "abandoned",
    "baby", "magnet", "private", "iron", "discord",
    # 2026-12-12 q70 live audit (4ea4c3269963): missing closed-class function
    # words and unambiguous ordinary sentence-initial words (lore terms such as
    # Order, Sanctuary, Bane, Arbiter, Master, Chaos intentionally excluded).
    "for", "with", "some", "while", "very", "from", "ever", "never", "often",
    "still", "which", "whom", "whose", "nor", "shall", "may", "given", "several",
    "less", "least", "hmph", "care", "surprise", "recreate", "tweak", "textures",
    "tune", "spending", "tingling", "upset", "honorable", "members", "curious",
    "convenience", "salutations", "rivers", "obsessed", "judging",
    "evening", "midnight", "noon", "spring", "summer", "autumn",
    # 2026-12-29 q83 live 4.0+ audit: ordinary everyday sentence-initial words
    # (zero lore/character overlap).
    "somebody", "based", "imagine", "clever", "caught", "greed",
    "clutch", "dealer", "fold", "raise", "scythe",
    # 2026-12-31 q86 live 4.1 audit: ordinary sentence-initial words
    # (zero glossary/lore overlap).
    "version", "according", "earlier", "later", "unlike",
    # 2027-01-02 q88 live 4.1 audit: ordinary sentence-initial words
    # (zero glossary/lore overlap).
    "following", "next", "subscribe", "alongside", "out",
    "moving", "keeping", "starting", "leading", "continuing", "packed",
})
_EN_COMMON_WORDS = frozenset(
    word.casefold() for word in _EN_STOPWORDS
) | _EN_COMMON_SINGLE_WORDS
_EN_COMMON_MULTIWORD_EXPRESSIONS = frozenset({
    "merry christmas", "happy christmas", "happy birthday",
    "happy new year", "happy halloween", "happy thanksgiving",
    "good morning", "good afternoon", "good evening", "good night",
    "thank you", "excuse me", "oh my god", "my god", "no way",
    "of course", "by the way", "for real", "hold on", "come on",
})
# Closed-class sentence-initial function words that sometimes precede a real
# capitalized entity ("Could Imperator ...", "For Cartethyia ..."). Stripping
# them from space-separated Title Case runs exposes the real entity underneath
# instead of emitting a glued multi-word false positive.
_EN_SENTENCE_START_RE = re.compile(r'(?:^|(?:[.!?。！？…:;—\-"“‘\(\[]|>>)\s*)$')
_EN_ORDINARY_DERIVATIONAL_RE = re.compile(
    r"(?:[a-z]{3,}ly"
    r"|[a-z]{3,}(?:ating|izing|ising|ifying|ated|ized|ised|ified|ected|icted|opted|ended|anded|ounded)"
    r"|[a-z]{2,}(?:ness|less|ful|able|ible|ous))$"
)


def _is_sentence_initial_ordinary_morphology(searchable: str, start: int, letters: str) -> bool:
    return bool(
        _EN_SENTENCE_START_RE.search(searchable[:start])
        and _EN_ORDINARY_DERIVATIONAL_RE.fullmatch(letters)
    )


_EN_LEADING_FUNCTION_WORDS = frozenset({
    "could", "would", "should", "might", "must", "will", "can", "may", "shall",
    "did", "do", "does", "is", "are", "was", "were", "have", "has", "had",
    "for", "with", "from", "into", "onto", "upon", "over", "under", "after",
    "before", "during", "since", "until", "while", "unless", "although", "though",
    "whether", "some", "every", "either", "neither", "very", "just", "only",
    "even", "still", "never", "ever", "often", "always", "also", "again",
    "almost", "already", "perhaps", "maybe", "given", "unlike",
    "following", "alongside", "out", "next",
})


def _normalise(value: str) -> str:
    return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", value))


def resolve_entity_candidates(
    source_text: str,
    official_terms: dict[str, str],
    *,
    source_language: str,
    minimum_similarity: float = 0.78,
    policy: str = 'legacy-title-case-v1',
) -> list[dict]:
    """Return review-only near-name mappings; never mutate source text."""
    if not isinstance(policy, str) or policy not in ('legacy-title-case-v1', 'contextual-ordinary-v1'):
        raise ValueError('Unknown entity discovery policy')
    if source_language == "en":
        discoveries = _resolve_english_candidates(source_text, official_terms)
        if policy == 'contextual-ordinary-v1':
            ordinary_patterns = (
                ('hang_on', r'\bHang\s+on\b'),
                ('swords_and_bows', r'\bSwords\s+and\s+bows\b'),
                ('colors_everywhere', r'\bColors\s+everywhere\b'),
                ('repeated_pew', r'\bPew\s*,\s*pew\s*,\s*pew\b'),
                ('purple_appearance', r'\bPurple\s+(?:eyes|hair)\b'),
                # Lowercase complements provide bounded action evidence;
                # title-cased names such as "Barrel Through Enemies" stay risky.
                # This excludes name evidence, not translation-quality risks.
                ('barrel_through', r'\b(?-i:[Bb]arrel\s+through\s+(?:enemies|obstacles))\b'),
                ('plow_through', r'\b(?-i:[Pp]low\s+through\s+(?:enemies|obstacles))\b'),
            )
            for entry in discoveries:
                if entry.get('classification') != 'possible_entity':
                    continue
                surface = entry['surface']
                for rule, pattern in ordinary_patterns:
                    matches = [m for m in re.finditer(pattern, source_text, re.I)
                               if re.search(r'(?<![A-Za-z])' + re.escape(surface) + r'(?![A-Za-z])', m.group(0), re.I)]
                    if not matches:
                        continue
                    # Identity cues anywhere around the name require verification.
                    identity = re.search(r'\b(?:named|called|name\s+is|introduced\s+as)\s+' + re.escape(surface)
                                         + r'\b', source_text, re.I)
                    occurrences = list(re.finditer(r'(?<![A-Za-z])' + re.escape(surface) + r'(?![A-Za-z])', source_text, re.I))
                    if identity or any(not any(m.start() <= occurrence.start() and occurrence.end() <= m.end()
                                               for m in matches) for occurrence in occurrences):
                        continue
                    entry.update(classification='ordinary_expression', risk=None,
                        evidence='ordinary_source_phrase:' + rule, source_span=matches[0].group(0),
                        requires_review=False, review_required=False, confidence=1.0)
                    break
            # A preceding stopword can make the legacy title-run filter drop
            # the whole phrase ("Please Hang"). Still expose exact exclusions.
            for rule, pattern in ordinary_patterns:
                for match in re.finditer(pattern, source_text, re.I):
                    span = match.group(0)
                    if any(entry.get('source_span') == span or entry.get('surface', '').casefold() in span.casefold()
                           for entry in discoveries):
                        continue
                    if re.search(r'\b(?:named|called|name\s+is|introduced\s+as)\s+$', source_text[:match.start()], re.I):
                        continue
                    discoveries.append({'surface': span.split()[0].rstrip(','),
                        'classification': 'ordinary_expression', 'source_span': span,
                        'evidence': 'ordinary_source_phrase:' + rule, 'confidence': 1.0,
                        'requires_review': False, 'review_required': False, 'auto_replace': False})
        return discoveries
    if source_language not in {"ja", "ko"}:
        return []
    compact = _normalise(source_text)
    candidates = []
    seen = set()
    for official_source, official_target in official_terms.items():
        term = _normalise(str(official_source))
        if len(term) < 3 or not official_target:
            continue
        if term in compact:
            continue
        minimum = max(2, len(term) - 1)
        maximum = min(len(compact), len(term) + 1)
        best_surface = ""
        best_score = 0.0
        for width in range(minimum, maximum + 1):
            for start in range(0, len(compact) - width + 1):
                surface = compact[start:start + width]
                score = SequenceMatcher(None, surface, term).ratio()
                if score > best_score:
                    best_surface, best_score = surface, score
        if best_score < minimum_similarity:
            continue
        key = (best_surface, term, str(official_target))
        if key in seen:
            continue
        seen.add(key)
        candidates.append({
            "surface": best_surface,
            "official_source": str(official_source),
            "official_target": str(official_target),
            "confidence": round(best_score, 3),
            "evidence": "task_source_near_match",
            "requires_review": True,
            "auto_replace": False,
        })
    return sorted(candidates, key=lambda item: (-item["confidence"], item["surface"]))


def _resolve_english_candidates(
    source_text: str, official_terms: dict[str, str],
) -> list[dict]:
    """Discover glossary-backed and conservative unknown English entities."""
    text = unicodedata.normalize("NFKC", source_text or "")
    searchable = _EN_URL.sub(lambda match: " " * len(match.group(0)), text)
    candidates: list[dict] = []
    occupied: list[tuple[int, int]] = []
    official_lower = {
        str(src).strip().casefold(): (str(src).strip(), str(tgt).strip())
        for src, tgt in official_terms.items()
        if len(str(src).strip()) >= 3 and str(tgt).strip()
    }

    # Sponsor/product copy is a strong task-local signal that a repeated
    # Title Case phrase is a brand, even when one token also exists as a
    # generic glossary term (for example Buff -> 增益 versus Buff Buff).
    # Protect the full phrase before exact glossary matching.  It remains
    # unverified and review-only; no global glossary entry is created.
    seen_contextual = set()
    for match in _EN_TITLE_RUN.finditer(searchable):
        surface = match.group(0)
        words = surface.replace("-", " ").split()
        repeated_phrase = (
            len(words) >= 2
            and len({word.casefold() for word in words}) == 1
        )
        context_before = searchable[max(0, match.start() - 48):match.start()]
        if not repeated_phrase or not _EN_CONTEXTUAL_ENTITY_CUE.search(context_before):
            continue
        occupied.append(match.span())
        key = surface.casefold()
        if key in seen_contextual:
            continue
        seen_contextual.add(key)
        candidates.append({
            "surface": surface,
            "official_source": "",
            "official_target": "",
            "canonical_entity": surface,
            "canonical_target": "",
            "authority": "source_context",
            "classification": "contextual_entity",
            "risk": "contextual_entity_unverified",
            "confidence": 0.8,
            "evidence": "sponsor_context_repeated_title_phrase",
            "requires_review": True,
            "review_required": True,
            "auto_replace": False,
        })

    # Glossary exact matches are evidence, not risks. Prefer longer terms so a
    # multi-word official name is not split into smaller discoveries.
    for official_source, official_target in sorted(
        official_terms.items(), key=lambda item: len(str(item[0])), reverse=True,
    ):
        source = str(official_source).strip()
        target = str(official_target).strip()
        if len(source) < 3 or not target:
            continue
        pattern = _english_term_pattern(source)
        for match in pattern.finditer(searchable):
            if any(match.start() < end and match.end() > start for start, end in occupied):
                continue
            occupied.append(match.span())
            candidates.append({
                "surface": match.group(0),
                "official_source": source,
                "official_target": target,
                "canonical_entity": source,
                "canonical_target": target,
                "authority": "glossary",
                "classification": "known_entity",
                "confidence": 1.0,
                "evidence": "glossary_exact",
                "requires_review": False,
                "review_required": False,
                "auto_replace": False,
            })

    seen_unknown = set()
    for match in _EN_TITLE_RUN.finditer(searchable):
        if any(match.start() < end and match.end() > start for start, end in occupied):
            continue
        surface = match.group(0)
        words = surface.replace("-", " ").split()
        if any(word.upper() in {"DPS", "HP", "BOSS"} for word in words):
            continue
        if any(word in _EN_STOPWORDS for word in words):
            continue
        # Negative contractions ("Won't", "Didn't", "Couldn't") split on the
        # apostrophe under \b, turning the stem ("Won", "Didn") into a bogus
        # unknown entity. Possessives ("Carlotta's") are not affected.
        tail = searchable[match.end():match.end() + 3]
        if (
            len(words) == 1
            and len(tail) >= 2
            and tail[0] in "'’"
            and tail[1].lower() == "t"
            and (len(tail) < 3 or not tail[2].isalpha())
        ):
            continue
        if "-" not in surface and len(words) > 1:
            trimmed = list(words)
            while len(trimmed) > 1 and trimmed[0].casefold() in _EN_LEADING_FUNCTION_WORDS:
                trimmed = trimmed[1:]
            if len(trimmed) != len(words):
                words = trimmed
                surface = " ".join(words)
                if any(word.upper() in {"DPS", "HP", "BOSS"} for word in words):
                    continue
                if any(word in _EN_STOPWORDS for word in words):
                    continue
        # Regular English plural of an exact verified glossary term (e.g.
        # "Sentinels" -> "Sentinel", "Tacet Discords" -> "Tacet Discord") is
        # known glossary evidence rather than an unknown entity.
        folded = surface.casefold()
        plural_match = None
        if folded.endswith("s") and len(folded) >= 5:
            plural_match = official_lower.get(folded[:-1])
            if plural_match is None and folded.endswith("es") and len(folded) >= 6:
                plural_match = official_lower.get(folded[:-2])
        if plural_match is not None:
            official_source, official_target = plural_match
            candidates.append({
                "surface": surface,
                "official_source": official_source,
                "official_target": official_target,
                "canonical_entity": official_source,
                "canonical_target": official_target,
                "authority": "glossary",
                "classification": "known_entity",
                "confidence": 1.0,
                "evidence": "glossary_plural",
                "requires_review": False,
                "review_required": False,
                "auto_replace": False,
            })
            continue
        # Article-dropped exact glossary match (e.g. "Shorekeeper" -> "The Shorekeeper",
        # "Black Shores" -> "The Black Shores", "Fractsidus" -> "The Fractsidus").
        article_match = official_lower.get("the " + folded) if len(folded) >= 5 else None
        if article_match is not None:
            official_source, official_target = article_match
            candidates.append({
                "surface": surface,
                "official_source": official_source,
                "official_target": official_target,
                "canonical_entity": official_source,
                "canonical_target": official_target,
                "authority": "glossary",
                "classification": "known_entity",
                "confidence": 1.0,
                "evidence": "glossary_article_optional",
                "requires_review": False,
                "review_required": False,
                "auto_replace": False,
            })
            continue
        # A single ordinary capitalized word is not entity evidence by itself.
        # ASR punctuation often capitalizes mid-sentence words too, so apply
        # the common-word filter at every position. Keep novel tokens — they
        # may be real entities or ASR variants (e.g. Rulah → Rupa 露帕).
        letters = re.sub(r"[^A-Za-z]", "", surface).lower()
        if len(words) == 1 and (
            letters in _EN_COMMON_WORDS
            or _is_sentence_initial_ordinary_morphology(searchable, match.start(), letters)
        ):
            continue
        if len(words) > 1 and " ".join(w.casefold() for w in words) in _EN_COMMON_MULTIWORD_EXPRESSIONS:
            continue
        key = surface.casefold()
        if key in seen_unknown:
            continue
        seen_unknown.add(key)
        candidates.append({
            "surface": surface,
            "official_source": "",
            "official_target": "",
            "canonical_entity": surface,
            "canonical_target": "",
            "authority": None,
            "classification": "possible_entity",
            "risk": "unknown_entity",
            "confidence": 0.5,
            "evidence": "english_title_case",
            "requires_review": True,
            "review_required": True,
            "auto_replace": False,
        })
    return sorted(
        candidates,
        key=lambda item: searchable.casefold().find(item["surface"].casefold()),
    )
