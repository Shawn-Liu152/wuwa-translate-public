"""Audited dual-source glossary slot reconciliation for EN, JA, and KO.

When primary and secondary transcripts agree on surrounding context words
but primary has an unknown non-glossary token where the aligned secondary
slot carries an exact proper-noun glossary entity (character, company,
location, faction, boss), recover ONLY that aligned slot in the canonical
source text while keeping both raw tracks and review conflict flags intact.
"""
from __future__ import annotations

import hashlib
import os
import re
import sqlite3
import unicodedata
from contextlib import closing
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from pathlib import Path
from typing import Callable, Iterable, Mapping

from pipeline.entity_resolution import _EN_COMMON_WORDS
from pipeline.source_change_audit import SourceChangeEvent, make_source_change_event

_ENTITY_CATEGORIES = frozenset({
    "character",
    "story_character",
    "character_alias",
    "external_character",
    "company",
    "location",
    "place",
    "faction",
    "faction_alias",
    "boss",
    "enemy",
    "entity",
    "element",
})

# Closed-class function words / sentence starters that must NEVER be replaced
# even when capitalized at cue start (e.g. "Over" != "Rover").
_EN_NON_REPLACEABLE_WORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "if", "so", "as", "at", "by", "for",
    "from", "in", "into", "of", "on", "onto", "out", "over", "to", "under",
    "up", "with", "within", "without", "about", "after", "before", "during",
    "since", "until", "while", "when", "where", "who", "whom", "whose", "which",
    "what", "why", "how", "that", "this", "these", "those", "there", "here",
    "he", "she", "it", "we", "they", "you", "me", "him", "her", "us", "them",
    "my", "your", "his", "its", "our", "their", "is", "are", "was", "were",
    "be", "been", "being", "am", "have", "has", "had", "do", "does", "did",
    "will", "would", "shall", "should", "can", "could", "may", "might", "must",
    "not", "no", "nor", "never", "yes", "all", "any", "both", "each", "every",
    "some", "few", "more", "most", "much", "many", "such", "own", "same",
    "other", "another", "just", "only", "also", "even", "still", "already",
    "very", "too", "quite", "rather", "really", "actually", "basically",
    "literally", "honestly", "probably", "maybe", "perhaps", "now", "then",
    "today", "tomorrow", "yesterday", "again", "once", "next", "first",
    "second", "third", "last", "finally", "following", "according", "alongside",
    "however", "therefore", "though", "although", "because", "unless", "whether",
    "one", "two", "three", "four", "five", "six", "seven", "eight", "nine", "ten",
    "january", "february", "march", "april", "june", "july", "august",
    "september", "october", "november", "december",
})

_STAGE_TAG_RE = re.compile(r"\[[^\]]*\]")
_EN_WORD_SPAN_RE = re.compile(r"(?<![A-Za-z0-9])([A-Za-z]+)(['’]s)?(?![A-Za-z0-9])")

_KO_PARTICLES_AFTER_STEM = (
    "이라고", "이라는", "이라면", "이랑", "에서는", "에서도", "에게는", "한테는",
    "이는", "이도", "이가", "이를", "이야", "이요", "으로", "에서", "에게", "한테",
    "처럼", "보다", "부터", "까지", "라고", "라는", "라면", "랑", "은", "는",
    "이", "가", "을", "를", "의", "에", "도", "만", "와", "과", "로",
)
_CJK_NEGATION_CHARS = ("안", "못", "않", "없", "아니", "말", "ない", "無い", "ません", "不", "没", "無")


@dataclass(frozen=True)
class _WordToken:
    base: str
    lower: str
    possessive: str
    start: int
    end: int


def _glossary_revision(data_dir: str) -> tuple:
    path = Path(data_dir) / "glossary.db"
    return tuple(
        hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None
        for p in (path, Path(str(path) + "-wal"))
    )


@lru_cache(maxsize=16)
def _load_entity_terms_cached(
    data_dir: str,
    source_language: str,
    revision: tuple,
) -> dict[str, str]:
    db_path = Path(data_dir) / "glossary.db"
    if not db_path.is_file():
        return {}
    uri = db_path.resolve().as_uri() + "?mode=ro"
    try:
        with closing(sqlite3.connect(uri, uri=True)) as conn:
            columns = {
                str(row[1]).casefold()
                for row in conn.execute("PRAGMA table_info(glossary)").fetchall()
            }
            if not {"source_term", "target_term", "source_language", "target_language"}.issubset(columns):
                return {}
            if "category" in columns:
                rows = conn.execute(
                    "SELECT source_term, target_term, category FROM glossary "
                    "WHERE source_language=? AND target_language='zh-CN'",
                    (source_language,),
                ).fetchall()
            else:
                rows = conn.execute(
                    "SELECT source_term, target_term, '' FROM glossary "
                    "WHERE source_language=? AND target_language='zh-CN'",
                    (source_language,),
                ).fetchall()
    except sqlite3.Error:
        return {}
    if revision != _glossary_revision(data_dir):
        raise ValueError("术语库快照在读取期间发生变化")
    terms: dict[str, str] = {}
    for source_term, target_term, category in rows:
        src = str(source_term or "").strip()
        tgt = str(target_term or "").strip()
        cat = str(category or "").strip().casefold()
        if not src or not tgt:
            continue
        if cat and cat not in _ENTITY_CATEGORIES:
            continue
        terms[src] = tgt
    return terms


def load_entity_glossary_terms(data_dir: str, source_language: str) -> dict[str, str]:
    """Load read-only proper-noun glossary terms for a source language."""
    root = os.path.abspath(data_dir)
    return _load_entity_terms_cached(root, source_language, _glossary_revision(root))


def _tokenize_en_with_spans(text: str) -> list[_WordToken]:
    """Tokenize English words while ignoring bracketed stage tags like [music]."""
    masked = _STAGE_TAG_RE.sub(lambda m: " " * len(m.group(0)), text or "")
    tokens: list[_WordToken] = []
    for match in _EN_WORD_SPAN_RE.finditer(masked):
        base = match.group(1)
        possessive = match.group(2) or ""
        tokens.append(_WordToken(
            base=base,
            lower=base.casefold(),
            possessive=possessive,
            start=match.start(),
            end=match.end(),
        ))
    return tokens


def _build_en_official_entity_map(
    entity_terms: Mapping[str, str],
) -> dict[str, str]:
    """Map casefolded single-word proper-noun glossary entities to official casing."""
    official: dict[str, str] = {}
    for term in entity_terms:
        cleaned = str(term or "").strip()
        if (
            len(cleaned) >= 4
            and cleaned.isalpha()
            and cleaned.casefold() not in _EN_COMMON_WORDS
        ):
            official[cleaned.casefold()] = cleaned
    return official


def _match_en_glossary_slots(
    p_tokens: list[_WordToken],
    s_tokens: list[_WordToken],
    *,
    official_entities: Mapping[str, str],
    all_glossary_lower: frozenset[str],
    require_both_flanks: bool = False,
) -> list[tuple[_WordToken, str]]:
    if len(p_tokens) < 3 or len(s_tokens) < 3:
        return []
    p_words = [tok.lower for tok in p_tokens]
    s_words = [tok.lower for tok in s_tokens]
    matcher = SequenceMatcher(None, p_words, s_words, autojunk=False)
    opcodes = matcher.get_opcodes()

    replacements: list[tuple[_WordToken, str]] = []
    for idx, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag != "replace":
            continue
        p_span = i2 - i1
        s_span = j2 - j1
        if p_span < 1 or s_span < 1:
            continue
        left_eq = 0
        if idx > 0 and opcodes[idx - 1][0] == "equal":
            left_eq = opcodes[idx - 1][2] - opcodes[idx - 1][1]
        right_eq = 0
        if idx + 1 < len(opcodes) and opcodes[idx + 1][0] == "equal":
            right_eq = opcodes[idx + 1][2] - opcodes[idx + 1][1]

        pairs: list[tuple[_WordToken, _WordToken]] = []
        if p_span == 1:
            if s_span == 1:
                anchored = (
                    (left_eq >= 1 and right_eq >= 1)
                    or (not require_both_flanks and i1 == 0 and right_eq >= 2)
                    or (not require_both_flanks and i2 == len(p_tokens) and left_eq >= 2)
                )
                if anchored:
                    pairs.append((p_tokens[i1], s_tokens[j1]))
            elif not require_both_flanks and i2 == len(p_tokens) and left_eq >= 2:
                pairs.append((p_tokens[i1], s_tokens[j1]))
            elif not require_both_flanks and i1 == 0 and right_eq >= 2:
                pairs.append((p_tokens[i1], s_tokens[j2 - 1]))
            elif (
                right_eq >= 2
                and i1 > 0
                and j2 - 2 >= j1
                and s_tokens[j2 - 2].lower == p_tokens[i1 - 1].lower
            ):
                # Greedy matcher aligned an earlier duplicate function word (e.g. "and")
                # far to the left; verify the token immediately preceding s_tokens[j2 - 1]
                # matches p_tokens[i1 - 1] so both flanks remain strictly anchored.
                pairs.append((p_tokens[i1], s_tokens[j2 - 1]))
        elif p_span == s_span and p_span <= 4:
            anchored = (
                (left_eq >= 1 and right_eq >= 1)
                or (not require_both_flanks and (left_eq >= 2 or right_eq >= 2))
            )
            if anchored:
                for offset in range(p_span):
                    pairs.append((p_tokens[i1 + offset], s_tokens[j1 + offset]))

        for p_tok, s_tok in pairs:
            if p_tok.lower == s_tok.lower:
                continue
            if p_tok.lower in all_glossary_lower or p_tok.lower in _EN_NON_REPLACEABLE_WORDS:
                continue
            canonical = official_entities.get(s_tok.lower)
            if not canonical:
                continue
            sim = SequenceMatcher(None, p_tok.lower, s_tok.lower).ratio()
            if p_tok.lower in _EN_COMMON_WORDS:
                if not (p_tok.base[0].isupper() and sim >= 0.45):
                    continue
            elif not (p_tok.base[0].isupper() or sim >= 0.45):
                continue
            if p_span > 1 and sim < 0.45:
                continue
            replacements.append((p_tok, canonical + p_tok.possessive))
    return replacements


def reconcile_en_dual_source_glossary(
    primary_text: str,
    secondary_text: str,
    *,
    entity_terms: Mapping[str, str],
    all_glossary_lower: frozenset[str],
    normalize_en_fn: Callable[[str], object] | None = None,
    neighbor_secondary_text: str = "",
) -> tuple[str, list[SourceChangeEvent]]:
    """Recover misheard English proper nouns in primary using aligned secondary glossary hits.

    Safety invariants:
    - Never modifies words already in glossary or closed-class function words.
    - Requires an exact single-word proper-noun/element glossary entity in normalized secondary.
    - Requires strict adjacent context word agreement (flanking anchors on both sides,
      or >= 2 adjacent anchor words at cue start/end).
    - Emits full SourceChangeEvent records; caller preserves original raw tracks and
      keeps the cue in human review.
    """
    if not primary_text or not (secondary_text or neighbor_secondary_text) or not entity_terms:
        return primary_text, []

    official_entities = _build_en_official_entity_map(entity_terms)
    if not official_entities:
        return primary_text, []

    def _norm_sec(raw: str) -> str:
        if not raw:
            return ""
        if normalize_en_fn is not None:
            try:
                normalized = normalize_en_fn(raw)
                return getattr(normalized, "text", raw) or raw
            except Exception:
                return raw
        return raw

    p_tokens = _tokenize_en_with_spans(primary_text)
    if len(p_tokens) < 3:
        return primary_text, []

    replacements: list[tuple[_WordToken, str]] = []
    if secondary_text:
        s_tokens = _tokenize_en_with_spans(_norm_sec(secondary_text))
        replacements = _match_en_glossary_slots(
            p_tokens, s_tokens,
            official_entities=official_entities,
            all_glossary_lower=all_glossary_lower,
            require_both_flanks=False,
        )
    if neighbor_secondary_text:
        tail_words = neighbor_secondary_text.split()[-12:]
        combined_sec = f"{' '.join(tail_words)} {secondary_text}".strip()
        s_comb_tokens = _tokenize_en_with_spans(_norm_sec(combined_sec))
        already_starts = {tok.start for tok, _ in replacements}
        for p_tok, repl in _match_en_glossary_slots(
            p_tokens, s_comb_tokens,
            official_entities=official_entities,
            all_glossary_lower=all_glossary_lower,
            require_both_flanks=True,
        ):
            if p_tok.start not in already_starts:
                replacements.append((p_tok, repl))
                already_starts.add(p_tok.start)
        replacements.sort(key=lambda item: item[0].start)

    if not replacements:
        return primary_text, []

    current = primary_text
    delta = 0
    events: list[SourceChangeEvent] = []
    for p_tok, replacement in replacements:
        start = p_tok.start + delta
        end = p_tok.end + delta
        event = make_source_change_event(
            current,
            start=start,
            end=end,
            replacement=replacement,
            rule="dual-source-glossary-slot",
            evidence="secondary_aligned_glossary",
            decision="applied",
            confidence="high",
        )
        events.append(event)
        current = current[:event.start] + event.replacement + current[event.end:]
        delta += len(event.replacement) - len(event.surface)
    return current, events


def _compact_with_map(text: str) -> tuple[str, list[int]]:
    """Strip whitespace/punctuation/stage tags while mapping each char back to text."""
    masked = _STAGE_TAG_RE.sub(lambda m: " " * len(m.group(0)), text or "")
    chars: list[str] = []
    positions: list[int] = []
    for idx, ch in enumerate(masked):
        norm = unicodedata.normalize("NFKC", ch)
        if norm and not norm.isspace() and re.match(r"[\w]", norm) and norm != "_":
            # Keep single-char mapping only when NFKC does not expand length.
            if len(norm) == 1:
                chars.append(norm)
                positions.append(idx)
            else:
                for sub in norm:
                    if re.match(r"[\w]", sub) and sub != "_":
                        chars.append(sub)
                        positions.append(idx)
    return "".join(chars), positions


def _strip_common_edges(left: str, right: str) -> tuple[str, str, int, int]:
    """Trim identical prefix/suffix inside a SequenceMatcher replace slice."""
    prefix = 0
    max_pref = min(len(left), len(right))
    while prefix < max_pref and left[prefix] == right[prefix]:
        prefix += 1
    suffix = 0
    max_suf = min(len(left) - prefix, len(right) - prefix)
    while suffix < max_suf and left[len(left) - 1 - suffix] == right[len(right) - 1 - suffix]:
        suffix += 1
    return (
        left[prefix:len(left) - suffix if suffix else len(left)],
        right[prefix:len(right) - suffix if suffix else len(right)],
        prefix,
        suffix,
    )


def reconcile_cjk_dual_source_glossary(
    chosen_text: str,
    alt_text: str,
    *,
    source_language: str,
    entity_terms: Iterable[str],
    all_known_terms: set[str],
    stopwords: set[str],
) -> tuple[str, list[str]]:
    """Recover misheard JA/KO proper nouns in chosen text from aligned alt glossary hits.

    Returns ``(updated_text, recovered_terms)``. Caller must keep
    ``source_conflict = True`` so every repaired cue remains human-reviewed.
    """
    if source_language not in {"ja", "ko"} or not chosen_text or not alt_text:
        return chosen_text, []

    min_len = 2 if source_language == "ko" else 3
    alt_compact, _ = _compact_with_map(alt_text)
    chosen_compact, chosen_map = _compact_with_map(chosen_text)
    if len(chosen_compact) < 6 or len(alt_compact) < 6:
        return chosen_text, []

    # Candidate entity terms present in alt_text but missing from chosen_text.
    candidate_terms = sorted(
        {
            unicodedata.normalize("NFKC", str(term).strip())
            for term in entity_terms
            if len(unicodedata.normalize("NFKC", str(term).strip())) >= min_len
        },
        key=len,
        reverse=True,
    )
    missing_in_chosen = [
        term for term in candidate_terms
        if term in alt_compact and term not in chosen_compact
    ]
    if not missing_in_chosen:
        return chosen_text, []

    matcher = SequenceMatcher(None, chosen_compact, alt_compact, autojunk=False)
    opcodes = matcher.get_opcodes()

    edits: list[tuple[int, int, str, str, str]] = []
    used_chosen_ranges: list[tuple[int, int]] = []
    for idx, (tag, i1, i2, j1, j2) in enumerate(opcodes):
        if tag != "replace":
            continue
        left_raw = chosen_compact[i1:i2]
        right_raw = alt_compact[j1:j2]
        left_core, right_core, trim_l, trim_r = _strip_common_edges(left_raw, right_raw)
        if not left_core or not right_core:
            continue

        left_eq = trim_l + (
            opcodes[idx - 1][2] - opcodes[idx - 1][1]
            if idx > 0 and opcodes[idx - 1][0] == "equal"
            else 0
        )
        right_eq = trim_r + (
            opcodes[idx + 1][2] - opcodes[idx + 1][1]
            if idx + 1 < len(opcodes) and opcodes[idx + 1][0] == "equal"
            else 0
        )
        c_i1, c_i2 = i1 + trim_l, i2 - trim_r
        c_j1, c_j2 = j1 + trim_l, j2 - trim_r

        # Match either an exact replace core (캐온 -> 케언) or an official term
        # that spans the replace core plus shared prefix/suffix inside adjacent
        # equal blocks (e.g. ネオユニ[ヴァー]ン -> ネオユニ[オ]ン).
        matched_term = None
        exp_l = exp_r = 0
        for term in missing_in_chosen:
            if right_core == term:
                matched_term = term
                exp_l = exp_r = 0
                break
            search_start = max(0, c_j1 - left_eq)
            search_end = min(len(alt_compact), c_j2 + right_eq)
            pos = alt_compact.find(term, search_start, search_end)
            while pos != -1:
                end_pos = pos + len(term)
                if pos <= c_j1 and c_j2 <= end_pos:
                    matched_term = term
                    exp_l = c_j1 - pos
                    exp_r = end_pos - c_j2
                    break
                pos = alt_compact.find(term, pos + 1, search_end)
            if matched_term is not None:
                break
        if matched_term is None:
            continue

        span_i1 = c_i1 - exp_l
        span_i2 = c_i2 + exp_r
        if span_i1 < 0 or span_i2 > len(chosen_compact) or span_i1 >= span_i2:
            continue
        if any(span_i1 < u2 and span_i2 > u1 for u1, u2 in used_chosen_ranges):
            continue
        left_span = chosen_compact[span_i1:span_i2]

        # Length & safety checks on the replaced unknown primary span.
        if (
            len(left_span) < min_len
            or abs(len(left_span) - len(matched_term)) > 2
            or left_span in all_known_terms
            or left_span in stopwords
            or any(ch.isdigit() for ch in left_span)
            or any(neg in left_span for neg in _CJK_NEGATION_CHARS)
        ):
            continue

        outer_left_eq = left_eq - exp_l
        outer_right_eq = right_eq - exp_r
        at_start = span_i1 == 0
        at_end = span_i2 == len(chosen_compact)
        anchored = (
            (outer_left_eq >= 2 and outer_right_eq >= 2)
            or (outer_left_eq >= 4 and outer_right_eq >= 1)
            or (outer_left_eq >= 1 and outer_right_eq >= 4)
            or (at_start and outer_right_eq >= 4)
            or (at_end and outer_left_eq >= 4)
        )
        if not anchored:
            continue

        c_start_idx = span_i1
        c_end_idx = span_i2 - 1
        if c_start_idx < 0 or c_end_idx >= len(chosen_map) or c_start_idx > c_end_idx:
            continue
        orig_start = chosen_map[c_start_idx]
        orig_end = chosen_map[c_end_idx] + 1
        # Refuse if span crosses whitespace/newlines unexpectedly (corrupted alignment).
        if "\n" in chosen_text[orig_start:orig_end]:
            continue
        used_chosen_ranges.append((span_i1, span_i2))
        edits.append((orig_start, orig_end, left_span, matched_term, chosen_text[orig_start:orig_end]))

    if not edits:
        return chosen_text, []

    updated = chosen_text
    recovered: list[str] = []
    # Apply from right to left to preserve indices.
    stem_map: dict[str, str] = {}
    for orig_start, orig_end, left_core, term, _surface in sorted(edits, reverse=True):
        updated = updated[:orig_start] + term + updated[orig_end:]
        if term not in recovered:
            recovered.append(term)
        stem_map[left_core] = term

    # Within the SAME cue only, propagate an already-verified unknown KO stem
    # (e.g. 캐온이는 aligned -> 캐온이도 / 캐온은 in the same utterance) when
    # followed by a standard Korean particle or word boundary.
    if source_language == "ko":
        particles_re = "|".join(re.escape(p) for p in _KO_PARTICLES_AFTER_STEM)
        for bad_stem, term in stem_map.items():
            if len(bad_stem) < 2 or not re.fullmatch(r"[\uac00-\ud7af]{2,}", bad_stem):
                continue
            pattern = re.compile(
                rf"(?<![\uac00-\ud7af]){re.escape(bad_stem)}(?=(?:{particles_re})(?![\uac00-\ud7af])|(?![\uac00-\ud7af]))"
            )
            updated = pattern.sub(term, updated)

    return updated, recovered
