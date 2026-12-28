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
        ordered = [row for row in overlaps if row.key not in matched_secondary_ids] if combine else []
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
        if normalised and _near_same_text(target, primary_by_text.get(normalised)):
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

    union.sort(key=lambda item: (item.start, item.end, item.key))
    return _merge_nested_candidates(union)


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
