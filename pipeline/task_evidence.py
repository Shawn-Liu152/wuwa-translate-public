"""Task-local evidence: structural/source binding only, never a semantic release.

No network reads, glossary/TM/Gold writes, or raw-source mutation. A caller's
confirmed flag is an attestation, not proof that its translation is correct.
"""
from __future__ import annotations

import copy
import hashlib
import json
import os
import re
import tempfile
from dataclasses import replace
from pathlib import Path
from urllib.parse import unquote, urlsplit

from .parser.srt_parser import save_srt, timestamp_to_ms

MAX_ITEMS = 200
MAX_PACK_BYTES = 1_000_000
LANGUAGES = {"en", "ja", "ko", "zh"}


class EvidenceError(ValueError):
    """Stable machine-readable gate failure; do not log source payloads."""


def _fail(code):
    raise EvidenceError(code)


def _digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def pack_sha256(pack):
    """Canonical JSON fingerprint, including evidence and resolved cue bindings."""
    try:
        content = json.dumps(pack, ensure_ascii=False, sort_keys=True,
                             separators=(",", ":"), allow_nan=False).encode("utf-8")
    except (TypeError, ValueError):
        _fail("E_SCHEMA")
    if len(content) > MAX_PACK_BYTES:
        _fail("E_PACK_LIMIT")
    return hashlib.sha256(content).hexdigest()


def _text(value, limit, *, empty=False, single_line=False):
    if not isinstance(value, str) or len(value) > limit:
        _fail("E_TEXT")
    if not empty and not value.strip():
        _fail("E_TEXT")
    if "\x00" in value or any(ord(ch) < 32 and ch not in "\n\r\t" for ch in value):
        _fail("E_TEXT")
    if single_line and any(ch in value for ch in "\n\r\t"):
        _fail("E_TEXT")
    return value


def _uri(value, confirmed):
    _text(value, 2048, empty=not confirmed, single_line=True)
    if not value and not confirmed:
        return value
    if any(ch.isspace() for ch in value):
        _fail("E_URI")
    try:
        parts = urlsplit(value)
        if parts.scheme in {"http", "https"}:
            if not parts.hostname or parts.username or parts.password:
                _fail("E_URI")
            return value
        if parts.scheme == "task-local":
            relative = unquote(parts.path)
            if (parts.netloc or not relative or relative.startswith(("/", "\\"))
                    or "\\" in relative or ":" in relative
                    or any(p in {"", ".", ".."} for p in relative.split("/"))):
                _fail("E_URI")
            return value
    except ValueError as exc:
        if isinstance(exc, EvidenceError):
            raise
    _fail("E_URI")


def _norm(text):
    return " ".join(text.split())


def _term_in_quote(source, quote, language):
    source, quote = _norm(source), _norm(quote)
    if re.search(r"[A-Za-z]", source) and not re.search(r"[\u3040-\u30ff\u3400-\u9fff\uac00-\ud7af]", source):
        return re.search(r"(?<!\w)" + re.escape(source) + r"(?!\w)", quote) is not None
    return source in quote


def _window(item):
    if ("start_ms" in item) != ("end_ms" in item):
        _fail("E_TIME_WINDOW")
    if "start_ms" not in item:
        return {}
    start, end = item["start_ms"], item["end_ms"]
    if (type(start) is not int or type(end) is not int
            or start < 0 or end <= start):
        _fail("E_TIME_WINDOW")
    return {"start_ms": start, "end_ms": end}


def _in_window(item, cue):
    return ("start_ms" not in item or
            (timestamp_to_ms(cue.end) > item["start_ms"]
             and timestamp_to_ms(cue.start) < item["end_ms"]))


def _cues(cues):
    result = list(cues)
    ids = set()
    for cue in result:
        if type(cue.id) is not int or cue.id < 1 or cue.id in ids:
            _fail("E_ID")
        ids.add(cue.id)
        _text(cue.text, 100_000, empty=True)
        if timestamp_to_ms(cue.end) <= timestamp_to_ms(cue.start):
            _fail("E_CUE_TIME")
    return result


def _read(pack, language=None):
    if not isinstance(pack, dict):
        _fail("E_SCHEMA")
    allowed = {"schema_version", "language", "terms", "source_patches",
               "pending_terms", "pending_source_patches", "human_gold",
               "external_review_required", "structural_ok"}
    if set(pack) - allowed or not any(k in pack for k in ("terms", "source_patches")):
        _fail("E_SCHEMA")
    if pack.get("schema_version", 1) != 1 or type(pack.get("schema_version", 1)) is not int:
        _fail("E_SCHEMA")
    selected = language or pack.get("language", "en")
    if selected not in LANGUAGES or pack.get("language", selected) != selected:
        _fail("E_LANGUAGE")
    pack_sha256(pack)
    terms, patches = [], []
    groups = (("terms", terms), ("pending_terms", terms),
              ("source_patches", patches), ("pending_source_patches", patches))
    for name, output in groups:
        values = pack.get(name, [])
        if not isinstance(values, list):
            _fail("E_SCHEMA")
        for value in values:
            if not isinstance(value, dict):
                _fail("E_SCHEMA")
            confirmed = value.get("confirmed", False)
            if type(confirmed) is not bool:
                _fail("E_CONFIRMED")
            if name.startswith("pending_") and confirmed:
                _fail("E_CONFIRMED")
            common = {"confirmed": confirmed,
                      "evidence_quote": _text(value.get("evidence_quote", ""), 4000,
                                              empty=not confirmed),
                      "evidence_uri": _uri(value.get("evidence_uri", ""), confirmed)}
            if "terms" in name:
                known = {"source", "target", "source_quote", "evidence_quote",
                         "evidence_uri", "confirmed", "start_ms", "end_ms", "bound_cues",
                         "evidence_bound_cues", "pending_reason"}
                if set(value) - known:
                    _fail("E_SCHEMA")
                item = dict(common, source=_text(value.get("source"), 160, single_line=True),
                            target=_text(value.get("target"), 160, single_line=True),
                            source_quote=_text(value.get("source_quote", ""), 4000,
                                               empty=not confirmed))
                item.update(_window(value))
                if confirmed and not _term_in_quote(item["source"], item["source_quote"], selected):
                    _fail("E_TERM_QUOTE")
                # Existing bindings are checked by extraction, never trusted to bind new text.
                if "bound_cues" in value:
                    if not isinstance(value["bound_cues"], list):
                        _fail("E_SCHEMA")
                    item["bound_cues"] = copy.deepcopy(value["bound_cues"])
                if "evidence_bound_cues" in value:
                    if not isinstance(value["evidence_bound_cues"], list):
                        _fail("E_SCHEMA")
                    item["evidence_bound_cues"] = copy.deepcopy(value["evidence_bound_cues"])
                if "pending_reason" in value:
                    item["pending_reason"] = _text(value["pending_reason"], 160, single_line=True)
            else:
                known = {"subtitle_id", "expected_source", "source_span", "replacement",
                         "evidence_quote", "evidence_uri", "confirmed"}
                if set(value) - known:
                    _fail("E_SCHEMA")
                if type(value.get("subtitle_id")) is not int or value["subtitle_id"] < 1:
                    _fail("E_ID")
                item = dict(common, subtitle_id=value["subtitle_id"],
                            expected_source=_text(value.get("expected_source"), 100_000),
                            source_span=_text(value.get("source_span"), 4000),
                            replacement=_text(value.get("replacement"), 4000, empty=True))
                if "\r" in item["replacement"] or re.search(r"\n\s*\n", item["replacement"]):
                    _fail("E_TEXT")
            output.append(item)
    if len(terms) > MAX_ITEMS or len(patches) > MAX_ITEMS:
        _fail("E_PACK_LIMIT")
    return selected, terms, patches


def _binding(cue):
    return {"subtitle_id": cue.id, "start": cue.start, "end": cue.end,
            "source_sha256": _digest(cue.text)}


def validate_pack(pack, cues, language):
    """Validate the complete current source and bind confirmed quotes to exact cues."""
    language, terms, patches = _read(pack, language)
    cues = _cues(cues)
    active_patches = [p for p in patches if p["confirmed"]]
    _check_patches(cues, active_patches)
    patched_cues, _ = apply_source_patches(cues, pack)
    # Only our fully validated exact-span transformation can bind a new quote.
    binding_candidates = cues + [after for before, after in zip(cues, patched_cues)
                                 if before.text != after.text]
    normalized = {"schema_version": 1, "language": language, "terms": [],
                  "source_patches": [], "pending_terms": [], "pending_source_patches": [],
                  "structural_ok": True, "human_gold": False, "external_review_required": True}
    for item in terms:
        item.pop("bound_cues", None)
        item.pop("evidence_bound_cues", None)
        if not item["confirmed"]:
            normalized["pending_terms"].append(item)
            continue
        matches = [cue for cue in binding_candidates if _in_window(item, cue)
                   and _norm(item["source_quote"]) in _norm(cue.text)]
        if not matches:
            _fail("E_QUOTE_UNBOUND")
        item["bound_cues"] = [_binding(cue) for cue in matches]
        item["evidence_bound_cues"] = copy.deepcopy(item["bound_cues"])
        normalized["terms"].append(item)
    normalized["source_patches"] = [p for p in patches if p["confirmed"]]
    normalized["pending_source_patches"] = [p for p in patches if not p["confirmed"]]
    _check_patches(cues, normalized["source_patches"])
    # Check bound identities directly; do not reparse the pack for every cue.
    scoped_targets = {}
    for item in normalized["terms"]:
        for bound in item["bound_cues"]:
            key = (bound["subtitle_id"], bound["start"], bound["end"],
                   bound["source_sha256"], item["source"])
            if key in scoped_targets and scoped_targets[key] != item["target"]:
                _fail("E_TERM_CONFLICT")
            scoped_targets[key] = item["target"]
    return normalized


def rebind_terms_to_canonical(pack, canonical_cues, language):
    """Rebind verified evidence across coalescing/reindexing without widening its time.

    This consumes a pack validated against original cues. It never reapplies source
    patches; they remain historical records. Quotes that are no longer literal
    canonical substrings become pending, not guessed canonical aliases.
    """
    if not isinstance(pack, dict) or pack.get("structural_ok") is not True:
        _fail("E_REBIND_UNVALIDATED")
    language, terms, _ = _read(pack, language)
    canonical_cues = _cues(canonical_cues)
    output = copy.deepcopy(pack)
    output.update(language=language, terms=[], pending_terms=[],
                  human_gold=False, external_review_required=True)
    for item in terms:
        if not item["confirmed"]:
            output["pending_terms"].append(item)
            continue
        original_bindings = item.get("evidence_bound_cues", item.get("bound_cues"))
        if not isinstance(original_bindings, list) or not original_bindings:
            _fail("E_REBIND_UNVALIDATED")
        windows = []
        for bound in original_bindings:
            if (not isinstance(bound, dict)
                    or set(bound) != {"subtitle_id", "start", "end", "source_sha256"}
                    or type(bound["subtitle_id"]) is not int
                    or bound["subtitle_id"] < 1
                    or not isinstance(bound["source_sha256"], str)
                    or re.fullmatch(r"[0-9a-f]{64}", bound["source_sha256"]) is None):
                _fail("E_REBIND_UNVALIDATED")
            try:
                start, end = timestamp_to_ms(bound["start"]), timestamp_to_ms(bound["end"])
            except (ValueError, TypeError):
                _fail("E_REBIND_UNVALIDATED")
            if end <= start:
                _fail("E_REBIND_UNVALIDATED")
            windows.append((start, end))
        matches = []
        for cue in canonical_cues:
            start, end = timestamp_to_ms(cue.start), timestamp_to_ms(cue.end)
            overlaps_original = any(start < old_end and end > old_start
                                    for old_start, old_end in windows)
            if (overlaps_original and _in_window(item, cue)
                    and _norm(item["source_quote"]) in _norm(cue.text)
                    and _term_in_quote(item["source"], cue.text, language)):
                matches.append(cue)
        item["evidence_bound_cues"] = copy.deepcopy(original_bindings)
        item["bound_cues"] = [_binding(cue) for cue in matches]
        if matches:
            output["terms"].append(item)
        else:
            item["confirmed"] = False
            item["pending_reason"] = "canonical_quote_or_original_time_unmatched"
            output["pending_terms"].append(item)
    return output


def terms_for_cues(pack, cues, language):
    """Return only evidence actually bound to this current batch; never global aliases."""
    _, terms, _ = _read(pack, language)
    cues = _cues(cues)
    result = {}
    for item in terms:
        if not item["confirmed"]:
            continue
        for cue in cues:
            if not _in_window(item, cue) or _norm(item["source_quote"]) not in _norm(cue.text):
                continue
            if "bound_cues" in item and _binding(cue) not in item["bound_cues"]:
                continue
            source, target = item["source"], item["target"]
            if source in result and result[source] != target:
                _fail("E_TERM_CONFLICT")
            result[source] = target
    return result


def term_evidence_for_cues(pack, cues, language):
    """Export attested mappings per exact ID/version, never a batch-wide alias.

    The attestation still comes from the pack's reviewer, not from this validator.
    Binding checks prevent a claim for one scene/meaning leaking into another.
    """
    _, terms, _ = _read(pack, language)
    cues = _cues(cues)
    result = {cue.id: [] for cue in cues}
    for cue in cues:
        targets = {}
        binding = _binding(cue)
        for item in terms:
            if (not item['confirmed'] or not _in_window(item, cue)
                    or _norm(item['source_quote']) not in _norm(cue.text)
                    or binding not in item.get('bound_cues', [])):
                continue
            key = item['source'].casefold() if language == 'en' else item['source']
            if key in targets and targets[key] != item['target']:
                _fail('E_TERM_CONFLICT')
            targets[key] = item['target']
            result[cue.id].append({**binding,
                **{key: item[key] for key in ('source', 'target', 'source_quote',
                                               'evidence_quote', 'evidence_uri')},
                'authority': 'task_attested', 'human_gold': False})
    return result


def _check_patches(cues, patches):
    index = {cue.id: cue for cue in cues}
    ranges = {}
    for patch in patches:
        cue = index.get(patch["subtitle_id"])
        if cue is None or cue.text != patch["expected_source"]:
            _fail("E_PATCH_STALE")
        span = patch["source_span"]
        if cue.text.count(span) != 1:
            _fail("E_PATCH_SPAN")
        if span == patch["replacement"]:
            _fail("E_PATCH_NOOP")
        start = cue.text.index(span)
        end = start + len(span)
        for other_start, other_end in ranges.setdefault(cue.id, []):
            if start < other_end and end > other_start:
                _fail("E_PATCH_OVERLAP")
        ranges[cue.id].append((start, end))


def apply_source_patches(cues, pack):
    """Validate all patches first; return copied cues and replayable evidence records."""
    cues = _cues(cues)
    _, _, patches = _read(pack)
    patches = [p for p in patches if p["confirmed"]]
    _check_patches(cues, patches)
    fingerprint = pack_sha256(pack)
    output, records = [], []
    for cue in cues:
        current = cue.text
        active = sorted((p for p in patches if p["subtitle_id"] == cue.id),
                        key=lambda p: cue.text.index(p["source_span"]), reverse=True)
        for patch in active:
            before = current
            start = cue.text.index(patch["source_span"])
            end = start + len(patch["source_span"])
            current = current[:start] + patch["replacement"] + current[end:]
            records.append({"subtitle_id": cue.id, "start": cue.start, "end": cue.end,
                            "offset_start": start, "offset_end": end,
                            "source_span": patch["source_span"], "replacement": patch["replacement"],
                            "original_source_sha256": _digest(cue.text),
                            "before_sha256": _digest(before), "after_sha256": _digest(current),
                            "evidence_quote": patch["evidence_quote"],
                            "evidence_uri": patch["evidence_uri"],
                            "pack_sha256": fingerprint, "human_gold": False})
        output.append(replace(cue, text=current))
    return output, records


def write_task_source(path, cues, pack, *, raw_path=None):
    """Atomically create a new task-source.srt; existing outputs/raw files are refused."""
    path = Path(path)
    if path.name != "task-source.srt":
        _fail("E_OUTPUT_NAME")
    if raw_path is not None and path.resolve() == Path(raw_path).resolve():
        _fail("E_OUTPUT_RAW")
    if path.exists():
        _fail("E_OUTPUT_EXISTS")
    new_cues, records = apply_source_patches(cues, pack)  # Before creating any output.
    if not path.parent.is_dir():
        _fail("E_OUTPUT_PARENT")
    descriptor, temporary = tempfile.mkstemp(prefix=".task-source-", suffix=".srt", dir=path.parent)
    os.close(descriptor)
    try:
        save_srt(temporary, new_cues)
        with open(temporary, "r+b") as handle:
            os.fsync(handle.fileno())
        try:
            # Publish the completed file without replacing a competing writer.
            if os.name == "nt":
                Path(temporary).rename(path)
            else:
                os.link(temporary, path)
        except FileExistsError:
            _fail("E_OUTPUT_EXISTS")
    finally:
        Path(temporary).unlink(missing_ok=True)
    return records
