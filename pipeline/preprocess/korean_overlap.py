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
    if borrows(readings) or borrows(map(strip_music_annotations, readings)):
        return True
    # A long added suffix may be only the opening clause of the next
    # utterance. Reject the proposal; don't cut words out of either source.
    tail = (proposed or "").split()
    lead = (following or "").split()
    for offset in (0, 1):
        if offset and (not lead or lead[0] not in {"그", "어", "음"}):
            continue
        for size in range(6, min(len(tail), len(lead) - offset + 1, 33)):
            words = tail[-size:]
            if not all(re.fullmatch("[가-힣]+[.,]?", w) for w in words):
                continue
            phrase = "".join(w.rstrip(".,") for w in words)
            if (len(phrase) >= 16 and phrase not in _compact(original)
                    and words[0].rstrip(".,") == lead[offset].rstrip(".,")
                    and [w.rstrip(".,") for w in words] ==
                        [w.rstrip(".,") for w in lead[offset:offset + size]]):
                return True
    return False


def remove_timed_rollover(previous_primary, emitted, primary, secondary, text, lead_ms):
    """Remove only a verbatim cross-track prefix already emitted next door."""
    if not 1000 <= lead_ms <= 4500 or not all((previous_primary, emitted, primary, secondary, text)):
        return text
    # Require a substantial Korean phrase and its continuation as whole words.
    # No fuzzy edits, deleted digits, speaker labels, or legal primary repeats.
    words = list(re.finditer(r"\S+", text))
    main = _ko_words(primary)
    if len(main) < 3 or len("".join(main[:3])) < 7:
        return text
    for count in range(5, min(len(words) - 2, 21)):
        group = [m.group() for m in words[:count]]
        if not all(re.fullmatch("[가-힣]+", w) for w in group):
            break
        phrase = "".join(group)
        if len(phrase) < 12 or phrase in _compact(primary):
            continue
        rest = text[words[count].start():]
        if (not _compact(previous_primary).endswith(phrase)
                or not _compact(emitted).endswith(phrase)
                or secondary.split()[:count] != group
                or _ko_words(rest)[:3] != main[:3]
                or _ko_words(secondary)[count:count + 3] != main[:3]):
            continue
        return rest
    return text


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


# Only compare complete inflected words followed by the same lexical anchor.
_PARTICLES = frozenset("은 는 이 가 을 를 와 과 도 만 의 에 에게 한테 이도 이는 이가 이랑 랑 하고 께서".split())


def _ko_words(text):
    return re.findall("[가-힣]+", text or "")


def annotate_listening_hints(risks, glossary):
    """Suggest nearby readings for existing mandatory cards, never a binding."""
    observations = {}
    for row in risks:
        if not row.term_hints or not row.secondary_evidence:
            continue
        primary = _ko_words(row.primary_evidence)
        secondary = _ko_words(row.secondary_evidence)
        canonical = _ko_words(row.source_text)
        anchors = set(zip(secondary, secondary[1:])) & set(zip(canonical, canonical[1:]))
        for name, target in row.term_hints.items():
            if not re.fullmatch("[가-힣]{2,8}", name) or glossary.get(name) != target:
                continue
            for word, after in zip(primary, primary[1:]):
                stem, particle = word[:len(name)], word[len(name):]
                if (particle not in _PARTICLES or stem == name or stem in glossary
                        or len(after) < 2 or (name + particle, after) not in anchors):
                    continue
                observations.setdefault(stem, {}).setdefault(name, set()).add(row.subtitle_id)

    for row in risks:
        if not row.review_required or not any(r.startswith("unknown_entity:") for r in row.reasons):
            continue
        words = _ko_words(row.source_text)
        for stem in sorted({w[:n] for w in words for n in range(2, min(len(w), 9))
                            if w[n:] in _PARTICLES and w[:n] in observations}):
            choices = observations[stem]
            if len(choices) != 1:
                continue
            name, ids = next(iter(choices.items()))
            nearby = sorted(i for i in ids if 0 < abs(i - row.subtitle_id) <= 5)
            if (len(nearby) < 2 or name in (row.secondary_evidence or "")
                    or name in row.source_text or stem not in (row.primary_evidence or "")
                    or sum(w.startswith(stem) and w[len(stem):] in _PARTICLES for w in words) < 2):
                continue
            evidence = list(row.semantic_evidence or [])
            if any(e.get("kind") == "nearby_reading" for e in evidence):
                break
            refs = "、".join(map(str, nearby))
            evidence.append({
                "kind": "nearby_reading", "reason": "unknown_entity", "source_span": stem,
                "source_ids": nearby,
                "explanation": f"请复听本句。附近第 {refs} 句的副轨出现 {name}（{glossary[name]}），"
                               "本句缺少同词佐证，仅供对照。",
            })
            row.semantic_evidence = evidence
            row.needs_audio_evidence = True
            break
