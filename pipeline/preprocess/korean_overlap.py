"""Guard Korean turn boundaries using independent timed source evidence."""
from dataclasses import replace
from difflib import SequenceMatcher
import re
import unicodedata

from pipeline.parser.srt_parser import timestamp_to_ms
from pipeline.preprocess.music import strip_music_annotations


def _compact(text):
    text = unicodedata.normalize("NFKC", text)
    return re.sub(r"\W", "", text)


def _reported(text):
    # Compare only the common reported clause. Preserve both actual readings
    # and require review, since emphatic and reported endings differ.
    text = re.sub(r"\[(?:음악|박수|웃음)\]", "", text)
    text = re.sub(r"^\s*(?:자|뭔가|음|어|아)[,，]?\s+", "", text)
    return re.sub(r"([다라냐자]고)(?:해요|요)$", r"\1", _compact(text))


def _corroborates(primary, spoken):
    if any(p in primary or p in spoken for p in ("?", "？", ">>")):
        return False
    if re.findall(r"[-+−]?\d+(?:[.,]\d+)*%?", primary) != re.findall(
            r"[-+−]?\d+(?:[.,]\d+)*%?", spoken):
        return False
    core = _reported(primary)
    return len(core) >= 10 and core == _reported(spoken)


def align_timed_replies(candidates, raw_secondary):
    """Undo a coalesced echo only when a separate reply keeps its own onset.

    This runs after offset matching. Never infer a word timestamp or manufacture
    a negative answer by splitting a subtitle string.
    """
    by_time = {}
    for row in raw_secondary:
        key = (row.start, row.end)
        by_time[key] = None if key in by_time else row
    by_end = {}
    for row in raw_secondary:
        by_end[row.end] = None if row.end in by_end else row
    rows = list(candidates)
    for i, (a, b) in enumerate(zip(candidates, candidates[1:])):
        if (a.source_language != "ko" or b.source_language != "ko"
                or a.primary_evidence or not a.secondary_evidence
                or b.secondary_evidence or not b.primary_evidence
                or "union_overlap_clipped" not in (a.flags or ())
                or "secondary_missing" not in (b.flags or ())
                or a.secondary_start != a.start or a.end != b.start
                or not a.start < b.start < a.secondary_end <= b.end
                or timestamp_to_ms(b.start) - timestamp_to_ms(a.start) > 2500):
            continue
        # A difference in question force is a real conflict. Expose matching
        # overlapping readings to the reviewer without deleting either one.
        left, right = a.secondary_evidence, b.primary_evidence
        if bool(re.search(r"[?？]", left)) != bool(re.search(r"[?？]", right)):
            p, s = _compact(left), _compact(right)
            if 10 <= min(len(p), len(s)) and max(len(p), len(s)) <= 180:
                matcher = SequenceMatcher(None, p, s, autojunk=False)
                if matcher.find_longest_match().size >= 7 and matcher.ratio() >= 0.58:
                    rows[i] = replace(a, flags=[*a.flags, "text_conflict"])
                    rows[i + 1] = replace(b, flags=[*b.flags, "text_conflict"])
            continue
        tail = by_end.get(a.secondary_end)
        if (not tail or not b.start < tail.start < tail.end
                or timestamp_to_ms(tail.end) - timestamp_to_ms(tail.start) < 350):
            continue
        # Keep a complete short response, including a standalone negation.
        if not re.fullmatch(r"[가-힣]{1,5}[.?!]?", tail.text.strip()):
            continue
        head = by_time.get((a.start, tail.start))
        if not head or a.secondary_evidence.split() != (head.text + " " + tail.text).split():
            continue
        if not _corroborates(b.primary_evidence, head.text):
            continue
        rows[i] = replace(
            b, key=a.key, start=head.start, end=head.end, secondary_evidence=head.text,
            secondary_start=head.start, secondary_end=head.end,
            flags=["timed_overlap", "text_conflict"],
            offset_fragment={"key": a.key, "start": a.secondary_start, "end": a.secondary_end,
                             "text": a.secondary_evidence, "primary_key": b.key, "primary_start": b.start,
                             "primary_end": b.end},
        )
        rows[i + 1] = replace(
            a, key=b.key, start=tail.start, end=tail.end, secondary_start=tail.start,
            secondary_end=tail.end, secondary_evidence=tail.text,
            flags=["primary_missing", "timed_reply"],
        )
    return rows


def borrows_next_utterance(original, proposed, following):
    """Only veto a new suffix. Never delete genuine repeats from the source."""
    def form(text):
        # Korean contracted and full forms of inferential 보다.
        return re.sub(r"([나가])봐(요)?$", r"\1보다", _compact(text))

    def borrows(readings):
        prev, curr, nxt = map(form, readings)
        return bool(prev and len(nxt) >= 6 and len(curr) > len(nxt)
                    and curr.endswith(nxt) and not prev.endswith(nxt))

    readings = (original, proposed, following)
    # Keep the literal veto. A caption may also interleave known sound cues
    # with a spoken clause. Compare speech only without editing the evidence.
    return borrows(readings) or borrows(map(strip_music_annotations, readings))


def disputed_readings(rows):
    """Flag clipped cross-track echoes for review without choosing a subject."""
    disputed = set()
    for i, (a, b) in enumerate(zip(rows, rows[1:])):
        if (a.source_language != "ko" or b.source_language != "ko"
                or a.primary_evidence or not a.secondary_evidence or not b.primary_evidence
                or "union_overlap_clipped" not in (a.flags or ())
                or "secondary_missing" not in (b.flags or ())
                or not a.secondary_end or a.end != b.start
                or not b.start < a.secondary_end <= b.end):
            continue
        start_delta = timestamp_to_ms(b.start) - timestamp_to_ms(a.start)
        if start_delta <= 2500:
            # Comparable endings alone are ubiquitous. Also require two overlapping
            # readings, enough lexical material and agreement beyond the ending.
            left = _compact(a.secondary_evidence)[-10:]
            right = _compact(b.primary_evidence)[-10:]
            if (len(left) == len(right) == 10 and left[-5:] == right[-5:]
                    and sum(a1 == b1 for a1, b1 in zip(left, right)) >= 8):
                disputed.update((i, i + 1))
                continue
        # Cross-track ASR-typo overlap echo: secondary extends deep into primary
        # (>= 1.5s) and closely matches a complete clause of primary despite a
        # 1-syllable ASR ending error (e.g. 모델님 vs 모델링).
        overlap_ms = timestamp_to_ms(a.secondary_end) - timestamp_to_ms(b.start)
        if start_delta <= 3500 and overlap_ms >= 1500:
            a_compact = _compact(a.secondary_evidence)
            if len(a_compact) >= 7:
                for clause in re.split(r"(?:[.!?。！？\n]|>>)+", b.primary_evidence):
                    c_compact = _compact(clause)
                    if len(c_compact) < 7:
                        continue
                    matcher = SequenceMatcher(None, a_compact, c_compact, autojunk=False)
                    longest = matcher.find_longest_match().size
                    if (
                        longest >= 6
                        and longest / min(len(a_compact), len(c_compact)) >= 0.60
                        and matcher.ratio() >= 0.72
                    ):
                        disputed.update((i, i + 1))
                        break
    return disputed
