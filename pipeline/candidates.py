"""Build a lossless, language-aware union from two subtitle sources."""
from __future__ import annotations

import re
import unicodedata
from bisect import bisect_left, bisect_right
from dataclasses import asdict, dataclass
from difflib import SequenceMatcher
from typing import Iterable, List, NamedTuple

from pipeline.languages import normalize_language_pair
from pipeline.parser.srt_parser import (
    Subtitle, subtitle_key, timestamp_to_ms,
)


@dataclass
class SourceCandidate:
    key: str
    start: str
    end: str
    primary_evidence: str = ""
    secondary_evidence: str = ""
    primary_source: str = "primary"
    secondary_source: str = "secondary"
    source_language: str = "en"
    primary_coverage: float = 0.0
    secondary_coverage: float = 0.0
    flags: List[str] | None = None
    # M-04 (2026-08-11): secondary 证据自身的时间轴。双源仲裁选中
    # secondary 为 canonical 时，display timing 应来自 secondary
    # （Whisper 时间更准），而不是永远硬选 primary。
    secondary_start: str = ""
    secondary_end: str = ""
    canonical_source_text: str = ""
    offset_fragment: dict | None = None

    # Compatibility accessors for persisted English risk payloads and scripts.
    @property
    def capcut_en(self) -> str:
        return self.primary_evidence

    @property
    def whisper_en(self) -> str:
        return self.secondary_evidence

    @property
    def source(self) -> str:
        return self.primary_source

    @property
    def capcut_coverage(self) -> float:
        return self.primary_coverage

    @property
    def whisper_coverage(self) -> float:
        return self.secondary_coverage

    def to_dict(self) -> dict:
        payload = asdict(self)
        if self.source_language == "en":
            payload.update({
                "capcut_en": self.primary_evidence,
                "whisper_en": self.secondary_evidence,
                "source": self.primary_source,
                "capcut_coverage": self.primary_coverage,
                "whisper_coverage": self.secondary_coverage,
            })
        return payload


class EnglishCandidate(SourceCandidate):
    """Legacy constructor retained for existing English callers."""

    def __init__(
        self, key: str, start: str, end: str, capcut_en: str = "",
        whisper_en: str = "", source: str = "", capcut_coverage: float = 0.0,
        whisper_coverage: float = 0.0, flags: List[str] | None = None,
    ):
        super().__init__(
            key=key, start=start, end=end,
            primary_evidence=capcut_en, secondary_evidence=whisper_en,
            primary_source=source or "capcut", secondary_source="whisper",
            source_language="en", primary_coverage=capcut_coverage,
            secondary_coverage=whisper_coverage, flags=flags,
        )

    @classmethod
    def from_source(cls, candidate: SourceCandidate) -> "EnglishCandidate":
        return cls(
            candidate.key, candidate.start, candidate.end,
            candidate.primary_evidence, candidate.secondary_evidence,
            candidate.primary_source, candidate.primary_coverage,
            candidate.secondary_coverage, candidate.flags,
        )


_CJK_RE = re.compile(r"[\u3400-\u9fff]")
_LATIN_RE = re.compile(r"[A-Za-z]")


def _has_english(text: str) -> bool:
    return len(_LATIN_RE.findall(text or "")) >= 2


def preferred_source_text(candidate: SourceCandidate) -> str:
    """Choose the declared-language primary evidence without cross-language fallback."""
    if candidate.canonical_source_text:
        return candidate.canonical_source_text.strip()
    primary = candidate.primary_evidence.strip()
    secondary = candidate.secondary_evidence.strip()
    if candidate.source_language in {"ja", "ko"}:
        return primary or secondary
    if primary and not _CJK_RE.search(primary) and _has_english(primary):
        return primary
    if secondary and _has_english(secondary):
        return secondary
    if primary and _has_english(primary):
        return primary
    return ""


def preferred_english(candidate: SourceCandidate) -> str:
    """Backward-compatible English selector."""
    return preferred_source_text(candidate)


class _TimedCue(NamedTuple):
    start: int
    end: int
    position: int
    cue: Subtitle
    key: str


class _OverlapIndex:
    """Index arbitrary overlapping cues, preserving their original order."""

    def __init__(self, subtitles):
        self.original = [
            _TimedCue(timestamp_to_ms(item.start), timestamp_to_ms(item.end),
                      index, item, subtitle_key(item))
            for index, item in enumerate(subtitles)
        ]
        self.rows = sorted(self.original)
        self.maximum_end = [0] * max(1, len(self.rows) * 4)
        if self.rows:
            self._build(1, 0, len(self.rows))

    def _build(self, node, left, right):
        if right - left == 1:
            self.maximum_end[node] = self.rows[left][1]
        else:
            middle = (left + right) // 2
            self._build(node * 2, left, middle)
            self._build(node * 2 + 1, middle, right)
            self.maximum_end[node] = max(
                self.maximum_end[node * 2], self.maximum_end[node * 2 + 1],
            )

    def query(self, start_ms, end_ms):
        matches = []

        def visit(node, left, right):
            if (self.maximum_end[node] <= start_ms
                    or self.rows[left][0] >= end_ms):
                return
            if right - left == 1:
                matches.append(self.rows[left])
                return
            middle = (left + right) // 2
            visit(node * 2, left, middle)
            visit(node * 2 + 1, middle, right)

        if self.rows:
            visit(1, 0, len(self.rows))
        return matches

    def spans(self, start_ms, end_ms):
        return [{"start": row.cue.start, "end": row.cue.end}
                for row in sorted(self.query(start_ms, end_ms), key=lambda row: row.position)]

    def overlaps(self, target):
        if target.end <= target.start:
            return []
        return [row for row in self.query(target.start, target.end) if row.end > row.start]


def _coverage(target, row):
    duration = target.end - target.start
    overlap = min(target.end, row.end) - max(target.start, row.start)
    return overlap / duration if duration > 0 and overlap > 0 else 0.0


def _best_match(target, overlaps):
    # Overlaps arrive in stable (start, end, input position) order.
    best, ratio = None, 0.0
    for row in overlaps:
        value = _coverage(target, row)
        if value > ratio:
            best, ratio = row, value
    return best, ratio


def _normalise_text(text: str, source_language: str = "en") -> str:
    if source_language in {"ja", "ko"}:
        return re.sub(r"[\s\W_]+", "", unicodedata.normalize("NFKC", text))
    return " ".join(re.findall(r"[a-z0-9']+", text.lower().replace("’", "'")))


def _texts_conflict(primary: str, secondary: str, source_language: str) -> bool:
    left = _normalise_text(primary, source_language)
    right = _normalise_text(secondary, source_language)
    if not left or not right or left == right:
        return False
    if left in right or right in left:
        shorter, longer = sorted((len(left), len(right)))
        if shorter / max(longer, 1) >= 0.72:
            return False
    return SequenceMatcher(None, left, right).ratio() < 0.78


def _combined_coverage_ratio(target, overlaps):
    """Union of positive intersections already sorted by reference start."""
    if target.end <= target.start:
        return 0.0
    cursor = target.start
    covered = 0
    for row in overlaps:
        end = min(target.end, row.end)
        covered += max(0, end - max(cursor, row.start))
        cursor = max(cursor, end)
    return covered / (target.end - target.start)


def _near_same_text(target, intervals):
    if not intervals:
        return False
    starts, maximum_ends = intervals
    i = bisect_right(starts, target.end + 2_000)
    return i > 0 and maximum_ends[i - 1] >= target.start - 2_000


def _belongs_to_other_primary(row, target, primary_index) -> bool:
    """Avoid letting a primary steal a secondary cue whose bulk belongs to an adjacent primary."""
    target_cov = _coverage(row, target)
    if target_cov >= 0.35:
        return False
    for other in primary_index.overlaps(row):
        if other.key == target.key:
            continue
        other_cov = _coverage(row, other)
        if other_cov >= 0.50 and other_cov > target_cov:
            return True
    return False


_EN_STAGE_TAG_RE = re.compile(r"\[[^\]]*\]")
_EN_POLARITY_RE = re.compile(
    r"\b(?:no|not|never|without|neither|nor|cannot|\w+n['’]t)\b",
    re.IGNORECASE,
)
_EN_NUMBER_WORDS = {
    "zero": "0", "one": "1", "two": "2", "three": "3", "four": "4",
    "five": "5", "six": "6", "seven": "7", "eight": "8", "nine": "9",
    "ten": "10", "eleven": "11", "twelve": "12", "thirteen": "13",
    "fourteen": "14", "fifteen": "15", "sixteen": "16", "seventeen": "17",
    "eighteen": "18", "nineteen": "19", "twenty": "20",
    "first": "1", "second": "2", "third": "3", "fourth": "4", "fifth": "5",
    "sixth": "6", "seventh": "7", "eighth": "8", "ninth": "9", "tenth": "10",
}


def _en_normalise_number_tokens(words: list[str]) -> list[str]:
    return [_EN_NUMBER_WORDS.get(w, w) for w in words]


def _en_quantity_set(text: str) -> set[str]:
    nums = set(_QUANTITY.findall(text))
    for w in re.findall(r"[a-z]+", text.lower()):
        mapped = _EN_NUMBER_WORDS.get(w)
        if mapped is not None:
            nums.add(mapped)
    return nums


def _en_secondary_covered_by_primary(
    primary_text: str,
    secondary_text: str,
    *,
    allow_question_superset: bool = False,
) -> bool:
    """True when an unmatched overlapping EN secondary cue is a partial echo of primary."""
    p_clean = _EN_STAGE_TAG_RE.sub(" ", primary_text or "")
    s_clean = _EN_STAGE_TAG_RE.sub(" ", secondary_text or "")
    if allow_question_superset:
        if "?" in s_clean and "?" not in p_clean:
            return False
    elif ("?" in s_clean) != ("?" in p_clean):
        return False
    s_nums = _en_quantity_set(s_clean)
    if s_nums and not s_nums.issubset(_en_quantity_set(p_clean)):
        return False
    if set(w.lower() for w in _EN_POLARITY_RE.findall(s_clean)) - set(
        w.lower() for w in _EN_POLARITY_RE.findall(p_clean)
    ):
        return False
    p_words = _en_normalise_number_tokens(
        re.findall(r"[a-z0-9']+", p_clean.lower().replace("’", "'"))
    )
    s_words = _en_normalise_number_tokens(
        re.findall(r"[a-z0-9']+", s_clean.lower().replace("’", "'"))
    )
    width = len(s_words)
    if width < 3 or width > len(p_words):
        return False
    min_exact = max(2, (width * 3 + 3) // 4)  # ceil(0.75 * width)
    for start in range(0, len(p_words) - width + 1):
        window = p_words[start:start + width]
        exact = 0
        ok = True
        for left_w, right_w in zip(s_words, window):
            if left_w == right_w:
                exact += 1
            elif (
                SequenceMatcher(None, left_w, right_w).ratio() >= 0.50
                or (left_w[0] == right_w[0] and SequenceMatcher(None, left_w, right_w).ratio() >= 0.40)
            ):
                continue
            else:
                ok = False
                break
        if ok and exact >= min_exact:
            return True
    # Allow a 1-token word-split/merge (e.g. 'Suisui' vs 'Sui Sui', 'Chuyuan' vs 'Chou Yuan')
    # via SequenceMatcher over the best local primary window of comparable length.
    if width >= 4:
        best_win_ratio = 0.0
        for win_len in (width - 1, width, width + 1, width + 2):
            if win_len < 3 or win_len > len(p_words):
                continue
            for start in range(0, len(p_words) - win_len + 1):
                window = p_words[start:start + win_len]
                # Require strong word-sequence agreement (exact or fuzzy) and high compact char ratio.
                s_join = "".join(s_words)
                w_join = "".join(window)
                char_ratio = SequenceMatcher(None, s_join, w_join).ratio()
                if char_ratio > best_win_ratio:
                    best_win_ratio = char_ratio
                if char_ratio >= 0.84:
                    shared = sum(
                        1 for sw in s_words
                        if any(
                            sw == pw or SequenceMatcher(None, sw, pw).ratio() >= 0.60
                            for pw in window
                        )
                    )
                    if shared >= max(3, int(width * 0.75)):
                        return True
    return False


def build_source_union(
    primary_subs: List[Subtitle], secondary_subs: List[Subtitle],
    min_coverage: float = 0.5, source_language: str = "en",
    primary_source: str = "primary", secondary_source: str = "secondary",
) -> List[SourceCandidate]:
    """Preserve each source separately; conflicting texts are never concatenated."""
    source_language = normalize_language_pair({
        "source_language": source_language,
    })["source_language"]
    union: List[SourceCandidate] = []
    matched_secondary_ids: set[str] = set()
    primary_index = _OverlapIndex(primary_subs)
    secondary_index = _OverlapIndex(secondary_subs)
    primary_by_key = {}
    primary_by_text = {}
    for row in primary_index.rows:
        normalised = _normalise_text(row.cue.text, source_language)
        if normalised:
            starts, ends = primary_by_text.setdefault(normalised, ([], []))
            starts.append(row.start)
            ends.append(max(row.end, ends[-1]) if ends else row.end)

    combine = source_language in {"ja", "ko"}
    for target in primary_index.original:
        primary = target.cue
        overlaps = secondary_index.overlaps(target)
        best, ratio = _best_match(target, overlaps)
        secondary = best.cue if best else None
        flags: List[str] = []
        secondary_text = ""
        # 2026-08-11 Holdout 修复：排除已被更早 primary 消费的 secondary。
        # Whisper 粗分段长 cue 覆盖多个 primary 短 cue 时，若不加过滤，
        # combined 分支会把同一文本广播给所有重叠 primary → union 出现
        # 多条相同文本 → 翻译重复（holdout-l9NCconvSNA 实证）。
        ordered = [
            row for row in overlaps
            if row.key not in matched_secondary_ids
            and not _belongs_to_other_primary(row, target, primary_index)
        ] if combine else []
        combined_ratio = _combined_coverage_ratio(target, ordered) if combine else 0.0
        if combine and combined_ratio >= min_coverage:
            joiner = "" if source_language == "ja" else " "
            secondary_text = joiner.join(row.cue.text.strip() for row in ordered if row.cue.text.strip())
            ratio = combined_ratio
            matched_secondary_ids.update(row.key for row in ordered)
            if _texts_conflict(primary.text, secondary_text, source_language):
                flags.append("text_conflict")
        elif (
            best is not None
            and best.key not in matched_secondary_ids
            and ratio >= min_coverage
        ):
            secondary_text = secondary.text
            matched_secondary_ids.add(best.key)
            if _texts_conflict(primary.text, secondary.text, source_language):
                flags.append("text_conflict")
        else:
            flags.append(
                "whisper_missing" if source_language == "en"
                else "secondary_missing"
            )
        if source_language == "en" and not _has_english(primary.text) and _has_english(secondary_text):
            flags.append("secondary_english_preferred")
        # M-04: secondary 证据时间轴（可能为空——未匹配到 secondary 时
        # 保持空，display timing 继续用 primary）
        if secondary_text:
            if combine and ordered:
                sec_start = ordered[0].cue.start
                sec_end = ordered[-1].cue.end
            elif secondary is not None:
                sec_start, sec_end = secondary.start, secondary.end
            else:
                sec_start = sec_end = ""
        else:
            sec_start = sec_end = ""
        union.append(SourceCandidate(
            key=target.key, start=primary.start, end=primary.end,
            primary_evidence=primary.text, secondary_evidence=secondary_text,
            primary_source=primary_source, secondary_source=secondary_source,
            source_language=source_language, primary_coverage=1.0,
            secondary_coverage=ratio, flags=flags,
            secondary_start=sec_start, secondary_end=sec_end,
        ))

        primary_by_key.setdefault(target.key, union[-1])

    for target in secondary_index.original:
        secondary = target.cue
        secondary_key = target.key
        if secondary_key in matched_secondary_ids:
            continue
        # 注意：不再用 primary_matches ratio >= min_coverage 直接丢弃——
        # 双视角阈值不对称（primary 视角 combined_ratio < 阈值未吸收、
        # secondary 视角 ratio >= 阈值）会把未吸收的转写静默丢弃，
        # 导致同一句主播话的完整转写丢失。保留它，交给 _merge_nested_candidates
        # 在时间窗完全包含时并入外层候选。
        overlaps = primary_index.overlaps(target)
        if combine and _combined_coverage_ratio(target, overlaps) >= min_coverage:
            # The fallback consumes the first qualifying *input* row, not the
            # first by time. A zero threshold historically accepts disjoint rows.
            options = primary_index.original if min_coverage <= 0 else overlaps
            parent = min((row for row in options if _coverage(target, row) >= min_coverage),
                         key=lambda row: row.position, default=None)
            if parent is not None:
                _merge_evidence(primary_by_key[parent.key], secondary.text)
            continue
        normalised = _normalise_text(secondary.text, source_language)
        if not combine and normalised and _near_same_text(target, primary_by_text.get(normalised)):
            continue
        if not combine and overlaps and _combined_coverage_ratio(target, overlaps) >= 0.70:
            covered_parent = next(
                (
                    ov for ov in sorted(
                        overlaps,
                        key=lambda row: (_coverage(target, row), -row.position),
                        reverse=True,
                    )
                    if _en_secondary_covered_by_primary(
                        ov.cue.text, secondary.text, allow_question_superset=True,
                    )
                ),
                None,
            )
            if covered_parent is not None:
                parent_cand = primary_by_key[covered_parent.key]
                sec_piece = secondary.text.strip()
                if not parent_cand.secondary_evidence:
                    parent_cand.secondary_evidence = sec_piece
                    parent_cand.secondary_start = secondary.start
                    parent_cand.secondary_end = secondary.end
                    parent_cand.flags = [
                        f for f in (parent_cand.flags or []) if f != "whisper_missing"
                    ]
                elif sec_piece and sec_piece not in parent_cand.secondary_evidence:
                    if (
                        parent_cand.secondary_start
                        and timestamp_to_ms(secondary.start) < timestamp_to_ms(parent_cand.secondary_start)
                    ):
                        parent_cand.secondary_evidence = (
                            sec_piece + " " + parent_cand.secondary_evidence
                        ).strip()
                        parent_cand.secondary_start = secondary.start
                    else:
                        parent_cand.secondary_evidence = (
                            parent_cand.secondary_evidence + " " + sec_piece
                        ).strip()
                        if (
                            not parent_cand.secondary_end
                            or timestamp_to_ms(secondary.end) > timestamp_to_ms(parent_cand.secondary_end)
                        ):
                            parent_cand.secondary_end = secondary.end
                continue
            if len(overlaps) >= 2:
                chrono_overlaps = sorted(overlaps, key=lambda row: (row.start, row.position))
                combined_primary_text = " ".join(
                    ov.cue.text.strip() for ov in chrono_overlaps if ov.cue.text.strip()
                )
                if _en_secondary_covered_by_primary(
                    combined_primary_text, secondary.text, allow_question_superset=True,
                ):
                    sec_piece = secondary.text.strip()
                    # Attach straddling evidence to an overlapping parent that lacks secondary,
                    # otherwise keep both parents' existing secondary evidence intact without
                    # emitting a duplicate capcut_missing orphan.
                    missing_parent = next(
                        (
                            primary_by_key[ov.key]
                            for ov in sorted(
                                chrono_overlaps,
                                key=lambda row: (_coverage(target, row), -row.position),
                                reverse=True,
                            )
                            if not primary_by_key[ov.key].secondary_evidence
                        ),
                        None,
                    )
                    if missing_parent is not None and sec_piece:
                        missing_parent.secondary_evidence = sec_piece
                        missing_parent.secondary_start = secondary.start
                        missing_parent.secondary_end = secondary.end
                        missing_parent.flags = [
                            f for f in (missing_parent.flags or []) if f != "whisper_missing"
                        ]
                    continue
        union.append(SourceCandidate(
            key=secondary_key, start=secondary.start, end=secondary.end,
            primary_evidence="", secondary_evidence=secondary.text,
            primary_source=primary_source, secondary_source=secondary_source,
            source_language=source_language,
            primary_coverage=_best_match(target, overlaps)[1],
            secondary_coverage=1.0,
            flags=[
                "capcut_missing" if source_language == "en"
                else "primary_missing"
            ],
            secondary_start=secondary.start, secondary_end=secondary.end,
        ))

    if combine and primary_subs and secondary_subs:
        # A shared onset must put the containing interval first for the
        # existing nested-evidence pass. Never synthesize a one-ms subtitle.
        ends = {row.cue.end: row.end for idx in (primary_index, secondary_index)
                for row in idx.original}
        union.sort(key=lambda item: (item.start, -ends[item.end], item.key))
    else:
        union.sort(key=lambda item: (item.start, item.end, item.key))
    merged = _merge_nested_candidates(union)
    if combine and primary_subs and secondary_subs:
        return _pair_offset_singles(merged, source_language)
    return merged


_POLARITY = re.compile(
    r"않|없|못|아니|아닌|안(?=\s)|마세요|아뇨|말라|말고|금지|"
    r"ない|なく|なかっ|ません|ぬ|禁止|だめ|ダメ|違う|いいえ"
)
_QUANTITY = re.compile(r"[-+−]?\d+(?:[.,]\d+)*%?|[〇零一二三四五六七八九十百千万億]+")
_SENTENCE = re.compile(r"(?<=[。.!?！？])\s*")


def _contains_utterance(longer: str, shorter: str, language: str, *, corroborated=False) -> bool:
    # A higher edit similarity alone cannot distinguish names or a changed verb.
    # Require verbatim coverage up to whitespace/punctuation of the entire
    # shorter utterance. Additional clauses must survive in the chosen source.
    left, right = (unicodedata.normalize("NFKC", s).strip() for s in (longer, shorter))
    if any(pattern.findall(left) != pattern.findall(right)
           for pattern in (_POLARITY, _QUANTITY)):
        return False
    if left.count("?") != right.count("?"):
        return False
    short = _normalise_text(right, language)
    full = _normalise_text(left, language)
    if len(short) < 6 or len(full) > 3 * len(short) or full.count(short) != 1:
        return False
    if full == short:
        return True
    # A short modifier preceding a complete Korean predicate is permissible
    # only at a word boundary. Never cut into a name or a different ending.
    for clause in _SENTENCE.split(left):
        clause = re.sub(r"^>>+\s*", "", clause)
        norm = _normalise_text(clause, language)
        if ("?" in clause) != ("?" in right):
            continue
        if norm == short:
            return True
        if (corroborated and language == "ko" and norm.endswith(short)
                and len(norm) - len(short) <= 5 and len(short) / len(norm) >= 0.58
                and any(_normalise_text(clause[m.end():], language) == short
                        for m in re.finditer(r"\s+", clause))):
            return True
    return False


def _is_truncated_decimal_echo(primary_text: str, secondary_text: str, language: str) -> bool:
    """True when secondary ends in an unfinished decimal (e.g. '今回は、4.') completed by primary ('今回は4.0...')."""
    if language not in {"ja", "ko"}:
        return False
    sec = unicodedata.normalize("NFKC", secondary_text or "").strip()
    if not re.search(r"\d+\.$", sec):
        return False
    frag = _normalise_text(sec, language)
    if len(frag) < 3 or len(frag) > 20:
        return False
    prim_nfkc = unicodedata.normalize("NFKC", primary_text or "")
    prim_compact = _normalise_text(prim_nfkc, language)
    if len(prim_compact) <= len(frag):
        return False
    # Match the truncated prefix plus a completed fractional digit in primary.
    m = re.search(r"(\d+)\.$", sec)
    if not m:
        return False
    int_part = m.group(1)
    prefix_before_num = _normalise_text(sec[:m.start()], language)
    if not prefix_before_num:
        return False
    return bool(
        re.search(
            re.escape(prefix_before_num) + re.escape(int_part) + r"\.\d+",
            re.sub(r"[\s、,。!！?？]+", "", prim_nfkc),
        )
    )


def _is_opening_greeting_echo(a: SourceCandidate, b: SourceCandidate, language: str) -> bool:
    """True when a video-opening secondary greeting repeats the first sentence of the opening primary cue."""
    if language != "ja":
        return False
    if a.primary_evidence or not a.secondary_evidence or not b.primary_evidence:
        return False
    if timestamp_to_ms(a.start) > 1000:
        return False
    gap = timestamp_to_ms(b.start) - timestamp_to_ms(a.end)
    if gap < 0 or gap > 4000:
        return False
    sec = unicodedata.normalize("NFKC", a.secondary_evidence).strip()
    sec_canon = _normalise_text(sec.replace("みなさん", "皆さん"), "ja")
    if len(sec_canon) < 6 or len(sec_canon) > 24:
        return False
    first_sentence = _SENTENCE.split(unicodedata.normalize("NFKC", b.primary_evidence).strip())[0]
    first_canon = _normalise_text(first_sentence.replace("みなさん", "皆さん"), "ja")
    return bool(first_canon and sec_canon == first_canon)


def _offset_match(a: SourceCandidate, b: SourceCandidate, language: str):
    primary, secondary = (a, b) if a.primary_evidence else (b, a)
    if (not primary.primary_evidence or
            secondary.primary_evidence or not secondary.secondary_evidence):
        return None
    if timestamp_to_ms(b.start) - timestamp_to_ms(a.end) > 2500:
        return None
    p, s = primary.primary_evidence, secondary.secondary_evidence
    if (
        secondary is a
        and _is_truncated_decimal_echo(p, s, language)
    ):
        return primary, secondary, (
            "offset_corroborated" if primary.secondary_evidence else "offset_primary"
        )
    if primary.secondary_evidence:
        # Nested fallback may already have supplied a second reading. A stray
        # fragment is redundant only when *both* independent readings cover it.
        # Never overwrite that reading or bypass the normal conflict decision.
        if ("secondary_missing" in (primary.flags or ()) and not primary.secondary_start
                and _contains_utterance(p, s, language, corroborated=True)
                and _contains_utterance(primary.secondary_evidence, s, language, corroborated=True)):
            return primary, secondary, "offset_corroborated"
        return None
    if _contains_utterance(p, s, language):
        return primary, secondary, "offset_primary"
    if _contains_utterance(s, p, language):
        return primary, secondary, "offset_secondary"
    return None


def _pair_offset_singles(rows, language):
    """Linear mutual-neighbour pass; retain both timestamps and measured coverage."""
    matches = [_offset_match(a, b, language) for a, b in zip(rows, rows[1:])]
    paired = []
    i = 0
    while i < len(rows):
        if (i < len(matches) and matches[i] and not (i and matches[i-1])
                and not (i+1 < len(matches) and matches[i+1])):
            primary, secondary, flag = matches[i]
            if flag == "offset_corroborated":
                primary.offset_fragment = {
                    "text": secondary.secondary_evidence,
                    "start": secondary.start, "end": secondary.end, "key": secondary.key,
                }
            else:
                primary.secondary_evidence = secondary.secondary_evidence
                primary.secondary_start = secondary.secondary_start
                primary.secondary_end = secondary.secondary_end
            primary.flags = [f for f in (primary.flags or []) if f != "secondary_missing"] + [flag]
            paired.append(primary)
            i += 2
        else:
            paired.append(rows[i])
            i += 1
    # Video-opening greeting echo (e.g. Whisper emits 0.00-0.82s 'みなさんこんにちは。'
    # before YouTube auto-captions start at 3.69s with '皆さんこんにちは。...').
    if len(paired) >= 2 and _is_opening_greeting_echo(paired[0], paired[1], language):
        opening_sec, opening_pri = paired[0], paired[1]
        opening_pri.offset_fragment = {
            "text": opening_sec.secondary_evidence,
            "start": opening_sec.start, "end": opening_sec.end, "key": opening_sec.key,
        }
        if "offset_corroborated" not in (opening_pri.flags or ()):
            opening_pri.flags = [*(opening_pri.flags or []), "offset_corroborated"]
        paired = paired[1:]
    # Nested intervals have already been handled. Trim only the shared tail
    # at the next supplied onset; the secondary evidence times stay untouched.
    for left, right in zip(paired, paired[1:]):
        if left.start < right.start < left.end:
            left.end = right.start
            left.flags = [*(left.flags or []), "union_overlap_clipped"]
    return paired


def _merge_evidence(candidate: SourceCandidate, text: str) -> None:
    """把一条转写文本并入候选的证据，更完整的文本提升为主证据。"""
    text = (text or "").strip()
    if not text:
        return
    primary = (candidate.primary_evidence or "").strip()
    secondary = (candidate.secondary_evidence or "").strip()
    if not primary:
        candidate.primary_evidence = text
        return
    if len(text) > len(primary):
        candidate.primary_evidence = text
        text = primary
    if text and text not in secondary:
        candidate.secondary_evidence = (secondary + " " + text).strip() if secondary else text


def _merge_nested_candidates(candidates: List[SourceCandidate]) -> List[SourceCandidate]:
    """合并时间窗完全包含在其他候选内的双源候选。

    真实素材（主播 reaction 合集）暴露：Whisper 转写的时间窗完全包含在
    YouTube 候选内（同句不同转写，覆盖率不足 50% 未被吸收），保留为独立
    语义单元后回填互相打架，产生 1ms 废显示 cue。
    合并规则：子候选的证据并入外层候选；更完整的转写提升为主文本（翻译
    用更长更全的转写），外层时间窗保持不变。
    """
    merged: List[SourceCandidate] = []
    starts, ends, maximum_ends = [], [], []
    for candidate in candidates:
        child_start = timestamp_to_ms(candidate.start)
        child_end = timestamp_to_ms(candidate.end)
        # Skip all prefixes that cannot contain the child. For time-sorted
        # union rows the first remaining interval is already the first parent.
        pos = bisect_left(maximum_ends, child_end)
        while pos < len(merged) and (
            starts[pos] > child_start or ends[pos] < child_end
        ):
            pos += 1
        if pos == len(merged):
            merged.append(candidate)
            starts.append(child_start)
            ends.append(child_end)
            maximum_ends.append(max(child_end, maximum_ends[-1]) if maximum_ends else child_end)
            continue
        parent = merged[pos]
        child_text = (
            candidate.primary_evidence or candidate.secondary_evidence
        ).strip()
        if not child_text:
            continue
        parent_text = (parent.primary_evidence or "").strip()
        parent_secondary = (parent.secondary_evidence or "").strip()
        # 更完整的转写提升为主文本，短的降级为证据
        if len(child_text) > len(parent_text):
            parent.primary_evidence = child_text
            child_text = parent_text
        if child_text and child_text not in parent_secondary:
            parent.secondary_evidence = (
                parent_secondary + " " + child_text
            ).strip()
        # 子候选自己的辅助证据也并入
        child_secondary = (candidate.secondary_evidence or "").strip()
        if (
            child_secondary
            and child_secondary not in parent.secondary_evidence
            and child_secondary != parent.primary_evidence
        ):
            parent.secondary_evidence = (
                parent.secondary_evidence + " " + child_secondary
            ).strip()
    return merged


def build_english_union(
    capcut_subs: List[Subtitle], whisper_subs: List[Subtitle],
    min_coverage: float = 0.5,
) -> List[EnglishCandidate]:
    """Backward-compatible English union wrapper."""
    return [EnglishCandidate.from_source(candidate) for candidate in build_source_union(
        capcut_subs, whisper_subs, min_coverage=min_coverage,
        source_language="en", primary_source="capcut", secondary_source="whisper",
    )]


def union_to_subtitles(candidates: Iterable[SourceCandidate]) -> List[Subtitle]:
    """Create LLM input from the declared-language source without renumbering IDs."""
    subtitles = []
    for index, candidate in enumerate(candidates, start=1):
        text = preferred_source_text(candidate)
        if text:
            subtitles.append(Subtitle(index, candidate.start, candidate.end, text))
    return subtitles
