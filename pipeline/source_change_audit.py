"""Bounded, replay-checked source provenance for private job sidecars.

This module never reads a glossary or writes a file. Source snippets are private
subtitle evidence: persist them inside the job, never in public logs or TM.
Offsets are Python Unicode character offsets in the text before each event.
"""
from __future__ import annotations

from dataclasses import dataclass
from difflib import SequenceMatcher
from hashlib import sha256
from typing import Iterable


def source_digest(text: str) -> str:
    return sha256(text.encode("utf-8")).hexdigest()


@dataclass(frozen=True)
class SourceChangeEvent:
    rule: str
    decision: str
    surface: str
    replacement: str
    start: int
    end: int
    before_sha256: str
    after_sha256: str
    evidence: str
    confidence: str = "unverified"


def make_source_change_event(
    before: str, *, start: int, end: int, replacement: str, rule: str,
    evidence: str, decision: str = "applied", confidence: str = "unverified",
) -> SourceChangeEvent:
    if decision not in {"applied", "rejected"}:
        raise ValueError("Invalid source-change decision")
    if not (0 <= start <= end <= len(before)) or not rule or not evidence:
        raise ValueError("Source changes require valid offsets, rule and evidence")
    after = (before[:start] + replacement + before[end:]
             if decision == "applied" else before)
    return SourceChangeEvent(
        rule, decision, before[start:end], replacement, start, end,
        source_digest(before), source_digest(after), evidence, confidence,
    )


def build_source_change_record(
    before: str, after: str, *, cue_id: int | str, stage: str,
    events: Iterable[SourceChangeEvent] = (), rule: str | None = None,
    evidence: str | None = None,
) -> dict:
    """Build JSON-safe provenance; refuse a broken or incomplete event chain.

    Normalizer callers pass ``events=result.events``. A transform without
    events (e.g. configured ASR correction) must supply ``rule`` and ``evidence``;
    character differences are then recorded without claiming per-alias proof.
    """
    if not isinstance(cue_id, (int, str)) or isinstance(cue_id, bool) or not stage:
        raise ValueError("Source provenance requires a cue ID and stage")
    changes = list(events)
    if not changes and before != after:
        if not rule or not evidence:
            raise ValueError("Changed source requires rule and evidence")
        current, delta = before, 0
        for tag, start, end, target_start, target_end in SequenceMatcher(
            None, before, after, autojunk=False,
        ).get_opcodes():
            if tag == "equal":
                continue
            change = make_source_change_event(
                current, start=start + delta, end=end + delta,
                replacement=after[target_start:target_end], rule=rule,
                evidence=evidence,
            )
            changes.append(change)
            current = (current[:change.start] + change.replacement
                       + current[change.end:])
            delta += len(change.replacement) - len(change.surface)
    current = before
    serialized = []
    for change in changes:
        if not isinstance(change, SourceChangeEvent):
            raise ValueError("Source events must use SourceChangeEvent")
        if change.before_sha256 != source_digest(current):
            raise ValueError("Source event before hash does not match replay")
        expected = make_source_change_event(
            current, start=change.start, end=change.end,
            replacement=change.replacement, rule=change.rule,
            evidence=change.evidence, decision=change.decision,
            confidence=change.confidence,
        )
        if change != expected:
            raise ValueError("Source event span or after hash does not match replay")
        if change.decision == "applied":
            current = current[:change.start] + change.replacement + current[change.end:]
        serialized.append({
            "rule": change.rule, "decision": change.decision,
            "start": change.start, "end": change.end,
            "source_span": change.surface[:256],
            "source_span_sha256": source_digest(change.surface),
            "source_span_truncated": len(change.surface) > 256,
            "replacement": change.replacement[:256],
            "replacement_sha256": source_digest(change.replacement),
            "replacement_truncated": len(change.replacement) > 256,
            "before_sha256": change.before_sha256,
            "after_sha256": change.after_sha256,
            "evidence": change.evidence, "confidence": change.confidence,
        })
    if current != after:
        raise ValueError("Source event replay does not match final text")
    return {
        "schema_version": 1, "cue_id": cue_id, "stage": stage,
        "before_sha256": source_digest(before), "after_sha256": source_digest(after),
        "changed": before != after, "events": serialized,
        "applied_count": sum(change.decision == "applied" for change in changes),
        "rejected_count": sum(change.decision == "rejected" for change in changes),
    }
