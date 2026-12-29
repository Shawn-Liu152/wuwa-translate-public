"""Task-local source recovery from original JSON3 events, without global matching.

No ASR corrections, entity guesses or shared data writes belong in this module.
Word timing is the supplied segment offset, never a text search elsewhere.
"""
from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_left, bisect_right
from pathlib import Path

from pipeline.parser.srt_parser import (
    Subtitle, ms_to_timestamp, parse_srt, save_srt, timestamp_to_ms,
)
from web.job_storage import atomic_json


def _tokens(text):
    return re.findall(r"[^\W_]+(?:['’][^\W_]+)?", text.casefold())


def parse_json3_events(path: str | Path) -> list[dict]:
    """Keep every speech event and segment with its immutable original index."""
    payload = json.loads(Path(path).read_text(encoding="utf-8-sig"))
    rows = []
    for index, event in enumerate(payload.get("events", [])):
        segments = event.get("segs", [])
        text = "".join(str(s.get("utf8", "")) for s in segments).strip()
        if not text:
            continue  # Window definitions and newline append events are not speech.
        start = int(event["tStartMs"])
        end = start + int(event.get("dDurationMs", 0))
        if start < 0 or end <= start:
            raise ValueError("json3_event_time_invalid")
        words = []
        previous = start
        for segment_index, segment in enumerate(segments):
            word_text = str(segment.get("utf8", ""))
            if not word_text.strip():
                continue
            offset = int(segment.get("tOffsetMs", 0))
            time_ms = start + offset
            if offset < 0 or time_ms < previous or time_ms >= end:
                raise ValueError("json3_word_time_invalid")
            previous = time_ms
            words.append({"event_index": index, "segment_index": segment_index,
                          "text": word_text, "offset_ms": offset, "start_ms": time_ms})
        rows.append({"event_index": index, "start_ms": start, "event_end_ms": end,
                     "text": text, "words": words})
    if not rows:
        raise ValueError("json3_has_no_speech_events")
    if any(a["start_ms"] > b["start_ms"] for a, b in zip(rows, rows[1:])):
        raise ValueError("json3_event_order_invalid")
    for i, row in enumerate(rows):
        next_start = rows[i + 1]["start_ms"] if i + 1 < len(rows) else row["event_end_ms"]
        row["end_ms"] = min(row["event_end_ms"], next_start)
        # Overlapping display windows are normal, overlapping spoken offsets
        # need review. Never move a word earlier to fit a display cue.
        last_start = row["words"][-1]["start_ms"]
        row["timing_conflict"] = row["end_ms"] < last_start
        if row["end_ms"] == last_start:
            # JSON3 quantizes adjacent word onsets: the last word of one event
            # can share its timestamp with the first word of the next event.
            # Use the next supplied strictly-later onset as an end bound;
            # never move either word's immutable start or invent a duration.
            later = [w["start_ms"] for w in rows[i + 1]["words"]
                     if last_start < w["start_ms"] <= row["event_end_ms"]] if i + 1 < len(rows) else []
            row["end_ms"] = min(later, default=row["event_end_ms"])
            row["boundary_tie"] = {"start_ms": last_start, "end_ms": row["end_ms"],
                                   "end_evidence": "next_word_offset" if later else "original_event_duration"}
        elif row["timing_conflict"]:
            # Keep valid original word intervals even while requiring review.
            # Clipping at an earlier event would produce a negative duration.
            row["end_ms"] = row["event_end_ms"]
        for j, word in enumerate(row["words"]):
            word["end_ms"] = (row["words"][j + 1]["start_ms"]
                              if j + 1 < len(row["words"]) else row["end_ms"])
    return rows


def preflight_english_source(json3_path, cleaned_srt_path, destination_srt,
                             report_path, *, source_tracks=()) -> dict:
    """Recover from selected original events after local cleaned-content checks.

    Comparison uses raw display-window overlap, since cleaned rolling captions
    can display an earlier spoken word. Track hashes retain alternatives for
    audit; this function compares selected original and cleaned content only.
    A matching ``Oh`` thirty seconds away cannot validate the current cue.
    The report and bindings contain no transport URLs or request credentials.
    """
    original = Path(json3_path)
    cleaned = Path(cleaned_srt_path)
    destination = Path(destination_srt)
    report_path = Path(report_path)
    rows = parse_json3_events(original)
    conflicts = []
    covered = set()
    starts = [r["start_ms"] for r in rows]
    maximum_window = max(r["event_end_ms"] - r["start_ms"] for r in rows)
    for cue in parse_srt(str(cleaned)):
        start, end = timestamp_to_ms(cue.start), timestamp_to_ms(cue.end)
        local = [r for r in rows[bisect_right(starts, start - maximum_window):bisect_left(starts, end)]
                 if r["event_end_ms"] > start]
        local_words = [w for r in local for w in r["words"]]
        expected = _tokens(cue.text)
        available = [(token, w["event_index"], w["segment_index"], index)
                     for w in local_words for index, token in enumerate(_tokens(w["text"]))]
        cursor = 0
        matched = []
        for token in expected:
            while cursor < len(available) and available[cursor][0] != token:
                cursor += 1
            if cursor == len(available):
                break
            matched.append(available[cursor][1:])
            cursor += 1
        if len(matched) != len(expected):
            conflicts.append({"kind": "source_content_conflict", "cue_id": cue.id,
                              "start_ms": start, "end_ms": end,
                              "event_indices": [r["event_index"] for r in local]})
        else:
            covered.update(matched)
    conflicts.extend({"kind": "source_time_overlap", "event_index": r["event_index"]}
                     for r in rows if r["timing_conflict"])
    tracks = []
    for path in dict.fromkeys([original, cleaned, *map(Path, source_tracks)]):
        if path.is_file():
            tracks.append({"name": path.name, "sha256": hashlib.sha256(path.read_bytes()).hexdigest(),
                           "bytes": path.stat().st_size})
    bindings = destination.with_suffix(".words.json")
    bindings.parent.mkdir(parents=True, exist_ok=True)
    timeline = {"schema_version": 1, "source_sha256": tracks[0]["sha256"], "events": rows}
    units = []
    if not conflicts:
        from pipeline.preprocess.word_segmenter import semantic_units
        units = semantic_units(timeline)
        if units:
            timeline["semantic_units"] = units
    atomic_json(bindings, timeline)
    if not conflicts:
        save_srt(str(destination), [Subtitle(i + 1, ms_to_timestamp(r["start_ms"]),
                 ms_to_timestamp(r["end_ms"]), r["text"]) for i, r in enumerate(units or rows)])
    report = {"schema_version": 1, "status": "review_required" if conflicts else "ready",
              "selected_source": str(cleaned if conflicts else destination),
              "original_source": original.name, "source_tracks": tracks,
              "segmentation": "word-v1" if units else "original-events",
              "semantic_unit_count": 0 if conflicts else len(units or rows),
              "speech_event_count": len(rows), "word_segment_count": sum(len(r["words"]) for r in rows),
              "coverage_verification": "event_local_word_offsets",
              "restored_event_count": sum(any(
                  (r["event_index"], w["segment_index"], index) not in covered
                  for w in r["words"] for index, _ in enumerate(_tokens(w["text"]))) for r in rows),
              "conflicts": conflicts, "word_bindings": str(bindings),
              "boundary_ties": [{"event_index": r["event_index"], **r["boundary_tie"]}
                                for r in rows if "boundary_tie" in r],
              "human_reviewed": False, "human_gold": False}
    atomic_json(report_path, report)
    return report
