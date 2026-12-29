"""Local Whisper evidence collection for high-risk subtitle windows.

This module never changes the main English source or Chinese translation. It creates
additional evidence that a subsequent LLM review or human can evaluate.
"""
from __future__ import annotations

from dataclasses import dataclass
from typing import Iterable, List, Tuple

from pipeline.parser.srt_parser import Subtitle, ms_to_timestamp, timestamp_to_ms


@dataclass(frozen=True)
class AudioWindow:
    start_ms: int
    end_ms: int
    keys: Tuple[str, ...]


def build_windows(risk_items: Iterable[dict], padding_ms: int = 1500, merge_gap_ms: int = 1000) -> List[AudioWindow]:
    """Create bounded, merged windows from risk items without needing audio access."""
    raw = []
    for item in risk_items:
        start = max(0, timestamp_to_ms(item["start"]) - padding_ms)
        end = timestamp_to_ms(item["end"]) + padding_ms
        while end - start > 60_000:
            raw.append((start, start + 60_000, item["key"]))
            start += 60_000
        raw.append((start, end, item["key"]))
    raw.sort()

    windows: List[AudioWindow] = []
    for start, end, key in raw:
        # Limit merged context without truncating an individual risk cue.
        if (windows and start <= windows[-1].end_ms + merge_gap_ms
                and max(windows[-1].end_ms, end) - windows[-1].start_ms <= 60_000):
            previous = windows[-1]
            windows[-1] = AudioWindow(previous.start_ms, max(previous.end_ms, end), previous.keys + (key,))
        else:
            windows.append(AudioWindow(start, end, (key,)))
    return windows


def remap_local_subtitles(subtitles: Iterable[Subtitle], offset_ms: int) -> List[Subtitle]:
    """Map subtitles produced for a clipped audio file back to source-video time."""
    remapped = []
    for index, subtitle in enumerate(subtitles, start=1):
        remapped.append(Subtitle(
            id=index,
            start=ms_to_timestamp(timestamp_to_ms(subtitle.start) + offset_ms),
            end=ms_to_timestamp(timestamp_to_ms(subtitle.end) + offset_ms),
            text=subtitle.text,
        ))
    return remapped


def window_evidence(rows, items, keys):
    """Separate unpadded evidence from nearby speech in a shared window."""
    timed = [(timestamp_to_ms(row.start), timestamp_to_ms(row.end), row) for row in rows
             if row.text.strip()]
    for key in keys:
        start = timestamp_to_ms(items[key]["start"])
        end = timestamp_to_ms(items[key]["end"])
        matched = [row for a, b, row in timed if a < end and b > start and a < b]
        yield key, matched


MAX_LISTEN_MS = 90_000
MAX_LISTEN_CUES = 15


def _signals(item):
    return [s for s in item.get("semantic_evidence") or ()
            if s.get("reason") == "asr_context_unverified" and s.get("youtube_text")]


def listening_windows(items, *, media_offset_ms=0, media_end_ms=None):
    """Prefer ASR anomalies, then fit existing audio blockers within one budget."""
    selected, plan = [], []
    for item in sorted(items, key=lambda x: (not _signals(x), -int(x.get("score", 0)), x["start"], x["key"])):
        if not item.get("needs_audio_evidence"):
            continue
        start = timestamp_to_ms(item["start"])
        end = timestamp_to_ms(item["end"])
        if (end <= max(media_offset_ms, start) or end-start > 57000
                or (media_end_ms is not None and start >= media_end_ms)):
            continue
        proposed = []
        for window in build_windows([*selected, item], padding_ms=1500, merge_gap_ms=1000):
            a = max(window.start_ms, media_offset_ms)
            b = min(window.end_ms, media_end_ms) if media_end_ms is not None else window.end_ms
            if b > a:
                proposed.append(AudioWindow(a, b, window.keys))
        if (sum(w.end_ms-w.start_ms for w in proposed) <= MAX_LISTEN_MS
                and not any(x.end_ms > y.start_ms for x,y in zip(proposed, proposed[1:]))):
            selected.append(item)
            plan = proposed
            if len(selected) == MAX_LISTEN_CUES:
                break
    return plan


def listening_comparisons(window, items, words):
    """Project local word times back to absolute time. Exclude padding from diffs."""
    import difflib
    import re
    local = []
    for a, b, text in words:
        if not 0 <= a < b <= window.end_ms - window.start_ms:
            raise ValueError("invalid local evidence time")
        local.append(Subtitle(len(local)+1, ms_to_timestamp(a), ms_to_timestamp(b), text))
    rows = remap_local_subtitles(local, window.start_ms)
    result = {}
    for key, matched in window_evidence(rows, items, window.keys):
        item = items[key]
        signals = _signals(item)
        source = " ".join(dict.fromkeys(s["youtube_text"] for s in signals))
        if not source:
            source = item.get("primary_evidence") or item.get("source_text") or item.get("english") or ""
        text = " ".join(w.text for w in matched)
        pattern = r"[^\W_]+(?:['’][^\W_]+)*"
        left, right = (re.findall(pattern, s) for s in (source, text))
        normalized = lambda seq: [t.casefold().replace("’", "'") for t in seq]
        diff = []
        if matched:
            for op,a,b,c,d in difflib.SequenceMatcher(None, normalized(left), normalized(right),
                                                       autojunk=False).get_opcodes():
                if op != "equal":
                    diff.append({"op":op, "youtube":" ".join(left[a:b]), "whisper":" ".join(right[c:d])})
        result[key] = dict(
            status="observed" if matched else "empty", youtube_text=source, whisper_text=text,
            source_spans=[s["source_span"] for s in signals], diff=diff,
            start_ms=timestamp_to_ms(item["start"]), end_ms=timestamp_to_ms(item["end"]),
            window_start_ms=window.start_ms, window_end_ms=window.end_ms,
            words=[dict(start_ms=timestamp_to_ms(w.start), end_ms=timestamp_to_ms(w.end),
                        text=w.text) for w in matched],
        )
    return result
