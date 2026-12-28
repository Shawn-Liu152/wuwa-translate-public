"""Deterministic recovery of canonical English glossary entities from ASR text."""
from __future__ import annotations

import hashlib
import json
import os
import re
import sqlite3
import threading
from contextlib import closing
from contextvars import ContextVar
from pathlib import Path
from dataclasses import dataclass
from difflib import SequenceMatcher
from functools import lru_cache
from typing import Callable, Mapping

from pipeline.source_change_audit import SourceChangeEvent, make_source_change_event

_ALNUM_PART_RE = re.compile(r"[A-Za-z0-9]+")
_ALPHA_WORD_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]+(?![A-Za-z])")
_SINGLE_SIM_RE = re.compile(r"(?<![A-Za-z])[A-Za-z]{5,}(?![A-Za-z])")
_LEGACY_PAIR_RE = re.compile(r"(?<![A-Za-z'’])[A-Za-z]+[ -][A-Za-z]+(?![A-Za-z])")
_OVERLAP_PAIR_RE = re.compile(
    r"(?<![A-Za-z])(?=([A-Za-z]+[ -][A-Za-z]+)(?![A-Za-z]))"
)
_ALPHA_SEQ_RE = re.compile(r"[A-Za-z]+")
_NON_ALPHA_RE = re.compile(r"[^A-Za-z]")

_DERIVED_SUFFIXES = frozenset({"s", "es", "ed", "ing", "er", "ers", "ly", "ry"})
_ATTACHED_PREFIXES = frozenset({"a", "an", "i", "my", "we", "he", "it", "to", "no"})
_FUNCTION_WORDS = frozenset({
    "a", "an", "the", "and", "or", "but", "is", "are", "was", "were",
    "of", "to", "for", "with", "in", "on", "at", "by", "it", "he",
    "she", "they", "this", "that", "met", "did", "has", "have", "had",
    "not", "his", "her", "my", "your", "our", "their", "then", "than",
    # Pronouns, auxiliaries and greetings must survive fuzzy name recovery.
    # Actual audit failures: we can -> Weapon, you do -> Youhu,
    # can see -> Cleanse, go over -> Rover, so hard -> Sword.
    "we", "you", "me", "us", "be", "been", "being", "can", "could",
    "will", "would", "shall", "should", "may", "might", "must",
    "do", "does", "don", "didn", "let", "go", "so", "hi", "hello",
    "now", "if", "as", "up", "out", "off", "no", "yes",
})


@dataclass(frozen=True)
class EntityCandidate:
    surface: str
    canonical: str
    confidence: str
    reason: str


@dataclass(frozen=True)
class NormalizedResult:
    text: str
    canonical: tuple[str, ...]
    confidence: str
    reason: str
    candidates: tuple[EntityCandidate, ...] = ()
    events: tuple[SourceChangeEvent, ...] = ()


def _sub_entities(
    text: str, pattern: re.Pattern[str],
    resolve: Callable[[re.Match[str]], EntityCandidate | None],
    events: list[SourceChangeEvent], *, evidence: str,
) -> tuple[str, list[EntityCandidate]]:
    """Apply each occurrence individually so duplicate names have exact offsets."""
    current, delta = text, 0
    accepted = []
    for match in pattern.finditer(text):
        candidate = resolve(match)
        if candidate is None:
            continue
        decision = "rejected" if candidate.confidence == "low" else "applied"
        if decision == "applied":
            accepted.append(candidate)
            if candidate.surface == candidate.canonical:
                continue
        event = make_source_change_event(
            current, start=match.start() + delta, end=match.end() + delta,
            replacement=candidate.canonical, rule=candidate.reason,
            evidence=evidence, decision=decision, confidence=candidate.confidence,
        )
        events.append(event)
        if decision == "applied":
            current = current[:event.start] + event.replacement + current[event.end:]
            delta += len(event.replacement) - len(event.surface)
    return current, accepted


def _derived_english_form(surface: str, canonical: str) -> bool:
    """A productive English suffix is grammar evidence, not an ASR affix."""
    lowered, official = surface.casefold(), canonical.casefold()
    return (
        lowered.startswith(official)
        and lowered[len(official):] in _DERIVED_SUFFIXES
    )


def _attached_grammar_form(surface: str, canonical: str) -> bool:
    lowered, official = surface.casefold(), canonical.casefold()
    prefix = lowered[:-len(official)] if lowered.endswith(official) else ""
    return prefix in _ATTACHED_PREFIXES


_DEFAULT_DATA_DIR = os.path.abspath(
    os.path.join(
        os.path.dirname(os.path.dirname(os.path.dirname(os.path.abspath(__file__)))),
        "data",
    )
)


def _default_data_dir() -> str:
    return _DEFAULT_DATA_DIR


def _glossary_revision(data_dir: str):
    path = Path(data_dir) / "glossary.db"
    return tuple(hashlib.sha256(p.read_bytes()).digest() if p.is_file() else None
                 for p in (path, Path(str(path) + "-wal")))


@lru_cache(maxsize=8)
def _load_en_glossary(data_dir: str, revision: tuple) -> dict[str, str]:
    # The cache key covers the database and any committed WAL pages.
    db_path = Path(data_dir) / "glossary.db"
    if not db_path.is_file():
        return {}
    uri = db_path.resolve().as_uri() + "?mode=ro"
    with closing(sqlite3.connect(uri, uri=True)) as conn:
        rows = conn.execute(
            "SELECT source_term, target_term FROM glossary "
            "WHERE source_language='en' AND target_language='zh-CN'"
        ).fetchall()
    if revision != _glossary_revision(data_dir):
        raise ValueError("术语库快照在读取期间发生变化")
    return {str(source): str(target) for source, target in rows if source and target}


@lru_cache(maxsize=8)
def _parse_en_corrections(raw: bytes) -> dict[str, str]:
    payload = json.loads(raw.decode("utf-8-sig"))
    return {str(k): str(v) for k, v in payload.items() if k and v}


def _load_en_corrections(data_dir: str) -> dict[str, str]:
    path = Path(data_dir) / "asr_corrections_en.json"
    return _parse_en_corrections(path.read_bytes() if path.is_file() else b"{}")


_ACTIVE_SNAPSHOT = ContextVar("en_entity_snapshot", default=None)


def snapshot_normalizer(data_dir: str):
    """Keep the one-argument normalizer and isolate concurrent job snapshots."""
    root = os.path.abspath(data_dir)
    terms = _load_en_glossary(root, _glossary_revision(root))
    snapshot = (terms, _load_en_corrections(root))

    def normalize(text: str):
        token = _ACTIVE_SNAPSHOT.set(snapshot)
        try:
            return normalize_en_entities(text)
        finally:
            _ACTIVE_SNAPSHOT.reset(token)

    return normalize


@lru_cache(maxsize=4096)
def _entity_pattern(canonical: str) -> re.Pattern[str]:
    parts = _ALNUM_PART_RE.findall(canonical)
    body = r"[^A-Za-z0-9]+".join(re.escape(part) for part in parts)
    return re.compile(rf"(?<![A-Za-z0-9]){body}(?![A-Za-z0-9])", re.IGNORECASE)


def _normalized_punctuation(value: str) -> str:
    return "".join(_ALNUM_PART_RE.findall(value)).lower()


def _alnum_bitmask(value: str) -> int:
    """36-bit character presence mask for ASCII [a-z0-9]; -1 if non-ASCII."""
    mask = 0
    for ch in value:
        code = ord(ch)
        if 97 <= code <= 122:
            mask |= 1 << (code - 97)
        elif 48 <= code <= 57:
            mask |= 1 << (26 + code - 48)
        else:
            return -1
    return mask


def _edit_distance(left: str, right: str) -> int:
    previous = list(range(len(right) + 1))
    for left_index, left_char in enumerate(left, 1):
        current = [left_index]
        for right_index, right_char in enumerate(right, 1):
            current.append(min(
                current[-1] + 1,
                previous[right_index] + 1,
                previous[right_index - 1] + (left_char != right_char),
            ))
        previous = current
    return previous[-1]


def _myers_peq(pattern: str) -> tuple[int, int, int, dict[str, int]]:
    """Precompute Myers (1999) bit-parallel character masks for *pattern*."""
    m = len(pattern)
    all_ones = (1 << m) - 1
    high_bit = 1 << (m - 1) if m else 0
    peq: dict[str, int] = {}
    bit = 1
    for ch in pattern:
        peq[ch] = peq.get(ch, 0) | bit
        bit <<= 1
    return m, all_ones, high_bit, peq


def _myers_distance(
    text: str, m: int, all_ones: int, high_bit: int, peq: dict[str, int],
) -> int:
    """Exact Levenshtein distance via Myers bit-parallel DP in O(len(text))."""
    if not m:
        return len(text)
    pv = all_ones
    mv = 0
    score = m
    peq_get = peq.get
    for ch in text:
        eq = peq_get(ch, 0)
        xv = eq | mv
        xh = ((((eq & pv) + pv) ^ pv) | eq) & all_ones
        ph = (mv | ~(xh | pv)) & all_ones
        mh = pv & xh
        if ph & high_bit:
            score += 1
        elif mh & high_bit:
            score -= 1
        ph = ((ph << 1) | 1) & all_ones
        mh = (mh << 1) & all_ones
        pv = (mh | ~(xv | ph)) & all_ones
        mv = ph & xv
    return score


class _GlossaryIndex:
    """Precomputed read-only index for zero-drift fast entity normalization."""

    __slots__ = (
        "aliases",
        "alias_pattern",
        "sorted_forms",
        "forms_by_first_part",
        "single_word_by_official",
        "missing_initial_map",
        "canonical_words",
        "has_canonical_names",
        "single_by_len",
        "multi_by_len",
        "rank_single",
        "rank_multi",
    )

    def __init__(
        self,
        glossary_keys: tuple[str, ...],
        corrections_items: tuple[tuple[str, str], ...],
    ) -> None:
        canonical_by_lower = {term.lower(): term for term in glossary_keys}
        aliases = {
            surface.lower(): canonical_by_lower[corrected.lower()]
            for surface, corrected in corrections_items
            if corrected.lower() in canonical_by_lower
        }
        self.aliases = aliases
        if aliases:
            body = "|".join(
                re.escape(surface)
                for surface in sorted(aliases, key=len, reverse=True)
            )
            self.alias_pattern: re.Pattern[str] | None = re.compile(
                rf"(?<![A-Za-z0-9])(?:{body})(?![A-Za-z0-9])",
                re.IGNORECASE,
            )
        else:
            self.alias_pattern = None

        sorted_forms: list[
            tuple[str, str, str, tuple[str, ...], re.Pattern[str]]
        ] = []
        forms_by_first_part: dict[str, list[int]] = {}
        for canonical in sorted(glossary_keys, key=len, reverse=True):
            parts = _ALNUM_PART_RE.findall(canonical)
            if not parts:
                continue
            parts_lower = tuple(part.lower() for part in parts)
            idx = len(sorted_forms)
            sorted_forms.append((
                canonical,
                canonical.lower(),
                "".join(parts_lower),
                parts_lower,
                _entity_pattern(canonical),
            ))
            forms_by_first_part.setdefault(parts_lower[0], []).append(idx)
        self.sorted_forms = tuple(sorted_forms)
        self.forms_by_first_part = forms_by_first_part

        single_word_by_official: dict[str, list[str]] = {}
        missing_initial_map: dict[str, list[str]] = {}
        single_by_len: dict[
            int, list[tuple[str, str, int, int, int, int, dict[str, int]]]
        ] = {}
        multi_by_len: dict[
            int, list[tuple[str, str, int, int, int, int, dict[str, int]]]
        ] = {}
        canonical_words: set[str] = set()
        has_canonical_names = False

        for term in glossary_keys:
            if term.isalpha():
                canonical_words.add(term.casefold())
                if len(term) >= 5 and term[:1].isupper():
                    has_canonical_names = True
                    official = term.lower()
                    single_word_by_official.setdefault(official, []).append(term)
                    if len(official) >= 6:
                        missing_initial_map.setdefault(official[1:], []).append(term)
                    sm, sall, shigh, speq = _myers_peq(official)
                    single_by_len.setdefault(len(official), []).append(
                        (term, official, _alnum_bitmask(official), sm, sall, shigh, speq)
                    )
                    norm_official = _normalized_punctuation(term)
                    if norm_official == official:
                        nm, nall, nhigh, npeq = sm, sall, shigh, speq
                    else:
                        nm, nall, nhigh, npeq = _myers_peq(norm_official)
                    multi_by_len.setdefault(len(norm_official), []).append(
                        (term, norm_official, _alnum_bitmask(norm_official), nm, nall, nhigh, npeq)
                    )

        self.single_word_by_official = single_word_by_official
        self.missing_initial_map = missing_initial_map
        self.canonical_words = frozenset(canonical_words)
        self.has_canonical_names = has_canonical_names
        self.single_by_len = {k: tuple(v) for k, v in single_by_len.items()}
        self.multi_by_len = {k: tuple(v) for k, v in multi_by_len.items()}

        single_buckets = self.single_by_len
        multi_buckets = self.multi_by_len

        @lru_cache(maxsize=4096)
        def _rank_single(lowered: str) -> tuple[tuple[float, int, str], ...]:
            qlen = len(lowered)
            qmask = _alnum_bitmask(lowered)
            ranked: list[tuple[float, int, str]] = []
            for bucket_len in range(max(5, qlen - 2), qlen + 3):
                bucket = single_buckets.get(bucket_len)
                if not bucket:
                    continue
                for canonical, official, omask, om, oall, ohigh, opeq in bucket:
                    if lowered == official:
                        continue
                    if qmask >= 0 and omask >= 0:
                        if (
                            (qmask & ~omask).bit_count() > 2
                            or (omask & ~qmask).bit_count() > 2
                        ):
                            continue
                    distance = _myers_distance(lowered, om, oall, ohigh, opeq)
                    if distance > 2:
                        continue
                    ratio = SequenceMatcher(None, lowered, official).ratio()
                    if ratio >= 0.82:
                        ranked.append((ratio, -distance, canonical))
            ranked.sort(reverse=True)
            return tuple(ranked)

        @lru_cache(maxsize=4096)
        def _rank_multi(normalized: str) -> tuple[tuple[float, int, str], ...]:
            qlen = len(normalized)
            qmask = _alnum_bitmask(normalized)
            ranked: list[tuple[float, int, str]] = []
            for bucket_len in range(max(1, qlen - 2), qlen + 3):
                bucket = multi_buckets.get(bucket_len)
                if not bucket:
                    continue
                for canonical, official, omask, om, oall, ohigh, opeq in bucket:
                    if qmask >= 0 and omask >= 0:
                        if (
                            (qmask & ~omask).bit_count() > 3
                            or (omask & ~qmask).bit_count() > 3
                        ):
                            continue
                    distance = _myers_distance(normalized, om, oall, ohigh, opeq)
                    if distance > 3:
                        continue
                    ratio = SequenceMatcher(None, normalized, official).ratio()
                    if ratio >= 0.72 or distance <= 2:
                        ranked.append((ratio, -distance, canonical))
            ranked.sort(reverse=True)
            return tuple(ranked)

        self.rank_single = _rank_single
        self.rank_multi = _rank_multi


_DEFAULT_INDEX_LOCK = threading.Lock()
_DEFAULT_INDEX_CACHE: dict[
    tuple[int, int], tuple[Mapping[str, str], Mapping[str, str], _GlossaryIndex]
] = {}


@lru_cache(maxsize=64)
def _build_custom_index(
    glossary_keys: tuple[str, ...],
    corrections_items: tuple[tuple[str, str], ...],
) -> _GlossaryIndex:
    return _GlossaryIndex(glossary_keys, corrections_items)


def _get_default_index(
    terms: Mapping[str, str], corrections: Mapping[str, str],
) -> _GlossaryIndex:
    cache_key = (id(terms), id(corrections))
    with _DEFAULT_INDEX_LOCK:
        entry = _DEFAULT_INDEX_CACHE.get(cache_key)
        if entry is not None and entry[0] is terms and entry[1] is corrections:
            return entry[2]
    index = _GlossaryIndex(tuple(terms.keys()), tuple(corrections.items()))
    with _DEFAULT_INDEX_LOCK:
        if len(_DEFAULT_INDEX_CACHE) >= 16:
            _DEFAULT_INDEX_CACHE.clear()
        _DEFAULT_INDEX_CACHE[cache_key] = (terms, corrections, index)
    return index


def _replace_evidence_aliases(
    text: str, glossary: Mapping[str, str], corrections: Mapping[str, str],
    events: list[SourceChangeEvent],
    *, _index: _GlossaryIndex | None = None,
) -> tuple[str, list[EntityCandidate]]:
    if _index is not None:
        aliases = _index.aliases
        pattern = _index.alias_pattern
        if not aliases or pattern is None:
            return text, []
    else:
        canonical_by_lower = {term.lower(): term for term in glossary}
        aliases = {
            surface.lower(): canonical_by_lower[corrected.lower()]
            for surface, corrected in corrections.items()
            if corrected.lower() in canonical_by_lower
        }
        if not aliases:
            return text, []
        body = "|".join(
            re.escape(surface) for surface in sorted(aliases, key=len, reverse=True)
        )
        pattern = re.compile(
            rf"(?<![A-Za-z0-9])(?:{body})(?![A-Za-z0-9])", re.IGNORECASE,
        )

    def replace(match: re.Match[str]) -> EntityCandidate:
        canonical = aliases[match.group(0).lower()]
        return EntityCandidate(
            match.group(0), canonical, "high", "evidence-alias",
        )

    return _sub_entities(text, pattern, replace, events,
                         evidence="configured-alias-and-canonical-glossary")


def _replace_glossary_forms(
    text: str, glossary: Mapping[str, str],
    events: list[SourceChangeEvent],
    *, _index: _GlossaryIndex | None = None,
) -> tuple[str, list[EntityCandidate]]:
    matches: list[EntityCandidate] = []
    if _index is None:
        _index = _build_custom_index(tuple(glossary.keys()), ())
    text_tokens = set(_ALNUM_PART_RE.findall(text.lower()))
    if not text_tokens:
        return text, matches
    candidate_indices: list[int] = []
    forms = _index.sorted_forms
    by_first = _index.forms_by_first_part
    for token in text_tokens:
        indices = by_first.get(token)
        if not indices:
            continue
        for idx in indices:
            parts_lower = forms[idx][3]
            if len(parts_lower) == 1 or all(part in text_tokens for part in parts_lower):
                candidate_indices.append(idx)
    if not candidate_indices:
        return text, matches
    candidate_indices.sort()
    for idx in candidate_indices:
        canonical, canonical_lower, canonical_norm, _parts_lower, pattern = forms[idx]

        def replace(
            match: re.Match[str],
            _canonical: str = canonical,
            _canonical_lower: str = canonical_lower,
            _canonical_norm: str = canonical_norm,
        ) -> EntityCandidate | None:
            surface = match.group(0)
            if surface == _canonical:
                reason = "exact"
            elif surface.lower() == _canonical_lower:
                reason = "case-normalized"
            elif _normalized_punctuation(surface) == _canonical_norm:
                reason = "punctuation-normalized"
            else:
                return None
            return EntityCandidate(surface, _canonical, "high", reason)

        text, accepted = _sub_entities(text, pattern, replace, events,
                                      evidence="canonical-glossary-form")
        matches.extend(accepted)
    return text, matches


def _strip_attached_forms(
    text: str, glossary: Mapping[str, str],
    events: list[SourceChangeEvent],
    *, _index: _GlossaryIndex | None = None,
) -> tuple[str, list[EntityCandidate]]:
    if _index is None:
        _index = _build_custom_index(tuple(glossary.keys()), ())
    by_official = _index.single_word_by_official
    missing_initial_map = _index.missing_initial_map
    if not by_official:
        return text, []

    def replace(match: re.Match[str]) -> EntityCandidate | None:
        surface = match.group(0)
        lowered = surface.lower()
        length = len(lowered)
        matched: set[str] = set()
        # missing_initial 恢复（如 ingran→Jingran）只对较长 surface
        # 生效：4 字符以内的普通英文词（over/no/ever/very 等）极易
        # 满足 "lowered == official[1:]"（如 over == rover[1:]），
        # 误判会把普通词污染成角色名（2026-08-10 "full over"→"full
        # Rover" 实证）。surface >= 5 才可能丢首字母。
        if length >= 5:
            missing_hits = missing_initial_map.get(lowered)
            if missing_hits:
                matched.update(missing_hits)
        if length >= 6 and (
            surface[:1].isupper() or any(char.isupper() for char in surface[1:])
        ):
            for suffix_len in (1, 2, 3):
                if length - suffix_len >= 5:
                    hits = by_official.get(lowered[:-suffix_len])
                    if hits:
                        matched.update(hits)
            for prefix_len in (1, 2):
                if length - prefix_len >= 5:
                    hits = by_official.get(lowered[prefix_len:])
                    if hits:
                        matched.update(hits)
        if len(matched) != 1:
            return None
        canonical = next(iter(matched))
        if _derived_english_form(surface, canonical):
            return EntityCandidate(surface, canonical, "low", "english-suffix-protected")
        if _attached_grammar_form(surface, canonical):
            return EntityCandidate(surface, canonical, "low", "attached-grammar-protected")
        return EntityCandidate(
            surface, canonical, "high", "unique-affix-stripping",
        )

    return _sub_entities(text, _ALPHA_WORD_RE,
                         replace, events, evidence="unique-canonical-affix-heuristic")


def _similarity_candidates(
    text: str, glossary: Mapping[str, str], events: list[SourceChangeEvent],
    *, _index: _GlossaryIndex | None = None,
) -> list[EntityCandidate]:
    """相似度候选：支持 ASR 听写变体与官方形式的规范化串比较。

    2026-08-10 实证：`jin Gran` / `jin geon` / `jing ran` 是 Jingran 的
    常见 ASR 变体，`Froolova` 是 Phrolova 的变体。旧实现只枚举单个
    ≥5 字母 token 并与单词 canonical 比较，分词数变化的变体永远不参与
    比较 → 无法 canonicalize → LLM 自由音译出"金格兰"等假角色。

    新实现：对整个候选 surface（允许 1-3 个 token 的英文短语）与所有
    canonical 名做去空白/标点后的编辑距离 + 相似度比较，仅唯一且
    高置信（distance ≤ 2 或 ratio ≥ 0.82）的候选才返回。
    """
    candidates: list[EntityCandidate] = []
    if _index is None:
        _index = _build_custom_index(tuple(glossary.keys()), ())
    if not _index.has_canonical_names:
        return candidates
    canonical_words = _index.canonical_words
    rank_single = _index.rank_single
    rank_multi = _index.rank_multi

    # 单 token surface（原逻辑）：保持严格阈值——单 token 普通英文词
    # （met/and/here）极易与 canonical 短距离匹配，宽松会误伤。
    def reject(match: re.Match[str], canonical: str, rule: str):
        start, end = match.span(1) if match.lastindex else match.span()
        events.append(make_source_change_event(
            text, start=start, end=end, replacement=canonical,
            rule=rule, evidence="similarity-is-not-source-evidence",
            decision="rejected", confidence="low",
        ))

    for match in _SINGLE_SIM_RE.finditer(text):
        surface = match.group(0)
        if not surface[:1].isupper():
            continue
        ranked = rank_single(surface.lower())
        if not ranked:
            continue
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.08:
            reject(match, ranked[0][2], "ambiguous-similarity-protected")
            continue
        if _derived_english_form(surface, ranked[0][2]):
            reject(match, ranked[0][2], "english-suffix-protected")
            continue
        if _attached_grammar_form(surface, ranked[0][2]):
            reject(match, ranked[0][2], "attached-grammar-protected")
            continue
        candidates.append(EntityCandidate(
            surface, ranked[0][2], "medium", "token-similarity-advisory",
        ))
    # 多 token surface（如 "jin Gran" / "Qing Xiao" / "jing ran"）：
    # 恰好 2 个 token（正则 `{1}` 只允许一个分隔符），去空白 + 标点后
    # 与 canonical 名比较，允许分词数变化。不要求首字母大写——ASR
    # 变体常小写（jin Gran 的首 token 就是小写），由编辑距离门槛过滤。
    # 已含完整 canonical 的片段没有分词恢复的必要；覆盖整段会吞掉
    # 相邻语法词（如 "If Jinhsi" → "Jinhsi"）。按实体边界保护，
    # 不依赖穷举所有可能的条件词、否定词或动词。
    legacy_pair_starts = {
        match.start() for match in _LEGACY_PAIR_RE.finditer(text)
    }
    for match in _OVERLAP_PAIR_RE.finditer(text):
        surface = match.group(1)
        tokens = _ALPHA_SEQ_RE.findall(surface)
        if any(token.casefold() in canonical_words for token in tokens):
            continue
        # Apostrophes split contractions into one-letter fragments (``'s``
        # / ``I``), which made ordinary grammar such as ``what's going`` and
        # ``I can`` look edit-close to Suoming/Jiyan.  Real multi-token ASR
        # names in this path (jin Gran, Qing Xiao) have no one-letter token.
        protected_reason = ""
        if match.start() and text[match.start() - 1] in "'’":
            protected_reason = "contraction-tail-protected"
        elif any(len(_NON_ALPHA_RE.sub("", token)) < 2 for token in tokens):
            protected_reason = "one-letter-grammar-protected"
        # 任一分词是功能词 → 这不是 ASR 人名变体
        if any(token.casefold() in _FUNCTION_WORDS for token in tokens):
            protected_reason = protected_reason or "function-word-protected"
        normalized = _normalized_punctuation(surface)
        if len(normalized) < 4:
            continue
        ranked = rank_multi(normalized)
        if not ranked:
            continue
        if len(ranked) > 1 and ranked[0][0] - ranked[1][0] < 0.08:
            reject(match, ranked[0][2], "ambiguous-similarity-protected")
            continue
        if protected_reason:
            reject(match, ranked[0][2], protected_reason)
            continue
        if (match.start() not in legacy_pair_starts
                and normalized != _normalized_punctuation(ranked[0][2])):
            # Newly visible overlapping pairs may recover exact split spelling,
            # but must not expand the legacy fuzzy replacement surface.
            reject(match, ranked[0][2], "overlapping-fuzzy-span-protected")
            continue
        candidates.append(EntityCandidate(
            surface, ranked[0][2], "medium", "token-similarity-advisory",
        ))
    return candidates


def _apply_similarity_candidates(
    text: str, candidates: list[EntityCandidate],
    events: list[SourceChangeEvent],
) -> tuple[str, list[EntityCandidate]]:
    """Apply exact split spelling; retain edit-distance guesses as suggestions.

    Uniqueness and high similarity cannot establish a spoken entity. A proposed
    spelling with different letters requires configured alias evidence upstream.
    """
    applied: list[EntityCandidate] = []
    # 按 surface 分组，只处理唯一候选
    by_surface: dict[str, EntityCandidate] = {}
    for candidate in candidates:
        surface = candidate.surface
        lowered = surface.lower()
        if (
            lowered in by_surface
            and by_surface[lowered].canonical != candidate.canonical
        ):
            # 同一 surface 有两个不同 canonical → 歧义，撤销
            by_surface[lowered] = EntityCandidate(
                surface, "", "low", "ambiguous",
            )
        else:
            by_surface[lowered] = candidate

    result = text
    for surface, candidate in by_surface.items():
        if not candidate.canonical or candidate.confidence == "low":
            continue
        # This path owns advisory candidates, whose authority is checked below.
        if candidate.reason != "token-similarity-advisory":
            continue
        pattern = re.compile(
            rf"(?<![A-Za-z'’]){re.escape(candidate.surface)}(?![A-Za-z])",
            re.IGNORECASE,
        )
        if not pattern.search(result):
            continue
        if _normalized_punctuation(candidate.surface) != _normalized_punctuation(candidate.canonical):
            # Closeness to a glossary spelling does not establish what was said.
            for match in pattern.finditer(result):
                events.append(make_source_change_event(
                    result, start=match.start(), end=match.end(),
                    replacement=candidate.canonical,
                    rule="token-similarity-advisory",
                    evidence="similarity-is-not-source-evidence",
                    decision="rejected", confidence="medium",
                ))
            continue
        result, accepted = _sub_entities(
            result, pattern,
            lambda match: EntityCandidate(match.group(0), candidate.canonical,
                "high", "exact-split-spelling-normalized"),
            events, evidence="identical-canonical-letter-sequence",
        )
        applied.extend(accepted)
    return result, applied


def normalize_en_entities(
    text: str,
    glossary: Mapping[str, str] | None = None,
    data_dir: str | None = None,
) -> NormalizedResult:
    """Normalize entities and retain replayable applied/rejected source events.

    Confidence is the existing heuristic confidence, not human verification.
    Callers persist events with build_source_change_record in a private sidecar.
    """
    original = text
    events: list[SourceChangeEvent] = []
    if not text:
        return NormalizedResult(text, (), "low", "unknown")
    snapshot = _ACTIVE_SNAPSHOT.get() if glossary is None and data_dir is None else None
    if snapshot is not None:
        terms, corrections = snapshot
    else:
        root = os.path.abspath(data_dir or _default_data_dir())
        corrections = _load_en_corrections(root)
        if glossary is None:
            terms = _load_en_glossary(root, _glossary_revision(root))
    if glossary is None:
        if not terms:
            return NormalizedResult(text, (), "low", "unknown")
        index = _get_default_index(terms, corrections)
    else:
        terms = dict(glossary)
        if not terms:
            return NormalizedResult(text, (), "low", "unknown")
        index = _build_custom_index(tuple(terms.keys()), tuple(corrections.items()))

    text, alias_matches = _replace_evidence_aliases(
        text, terms, corrections, events, _index=index,
    )
    text, glossary_matches = _replace_glossary_forms(
        text, terms, events, _index=index,
    )
    text, affix_matches = _strip_attached_forms(
        text, terms, events, _index=index,
    )
    high_matches = alias_matches + glossary_matches + affix_matches
    advisory = _similarity_candidates(text, terms, events, _index=index)
    # Only identical canonical letters authorize split spelling normalization.
    text, applied_similarity = _apply_similarity_candidates(text, advisory, events)
    high_matches = high_matches + applied_similarity
    # 应用后再扫一遍：canonical 已恢复的文本可能还有未命中的变体
    advisory = [c for c in advisory if c.surface not in {
        a.surface for a in applied_similarity
    }]
    canonical = tuple(dict.fromkeys(match.canonical for match in high_matches))
    if high_matches:
        reasons = tuple(dict.fromkeys(match.reason for match in high_matches))
        return NormalizedResult(
            text, canonical, "high", ", ".join(reasons), tuple(advisory), tuple(events),
        )
    if advisory:
        return NormalizedResult(
            original, (), "medium", "token-similarity-advisory", tuple(advisory), tuple(events),
        )
    return NormalizedResult(original, (), "low", "unknown", (), tuple(events))
