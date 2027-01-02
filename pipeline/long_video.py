"""Long-video subtitle workflow with durable, independently resumable stages.

The first English SRT owns the timeline. The second English SRT is supporting
evidence. Round 1 translates the complete union; Round 2 only revisits
deterministically selected risks and never overwrites the Round 1 artifact.
"""
from __future__ import annotations

import argparse
import difflib
import hashlib
import json
import logging
import os
import queue
import re
import shutil
import signal
import subprocess
import sys
import threading
import time
from dataclasses import asdict
from pathlib import Path

from pipeline.candidates import (
    SourceCandidate,
    _OverlapIndex,
    build_source_union,
    preferred_source_text,
    union_to_subtitles,
)
from pipeline.config import Config
from pipeline.main import (
    _aggregate_request_observations, _capture_request_observation,
    _previous_request_metrics, _request_metrics, _request_observation_marker,
    _summarize_manifest_with_requests,
)
from pipeline.languages import normalize_language_pair
from pipeline.local_transcribe import build_windows
from pipeline.parser.srt_parser import Subtitle, parse_srt, save_srt, timestamp_to_ms, ms_to_timestamp
from pipeline.preprocess.cue_classifier import CueClass, classify_cue
from pipeline.preprocess.music import load_music_detector, strip_music_annotations
from pipeline.pipeline_manifest import (
    MANIFEST_STORAGE_CHOICES,
    manifest_storage_for_job,
    read_manifest_snapshot,
    PipelineCancelled,
    create_manifest,
    file_sha256,
    load_manifest,
    partial_batch_results,
    save_manifest,
    set_batch,
    successful_batch_results,
    summarize_manifest_metrics,
    validate_resume,
    raise_if_cancelled,
)
from pipeline.risk_queue import (
    AUTOMATIC_REVIEW_REASONS,
    _has_english_residue,
    _is_incomplete_fragment,
    _numbers,
    _requires_condition_review,
    _semantic_marker_issues,
    build_risk_queue,
)
from pipeline.risk_queue_store import (
    ensure_review_state,
    load_generated_risks,
    load_round2_results,
    merge_risk_views,
    save_generated_risks,
    save_round2_results,
)
from pipeline.safe_errors import public_error_fields
from pipeline.translation_diagnostics import TranslationIncompleteError
from pipeline.translate.llm import (
    LLMAPIError,
    LLMTransientError,
    create_translator,
    thinking_policy_report,
)

PROJECT_ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(PROJECT_ROOT))
log = logging.getLogger("long_video")

logging.basicConfig(
    level=logging.INFO,
    format="%(asctime)s [%(levelname)s] %(message)s",
    datefmt="%H:%M:%S",
)

ROUND_TWO_BATCH_SIZE = 8
ROUND_TWO_SCHEMA = "subtitle-decisions-v7"
ROUND_TWO_CONFIDENCE_THRESHOLD = 0.85
# 高置信阈值：≥0.95 的修正视为"有把握的证据驱动修复"，跳过相似度
# 硬拒绝与启发式误报检查（JA gl8vjOL1xWI 实证：0.97-0.98 的正确修复
# 曾被 excessive_rewrite 误拒）。
ROUND_TWO_CONFIDENCE_THRESHOLD_HIGH = 0.95


def _load_glossary(game: str, data_dir: str = None,
                   source_language: str = "en") -> dict[str, str]:
    from pipeline.preprocess.glossary import load_glossary_db

    database = load_glossary_db(data_dir)
    return {
        item["english"]: item["chinese"]
        for item in database.list_all(game=game, source_language=source_language)
    }


def _load_review_glossary(
    game: str,
    data_dir: str = None,
    source_language: str = "en",
) -> dict[str, str]:
    """Return only proper/fixed terms suitable for deterministic QA."""
    from pipeline.preprocess.glossary import load_glossary_db

    strict_categories = {
        "character", "story_character", "character_alias",
        "location", "faction", "company", "enemy", "lore", "echo",
        "element",
    }
    strict_system_terms = {
        "Echo", "Lament", "Resonator", "Tacet Mark",
        "Waveworn Phenomenon",
    }
    result = {}
    for item in load_glossary_db(data_dir).list_all(
        game=game, source_language=source_language,
    ):
        if (
            item.get("category") in strict_categories
            or (
                item.get("category") == "system"
                and item.get("english") in strict_system_terms
            )
        ):
            result[item["english"]] = item["chinese"]
    return result


def _load_person_glossary(
    game: str,
    data_dir: str = None,
    source_language: str = "en",
) -> dict[str, str]:
    """Return names that always need explicit human confirmation."""
    from pipeline.preprocess.glossary import load_glossary_db

    person_categories = {
        "character", "story_character", "character_alias",
        "external_character",
    }
    return {
        item["english"]: item["chinese"]
        for item in load_glossary_db(data_dir).list_all(
            game=game, source_language=source_language,
        )
        if item.get("category") in person_categories
    }


def _all_source_risk_evidence(candidates) -> str:
    """Join every usable transcript variant for source-matched QA hints."""
    evidence = []
    seen = set()
    for candidate in candidates:
        for source in (
            preferred_source_text(candidate),
            candidate.primary_evidence,
            candidate.secondary_evidence,
        ):
            value = str(source or "").strip()
            if value and value not in seen:
                evidence.append(value)
                seen.add(value)
    return "\n".join(evidence)


_all_english_risk_evidence = _all_source_risk_evidence


_ALIAS_REGEX_MARKERS = re.compile(r"[\[\](){}.*+?^$|/]")


def _source_matches_alias(source_text: str, alias: str,
                          source_language: str = "en") -> bool:
    if _ALIAS_REGEX_MARKERS.search(alias):
        try:
            return re.search(alias, source_text, re.IGNORECASE) is not None
        except re.error:
            return False
    if source_language in {"ja", "ko"}:
        return alias in source_text
    return _term_is_present(source_text, alias)


def _source_matched_person_aliases(
    person_glossary: dict[str, str],
    source_text: str,
    data_dir: str = None,
    source_language: str = "en",
) -> dict[str, str]:
    """Expose only reliable, source-seen aliases for mandatory name review."""
    alias_path = Path(data_dir or (PROJECT_ROOT / "data")) / "alias.json"
    if not source_text.strip() or not alias_path.is_file():
        return {}
    try:
        raw_aliases = json.loads(alias_path.read_text(encoding="utf-8"))
    except (OSError, ValueError):
        return {}
    if not isinstance(raw_aliases, dict):
        return {}

    known_people = {
        str(english).strip().casefold(): chinese
        for english, chinese in person_glossary.items()
        if str(english).strip() and str(chinese).strip()
    }
    matched = {}
    for alias, canonical_name in raw_aliases.items():
        alias_text = str(alias).strip()
        chinese = known_people.get(str(canonical_name).strip().casefold())
        if alias_text and chinese and _source_matches_alias(
            source_text, alias_text, source_language,
        ):
            matched[alias_text] = chinese
    return matched


def _add_fuzzy_name_hints(
    glossary: dict[str, str],
    source_text: str,
    game: str,
    data_dir: str = None,
    source_language: str = "en",
) -> dict[str, str]:
    """Add only source-matched aliases; never inject the full alias universe."""
    from pipeline.preprocess.glossary import load_glossary_db

    if not source_text.strip():
        return glossary
    database = load_glossary_db(data_dir)
    extracted = database.extract_from_text(
        source_text, game=game, source_language=source_language,
    )
    official_terms = {
        str(item["english"]).casefold()
        for item in database.list_all(game=game, source_language=source_language)
    }
    strict_terms = {term.casefold() for term in glossary}
    matched = {
        term: chinese
        for term, chinese in extracted.items()
        if (
            term.casefold() in strict_terms
            or term.casefold() not in official_terms
        )
    }
    # The shipped ASR typo list is English-only.  Do not apply its regexes to
    # Japanese text, where accidental Latin matching would mix evidence.
    if source_language != "en":
        return {**glossary, **matched}
    tricky_path = Path(data_dir or (PROJECT_ROOT / "data")) / "tricky_terms.json"
    if tricky_path.is_file():
        try:
            tricky_terms = json.loads(tricky_path.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            tricky_terms = []
        for item in tricky_terms:
            pattern = str(item.get("pattern", "")).strip()
            if item.get("hard", True) is False:
                for existing in list(matched):
                    if existing.casefold() == pattern.casefold():
                        matched.pop(existing, None)
                continue
            chinese = str(item.get("correct", "")).strip()
            escaped_pattern = re.escape(pattern).replace(r"\ ", r"\s+")
            if (
                pattern
                and chinese
                and re.search(
                    rf"(?<![A-Za-z0-9]){escaped_pattern}(?![A-Za-z0-9])",
                    source_text,
                    re.IGNORECASE,
                )
            ):
                matched[pattern] = chinese
    return {**glossary, **matched}


def _stage_paths(output: str, source_language: str = "en") -> dict[str, str]:
    """Return stable artifact names without changing the public final filename."""
    target = Path(output)
    if target.name.endswith(".zh.srt"):
        base_name = target.name[:-len(".zh.srt")]
        round1 = target.with_name(f"{base_name}.round1.zh.srt")
        round2 = target.with_name(f"{base_name}.round2.zh.srt")
    else:
        round1 = target.with_name(f"{target.stem}.round1{target.suffix}")
        round2 = target.with_name(f"{target.stem}.round2{target.suffix}")
    legacy_prefix = str(target.with_suffix(""))
    return {
        "final": str(target),
        "round1": str(round1),
        "round1_translation": str(round1) + ".translated-only.srt",
        "round2": str(round2),
        "round1_manifest": str(round1) + ".manifest.json",
        "round2_manifest": str(round2) + ".manifest.json",
        "union": legacy_prefix + f".{source_language}.union.final.srt",
        "translation_input": legacy_prefix + f".{source_language}.translate.srt",
        "display_map": legacy_prefix + ".display-map.json",
        "risk_generated": legacy_prefix + ".risk.generated.json",
        "round2_results": legacy_prefix + ".round2.results.json",
        "review_state": legacy_prefix + ".review-state.json",
        "metrics": legacy_prefix + ".pipeline.metrics.json",
        "evidence_dir": legacy_prefix + ".evidence",
        "reconstruction_trace": legacy_prefix + ".reconstruction.json",
    }


def _publish_final(
    source: str, destination: str, display_map: str | None = None,
    *, allow_source_residue: bool = False, media_end_ms: int | None = None, review_items=None,
    display_layout="legacy", protected_terms=(),
) -> None:
    """Atomically publish a cleaned final while preserving stage files."""
    destination_path = Path(destination)
    destination_path.parent.mkdir(parents=True, exist_ok=True)
    temporary = destination_path.with_suffix(destination_path.suffix + ".tmp")
    mapping = None
    if display_map and Path(display_map).is_file():
        mapping = json.loads(Path(display_map).read_text(encoding="utf-8"))
        if not isinstance(mapping, dict):
            raise ValueError('Invalid display mapping')
    from pipeline.display_cues import render_final_subtitles
    semantic = parse_srt(source)
    if review_items is not None:
        from pipeline.postprocess.validate import check_review_residue
        allow_source_residue = check_review_residue(semantic, review_items)
    subtitles = render_final_subtitles(
        semantic, mapping, media_end_ms=media_end_ms, layout=display_layout,
        protected_terms=protected_terms)
    from pipeline.postprocess.validate import validate_display_cues
    validate_display_cues(
        subtitles, allow_source_residue=allow_source_residue,
        video_duration_ms=media_end_ms,
    )
    save_srt(str(temporary), subtitles)
    os.replace(temporary, destination_path)


def _union_cache_fingerprint(primary_path, secondary_path, source_language,
                             data_dir=None, video_context=None):
    # Hash only source code and known translation data inputs, never job secrets.
    paths = [Path(primary_path), Path(secondary_path)]
    paths.extend(sorted((PROJECT_ROOT / "pipeline").rglob("*.py")))
    paths.append(PROJECT_ROOT / 'tools/source_cache_compat.py')
    for root in sorted({Path(Config.DATA_DIR).resolve(), Path(data_dir or Config.DATA_DIR).resolve(),
                        (PROJECT_ROOT / "pipeline/data").resolve()}, key=str):
        for name in (
            "asr_corrections.json", "asr_corrections_en.json", "glossary.db",
            "glossary.db-wal", "alias.json", "term_supplements.json",
            f"{source_language}_person_terms.json", "translation_memory.json",
            "translation_memory.csv", "contextual_term_senses.json",
        ):
            paths.append(root / name)
        if source_language == "ja":
            paths.append(root / "ja_place_terms.json")
    digest = hashlib.sha256()
    for path in paths:
        digest.update(str(path.resolve()).encode("utf-8"))
        digest.update(file_sha256(str(path)).encode("ascii") if path.is_file() else b"missing")
    context = video_context or {}
    digest.update(json.dumps({
        "version": 2, "source_language": source_language,
        **({"word_segmentation":"word-v1"} if context.get("word_segmentation") == "word-v1" else {}),
        "clip_start_ms": context.get("clip_start_ms", 0),
        "clip_end_ms": context.get("clip_end_ms"),
        "task_evidence_sha256": context.get("task_evidence_sha256"),
    }, sort_keys=True).encode("utf-8"))
    return digest.hexdigest()


def _manifest_has_paid_work(manifest: dict) -> bool:
    """Treat saved results and evidence of dispatched requests as frozen work."""
    batches = manifest.get('batches')
    if manifest.get("preflight_pending") or any(
            isinstance(batch, dict) and batch.get("dispatch_pending")
            for batch in (batches or {}).values()):
        return True
    if isinstance(batches, dict) and (not batches or any(
            isinstance(batch, dict) and batch.get('state') != 'pending' for batch in batches.values())):
        # Old throttled writers could crash after a send and before its first
        # batch reached disk. Absence of accounting cannot prove no payment.
        return True
    def observed(node):
        if not isinstance(node, dict):
            return False
        for key, value in node.items():
            if key in {"results", "request_observations"} and value:
                return True
            if key in {"attempts", "response_attempts", "logical_calls", "observed_calls",
                       "total_api_calls", "api_calls_total"}:
                if type(value) not in {int, float} or not value >= 0:
                    raise ValueError("Unknown request counter")
                if value > 0:
                    return True
            if key in {"tokens_in", "tokens_out", "cost"}:
                if isinstance(value, (int, float)) and value > 0:
                    return True
            if isinstance(value, dict) and observed(value):
                return True
        return False
    return observed(manifest)


def _validate_paid_source_resume(paths, primary_path, secondary_path, source_language,
                                 data_dir=None, video_context=None) -> bool:
    """Validate frozen paid inputs before any preparation artifact is rewritten.

    Legacy jobs have no full source policy snapshot. Only a complete matching
    cache may continue; a cache miss cannot authorize rebuilding paid inputs.
    """
    frozen_error = ("付费任务的源输入已冻结，准备缓存或输入版本不匹配；"
                    "请用原快照续跑，或新建任务。")
    manifests = []
    observed = {}
    try:
        manifest_paths = [(key, Path(paths[key])) for key in ("round1_manifest", "round2_manifest")]
        # Round 2 workers persist paid partials before the combined checkpoint.
        round_two_path = Path(paths["round2_manifest"])
        manifest_paths.extend(("round2_manifest", path) for path in
                              round_two_path.parent.glob(round_two_path.name + ".part-*")
                              if re.fullmatch(re.escape(round_two_path.name) + r"\.part-\d+", path.name))
        for key, path in manifest_paths:
            if path.exists():
                # Freeze the exact WAL generation + bytes that supplied these
                # batches, not just the (potentially stale) checkpoint.
                document = read_manifest_snapshot(
                    path, observed=observed, allow_journal=key == "round1_manifest")
                if (not isinstance(document, dict) or document.get("schema_version") != 1
                        or not isinstance(document.get("options"), dict)
                        or not isinstance(document.get("input"), dict)
                        or not isinstance(document["input"].get("sha256"), str)
                        or not document["input"]["sha256"]
                        or not isinstance(document.get("batches"), dict)):
                    raise ValueError("Invalid manifest")
                if document.get("status", "running") not in {
                    "running", "completed", "cancelled", "failed", "partial",
                }:
                    raise ValueError("Unknown manifest status")
                for batch in document["batches"].values():
                    if (not isinstance(batch, dict)
                            or batch.get("state") not in {"pending", "running", "success", "failed"}
                            or not isinstance(batch.get("results", []), list)
                            or not isinstance(batch.get("metrics", {}), dict)):
                        raise ValueError("Unknown manifest batch")
                    metrics = batch.get("metrics", {})
                    if (not isinstance(metrics.get("request_observations", []), list)
                            or not isinstance(metrics.get("request_stats", {}), dict)):
                        raise ValueError("Unknown request accounting")
                manifests.append((key, document))
        paid = [(key, document) for key, document in manifests
                if _manifest_has_paid_work(document)]
        if not paid:
            # Source preparation artifacts alone are reproducible unpaid work.
            # Translations, reconstruction traces and worker checkpoints cannot
            # prove that restarting from scratch would avoid duplicate requests.
            orphan_keys = ("round1_translation", "round1", "round2", "round2_results", "final", "reconstruction_trace")
            if (any(Path(paths[key]).exists() for key in orphan_keys)
                    or any(path != Path(paths[key]) for key, path in manifest_paths)):
                raise ValueError("Orphan outputs have unknown request history")
            return False
        if not any(key == "round1_manifest" and _manifest_has_paid_work(document)
                   for key, document in manifests):
            raise ValueError("Paid later stage has no Round 1 checkpoint")
        cache_path = Path(paths['union'] + '.prepare-cache.json')
        raw = cache_path.read_bytes()
        observed[str(cache_path)] = hashlib.sha256(raw).hexdigest()
        cached = json.loads(raw.decode('utf-8'))
        fingerprint = _union_cache_fingerprint(primary_path, secondary_path,
                                               source_language, data_dir, video_context)
        required = [paths["union"], paths["union"] + ".source-changes.json", paths["display_map"]]
        from tools.source_cache_compat import cache_matches, FrozenSourceProof
        compatibility_args = dict(root=PROJECT_ROOT, config_data_dir=Config.DATA_DIR,
                                  data_dir=data_dir, video_context=video_context)
        if not cache_matches(cached, fingerprint, primary_path, secondary_path, source_language, **compatibility_args):
            raise ValueError("Preparation fingerprint changed")
        from pipeline.reconstruction_binding import validate_binding
        validate_binding(cached, paths, source_language)
        outputs = cached["outputs"]
        if not all(path in outputs for path in required):
            raise ValueError("Incomplete preparation outputs")
        if not all(Path(path).is_file() and file_sha256(path) == digest
                   for path, digest in outputs.items()):
            raise ValueError("Preparation output changed")
        # _write_union must be able to restore this cache instead of rebuilding.
        if not isinstance(cached["candidates"], list):
            raise ValueError("Invalid preparation candidates")
        for item in cached["candidates"]:
            SourceCandidate(**item)
        if any(type(cached[key]) is not int or cached[key] < 0
               for key in ("primary_count", "secondary_count")):
            raise ValueError("Invalid preparation counts")
        paid_inputs = {}
        for key, document in paid:
            expected_input = (paths["translation_input"] if source_language == "en"
                              else paths["union"]) if key == "round1_manifest" else paths["round1"]
            if file_sha256(expected_input) != document["input"]["sha256"]:
                raise ValueError("Paid manifest source changed")
            paid_inputs[expected_input] = document["input"]["sha256"]
        if source_language == "en":
            _prepare_en_translation_input(paths["union"], paths["translation_input"],
                                          data_dir=data_dir, preserve_existing=True)
        proof = FrozenSourceProof.capture(PROJECT_ROOT, Config.DATA_DIR, data_dir, source_language,
            [primary_path, secondary_path, *outputs, *observed, *paid_inputs,
             *([Path(data_dir or Config.DATA_DIR) / "ja_place_terms.json"] if source_language == "ja" else []),
             paths['round1_manifest'], paths['round2_manifest']],
            {**outputs, **observed, **paid_inputs}, part_manifest_base=paths['round2_manifest'])
        if not cache_matches(cached, _union_cache_fingerprint(primary_path, secondary_path,
                source_language, data_dir, video_context), primary_path, secondary_path,
                source_language, **compatibility_args):
            raise ValueError('Preparation changed during validation')
        proof.validate()
        return proof
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as error:
        raise ValueError(frozen_error) from error


def _write_union(
    primary_path: str, secondary_path: str, union_path: str,
    source_language: str = "en", display_map_path: str | None = None,
    *, resume: bool = False, data_dir: str | None = None,
    video_context: dict | None = None,
    frozen_paid_source: bool = False,
):
    from pipeline.preprocess.asr_normalize import (
        load_asr_corrections, normalize_asr_text, scoped_corrections,
    )
    from pipeline.preprocess.dedupe import (
        coalesce_micro_cues, coalesce_semantic_cues, repair_rolling_overlaps,
    )
    from pipeline.source_change_audit import build_source_change_record
    preparation_started = time.monotonic()
    from tools.source_cache_compat import cache_matches, FrozenSourceProof
    if isinstance(frozen_paid_source, FrozenSourceProof):
        frozen_paid_source.validate()
    cache_path = union_path + ".prepare-cache.json"
    cache_fingerprint = _union_cache_fingerprint(
        primary_path, secondary_path, source_language, data_dir, video_context,
    )
    if resume and Path(cache_path).exists():
        try:
            cached = (frozen_paid_source.read_cache(cache_path)
                      if isinstance(frozen_paid_source, FrozenSourceProof)
                      else json.loads(Path(cache_path).read_text(encoding="utf-8")))
            output_paths = [union_path, union_path + ".source-changes.json"]
            if display_map_path:
                output_paths.append(display_map_path)
            if (cache_matches(cached, cache_fingerprint, primary_path, secondary_path, source_language,
                    root=PROJECT_ROOT, config_data_dir=Config.DATA_DIR, data_dir=data_dir, video_context=video_context)
                    and all(path in cached["outputs"] for path in output_paths)
                    and all(Path(path).is_file() and value == file_sha256(path)
                            for path, value in cached["outputs"].items())):
                candidates = [SourceCandidate(**item) for item in cached["candidates"]]
                if isinstance(frozen_paid_source, FrozenSourceProof):
                    frozen_paid_source.validate()
                log.info("Union preparation cache hit: %d entries in %.3fs",
                         len(candidates), time.monotonic() - preparation_started)
                return candidates, cached["primary_count"], cached["secondary_count"]
        except (OSError, ValueError, TypeError, KeyError, AttributeError):
            log.info("Union preparation cache unavailable%s",
                     "; paid source remains frozen" if frozen_paid_source else "; rebuilding")
    if frozen_paid_source:
        # A cache may disappear or change after the early read-only guard.
        # No fallback may overwrite inputs that already incurred requests.
        raise ValueError("付费任务的源输入已冻结，缓存已变化；请用原快照续跑，或新建任务。")
    source_changes = []
    input_fingerprints = {name: {"name": Path(path).name,
        "sha256": hashlib.sha256(Path(path).read_bytes()).hexdigest()}
        for name, path in (("primary", primary_path), ("secondary", secondary_path))}

    # ASR 听错归一化：YouTube 自动字幕/Whisper 的人名术语变体先修正
    # 为标准形式（如 데미야/데니야 → 데니아），再进入滚动重叠修复与
    # 语义合并，保证术语匹配与翻译输入一致（data/asr_corrections.json）。
    word_bound = source_language == "en" and (video_context or {}).get("word_segmentation") == "word-v1"
    raw_primary = parse_srt(primary_path)
    if not word_bound:
        raw_primary = repair_rolling_overlaps(raw_primary, source_language=source_language)
    raw_secondary = repair_rolling_overlaps(
        parse_srt(secondary_path), source_language=source_language,
    )
    source_data = data_dir or Config.DATA_DIR
    table = "asr_corrections_en.json" if source_language == "en" else "asr_corrections.json"
    corrections = scoped_corrections(load_asr_corrections(
        path=os.path.join(source_data, table), source_language=source_language,
    ), source_language)
    for source_name, subtitles in (("primary", raw_primary), ("secondary", raw_secondary)):
        for subtitle in subtitles:
            before = subtitle.text
            subtitle.text = normalize_asr_text(before, corrections)
            if subtitle.text != before:
                record = build_source_change_record(
                    before, subtitle.text, cue_id=subtitle.id,
                    stage=f"asr_normalize_{source_name}", rule="configured-asr-correction",
                    evidence="configured-correction-table")
                record.update(cue_space=f"{source_name}_post_rolling_repair",
                              start=subtitle.start, end=subtitle.end)
                source_changes.append(record)
    # YouTube 滚动窗口文本去重（Step 1: 合并相似窗口取更长版本;
    # Step 2: 修剪开头重复）——防止 coalesce_semantic_cues 拼接时
    # 产生重复文本，传染到最终翻译。
    from pipeline.preprocess.dedupe import dedupe_youtube_subs
    if word_bound:
        primary = raw_primary
        # word-v1 keeps primary at sentence granularity; keep secondary at
        # Whisper's natural cue granularity so multi-sentence coalescing does
        # not let an earlier primary consume an adjacent cue's Whisper evidence.
        secondary = coalesce_micro_cues(raw_secondary)
    else:
        raw_primary = dedupe_youtube_subs(raw_primary, source_language=source_language)
        primary = coalesce_semantic_cues(
            coalesce_micro_cues(raw_primary), source_language=source_language,
        )
        secondary = coalesce_semantic_cues(
            coalesce_micro_cues(raw_secondary), source_language=source_language,
        )
    candidates = build_source_union(
        primary, secondary, source_language=source_language,
        primary_source="primary", secondary_source="secondary",
    )
    if source_language == "ko" and raw_secondary:
        from pipeline.preprocess.korean_overlap import align_timed_replies
        candidates = align_timed_replies(candidates, raw_secondary)
    Path(union_path).parent.mkdir(parents=True, exist_ok=True)
    if source_language == "en":
        # The legacy English selector intentionally rejects pure CJK.  Mixed
        # subtitle jobs need those rows preserved until cue classification.
        union_subtitles = []
        for index, candidate in enumerate(candidates, start=1):
            text = (
                preferred_source_text(candidate)
                or candidate.primary_evidence.strip()
                or candidate.secondary_evidence.strip()
            )
            if text:
                union_subtitles.append(Subtitle(
                    index, candidate.start, candidate.end, text,
                ))
    else:
        union_subtitles = union_to_subtitles(candidates)
    if source_language == "en":
        from pipeline.preprocess.en_entity_normalize import snapshot_normalizer, _load_en_glossary, _glossary_revision
        from pipeline.preprocess.dual_source_glossary import (
            load_entity_glossary_terms,
            reconcile_en_dual_source_glossary,
        )
        normalize_en_entities = snapshot_normalizer(source_data)
        en_entity_terms = load_entity_glossary_terms(source_data, "en")
        en_all_glossary_lower = frozenset(
            term.casefold()
            for term in _load_en_glossary(
                os.path.abspath(source_data), _glossary_revision(os.path.abspath(source_data))
            )
        )
        candidate_by_time = {(item.start, item.end): item for item in candidates}
        prev_secondary_text = ""
        for subtitle in union_subtitles:
            before = subtitle.text
            normalized = normalize_en_entities(before)
            if normalized.events:
                record = build_source_change_record(
                    before, normalized.text, cue_id=subtitle.id,
                    stage="en_entity_normalize", events=normalized.events)
                record.update(cue_space="union", start=subtitle.start, end=subtitle.end)
                source_changes.append(record)
            subtitle.text = normalized.text
            candidate = candidate_by_time.get((subtitle.start, subtitle.end))
            if (
                candidate is not None
                and candidate.primary_evidence
                and (candidate.secondary_evidence or prev_secondary_text)
                and en_entity_terms
            ):
                reconciled_text, dual_events = reconcile_en_dual_source_glossary(
                    subtitle.text,
                    candidate.secondary_evidence,
                    entity_terms=en_entity_terms,
                    all_glossary_lower=en_all_glossary_lower,
                    normalize_en_fn=normalize_en_entities,
                    neighbor_secondary_text=prev_secondary_text,
                )
                if dual_events:
                    record = build_source_change_record(
                        subtitle.text, reconciled_text, cue_id=subtitle.id,
                        stage="en_dual_source_glossary", events=dual_events)
                    record.update(cue_space="union", start=subtitle.start, end=subtitle.end)
                    source_changes.append(record)
                    subtitle.text = reconciled_text
                    if "text_conflict" not in (candidate.flags or ()):
                        candidate.flags = [*(candidate.flags or []), "text_conflict"]
            if candidate is not None:
                candidate.canonical_source_text = subtitle.text
                prev_secondary_text = candidate.secondary_evidence or ""
            else:
                prev_secondary_text = ""
    # ja/ko：逐句证据仲裁 → canonical 覆盖 union 文本（en 保持旧链路）
    arbitrated = {}
    if source_language in {"ja", "ko"}:
        from pipeline.preprocess.source_arbitration import arbitrate_candidates
        arbitrated = arbitrate_candidates(
            candidates, source_language=source_language,
            data_dir=source_data,
        )
        if arbitrated:
            by_time = {
                (unit.start_ms, unit.end_ms): unit
                for unit in arbitrated.values()
            }
            for sub in union_subtitles:
                unit = by_time.get((
                    timestamp_to_ms(sub.start), timestamp_to_ms(sub.end),
                ))
                if unit and unit.canonical_source_text:
                    sub.text = unit.canonical_source_text
    # Never publish a mix of two revisions if task inputs changed during preparation.
    if cache_fingerprint != _union_cache_fingerprint(
        primary_path, secondary_path, source_language, data_dir, video_context,
    ):
        raise ValueError("原文或词表快照在准备期间发生变化，请重新准备任务。")
    if arbitrated:
        _atomic_json(
            union_path + ".arbitration.json",
            {key: asdict(unit) for key, unit in arbitrated.items()},
        )
    union_target = Path(union_path)
    union_temp = union_target.with_suffix(union_target.suffix + ".tmp")
    try:
        save_srt(str(union_temp), union_subtitles)
        union_digest = hashlib.sha256(union_temp.read_bytes()).hexdigest()
        os.replace(union_temp, union_target)
    finally:
        union_temp.unlink(missing_ok=True)
    _atomic_json(union_path + ".source-changes.json", {
        "version": 1, "source_language": source_language,
        "en_entity_policy": "evidence-and-exact-split-v2" if source_language == "en" else None,
        "binding_stage": "pre_reconstruction_union",
        "inputs": input_fingerprints, "union_sha256": union_digest,
        "records": source_changes,
        "applied_count": sum(record.get("applied_count", 0) for record in source_changes),
        "rejected_count": sum(record.get("rejected_count", 0) for record in source_changes),
    })
    if display_map_path:
        mapping: dict[str, list[dict[str, str]]] = {}
        primary_timing = _OverlapIndex(raw_primary)
        secondary_timing = _OverlapIndex(raw_secondary)
        output_index = 0
        # M-04 (2026-08-11): display timing 不再永远硬选 primary。
        # ja/ko 仲裁选中 secondary 为 canonical 时（source_decision 为
        # secondary/single_secondary），时间窗与 spans 取自 secondary
        # 证据自身时间轴（Whisper 时间通常更准）；否则仍用 primary。
        for candidate in candidates:
            selected_text = preferred_source_text(candidate)
            if source_language == "en":
                selected_text = (
                    selected_text
                    or candidate.primary_evidence.strip()
                    or candidate.secondary_evidence.strip()
                )
            if not selected_text:
                continue
            output_index += 1
            use_secondary_timing = False
            if source_language in {"ja", "ko"} and candidate.secondary_start:
                unit = arbitrated.get(candidate.key)
                if unit is not None and unit.source_decision in (
                    "secondary", "single_secondary",
                ):
                    use_secondary_timing = True
            if "timed_overlap" in (candidate.flags or ()):
                use_secondary_timing = True
            if use_secondary_timing:
                timing = secondary_timing
                start_ms = timestamp_to_ms(candidate.secondary_start)
                end_ms = timestamp_to_ms(candidate.secondary_end)
            else:
                timing = primary_timing if candidate.primary_evidence else secondary_timing
                start_ms = timestamp_to_ms(candidate.start)
                end_ms = timestamp_to_ms(candidate.end)
            spans = timing.spans(start_ms, end_ms)
            mapping[str(output_index)] = spans or [{
                "start": ms_to_timestamp(start_ms),
                "end": ms_to_timestamp(end_ms),
            }]
        _atomic_json(display_map_path, mapping)
    output_paths = [union_path, union_path + ".source-changes.json"]
    if display_map_path:
        output_paths.append(display_map_path)
    arbitration_path = union_path + ".arbitration.json"
    if arbitrated:
        output_paths.append(arbitration_path)
    _atomic_json(cache_path, {
        "version": 1, "fingerprint": cache_fingerprint,
        "fingerprint_algorithm": "ordered-full-inputs-v2",
        "en_entity_policy": "evidence-and-exact-split-v2" if source_language == "en" else None,
        "outputs": {path: file_sha256(path) for path in output_paths},
        "candidates": [asdict(candidate) for candidate in candidates],
        "primary_count": len(raw_primary), "secondary_count": len(raw_secondary),
        "preparation_seconds": round(time.monotonic() - preparation_started, 3),
    })
    log.info("Union preparation completed in %.3fs", time.monotonic() - preparation_started)
    return candidates, len(raw_primary), len(raw_secondary)


def _prepare_en_translation_input(
    union_path: str,
    translation_path: str,
    *,
    data_dir: str | None = None,
    preserve_existing: bool = False,
) -> dict[int, CueClass]:
    """Write only English cues to the Round 1 input and return all classes."""
    detector = load_music_detector(data_dir)
    subtitles = parse_srt(union_path)
    classes = {
        subtitle.id: classify_cue(
            subtitle.text,
            source_language="en",
            music_detector=detector,
        )
        for subtitle in subtitles
    }
    selected = [
            subtitle for subtitle in subtitles
            if classes[subtitle.id] in {
                CueClass.ENGLISH_REACTION, CueClass.MIXED,
            }
        ]
    if preserve_existing:
        if parse_srt(translation_path) != selected:
            raise ValueError("付费任务的源输入已冻结；请用原快照续跑，或新建任务。")
    else:
        save_srt(translation_path, selected)
    return classes


def _merge_en_classified_round1(
    union_path: str,
    translated_path: str | None,
    output_path: str,
    classes: dict[int, CueClass],
) -> None:
    """Restore bypassed cues around the translated English Round 1 output."""
    translated = (
        {item.id: item.text for item in parse_srt(translated_path)}
        if translated_path and Path(translated_path).is_file() else {}
    )
    merged = []
    for subtitle in parse_srt(union_path):
        cue_class = classes[subtitle.id]
        if cue_class in {
            CueClass.ENGLISH_REACTION, CueClass.MIXED,
        }:
            text = translated.get(subtitle.id, "")
        elif cue_class == CueClass.MUSIC_SFX:
            text = ""
        else:
            text = subtitle.text
        merged.append(type(subtitle)(
            subtitle.id, subtitle.start, subtitle.end, text,
        ))
    save_srt(output_path, merged)


def _merge_cue_classification_risks(
    risks,
    candidates,
    round1_subtitles,
    classes: dict[int, CueClass],
):
    """Replace automatic risks for bypassed cues with manual-only risks."""
    from pipeline.risk_queue import RiskItem

    manual_ids = {
        subtitle_id for subtitle_id, cue_class in classes.items()
        if cue_class in {CueClass.MIXED, CueClass.UNKNOWN}
    }
    bypass_ids = {
        subtitle_id for subtitle_id, cue_class in classes.items()
        if cue_class not in {
            CueClass.ENGLISH_REACTION, CueClass.MIXED,
        }
    }
    merged = [item for item in risks if int(item.subtitle_id) not in bypass_ids]
    candidate_by_time = {
        (candidate.start, candidate.end): candidate for candidate in candidates
    }
    for subtitle in round1_subtitles:
        if subtitle.id not in manual_ids:
            continue
        candidate = candidate_by_time.get((subtitle.start, subtitle.end))
        source_text = (
            (preferred_source_text(candidate) or subtitle.text)
            if candidate else subtitle.text
        )
        cue_class = classes[subtitle.id]
        primary = candidate.primary_evidence if candidate else source_text
        secondary = candidate.secondary_evidence if candidate else ""
        merged.append(RiskItem(
            key=f"cue-classification:{subtitle.id}|{subtitle.start}|{subtitle.end}",
            subtitle_id=subtitle.id,
            start=subtitle.start,
            end=subtitle.end,
            score=8,
            reasons=[f"cue_classification_{cue_class.value}"],
            english=source_text,
            capcut_en=primary,
            whisper_en=secondary,
            translated=subtitle.text,
            source_language="en",
            source_text=source_text,
            primary_evidence=primary,
            secondary_evidence=secondary,
            severity="high",
            review_required=True,
        ))
    return sorted(merged, key=lambda item: (-item.score, item.start, item.key))


def _term_is_present(text: str, term: str, source_language: str = "en") -> bool:
    if source_language in {"ja", "ko"}:
        return term in text
    if re.search(r"[A-Za-z0-9]", term):
        escaped_term = re.escape(term).replace(r"\ ", r"\s+")
        return re.search(
            rf"(?<![A-Za-z0-9]){escaped_term}(?![A-Za-z0-9])",
            text,
            re.IGNORECASE,
        ) is not None
    return term in text


def _relevant_glossary(items: list[dict], glossary: dict[str, str]) -> dict[str, str]:
    source = "\n".join(
        f"{item.get('source_text', item.get('english', ''))}\n"
        f"{item.get('primary_evidence', item.get('capcut_en', ''))}\n"
        f"{item.get('secondary_evidence', item.get('whisper_en', ''))}"
        for item in items
    )
    source_language = str(
        (items[0].get("source_language") if items else "en") or "en"
    )
    relevant = {
        english: chinese
        for english, chinese in glossary.items()
        if _term_is_present(source, english, source_language)
    }
    for item in items:
        for english, chinese in (item.get("term_hints") or {}).items():
            if english and chinese:
                relevant[str(english)] = str(chinese)
    return relevant


def _local_evidence_text(item: dict) -> str:
    if item.get("local_error"):
        return ""
    evidence_text = str(item.get("local_evidence_text", "")).strip()
    if evidence_text or not item.get("local_evidence"):
        return evidence_text
    try:
        return strip_music_annotations(" ".join(
            subtitle.text
            for subtitle in parse_srt(str(item["local_evidence"]))
        ))
    except (OSError, ValueError):
        return ""


from pipeline.translate.review_evidence import localized_review_prompt, validate_review_evidence, apply_review_patches


def _round_two_prompt(batch: list[dict], glossary: dict[str, str],
                      source_language: str = "en") -> str:
    payload = []
    for item in batch:
        payload.append({
            "id": int(item["subtitle_id"]),
            "source_language": source_language,
            "source_text": strip_music_annotations(str(
                item.get("source_text", item.get("english", ""))
            )),
            "english": strip_music_annotations(str(item.get("english", ""))),
            "primary_evidence": strip_music_annotations(str(
                item.get("primary_evidence", item.get("capcut_en", ""))
            )),
            "secondary_evidence": strip_music_annotations(str(
                item.get("secondary_evidence", item.get("whisper_en", ""))
            )),
            "local_audio_evidence": _local_evidence_text(item),
            "round1_chinese": strip_music_annotations(str(item.get("translated", ""))),
            "risk_reasons": item.get("reasons", []),
            "required_name_terms": item.get("term_hints") or {},
            "task_term_evidence": item.get("task_term_evidence") or [],
            "neighbor_before": item.get("neighbor_before") or {},
            "neighbor_after": item.get("neighbor_after") or {},
            "context_evidence": item.get("context_evidence") or {},
            "context_before": strip_music_annotations(
                str(item.get("context_before", ""))
            ),
            "context_after": strip_music_annotations(
                str(item.get("context_after", ""))
            ),
        })
    if source_language in {"ja", "ko"}:
        language_label = "日语" if source_language == "ja" else "韩语"
        # Raw ASR belongs to reconstruction and the human risk view.
        for row in payload:
            for field in ("primary_evidence", "secondary_evidence", "local_audio_evidence"):
                row.pop(field, None)
        language_rules = (
            "保留否定、条件、数字、专名、敬称和说话语气；不得把日语证据当作英语处理。"
            if source_language == "ja" else
            "保留否定、条件、数字、专名、敬语等级和说话语气；不得把韩语证据当作英语处理。"
        )
        return json.dumps(localized_review_prompt({
            "task": f"复核{language_label}到简体中文的 Reaction 字幕；只在明确{language_label}证据表明 Round 1 有误时做最小修正。",
            "rules": [
                f"source_text 是仲裁后的标准源文本（canonical），是翻译的唯一依据；primary_evidence 和 secondary_evidence 是两份独立{language_label} ASR 证据，仅供参考（advisory），不可替代 source_text。",
                f"禁止用 primary_evidence 或 secondary_evidence 覆盖 source_text 来重新选择翻译源；你的职责是检查中文是否忠于 source_text，不是重新仲裁双源。",
                "source_text 明显残缺或语义不通时，保守 keep 并降低 confidence，留给源重建或人工 unresolved；不得自行补全或重新选源。",
                "replace 必须给出 source_span，逐字引用 source_text 中支持本次修正的非空片段；reason 必须说明该片段与 Round 1 的具体错误。",
                language_rules,
                "已知人名必须逐条人工确认。人名正确时返回 keep，不得仅凭人名触发 replace。",
                "逐项检查 Round 1：漏译、多译、主语/宾语错误、否定翻反、疑问/反问错误、数字错误、人名/术语错误、虚构人名、语气不自然、生硬直译；有明确证据才 replace。",
                "risk_reasons 含 kana_residue 或 hangul_residue 时，keep 无法解决风险；仅有 canonical 证据时 replace。不得自行创造未知专名的中文音译，无法确定时保留人工 unresolved。",
                "不得引入 glossary 中不存在的新中文人名/地名（疑似幻觉实体）；无法判断时保守 keep 并降低 confidence。",
                "context_before 和 context_after 仅供理解，不得翻译到当前字幕。",
                "只允许 keep 或 replace；每个输入 id 必须返回一个结果，且不增删、合并或拆分 id。",
                f"Round 1 准确时 keep 且原样返回；replace 只能修正有明确{language_label}证据的错误。",
                "只返回 JSON 对象，不要 Markdown。",
            ],
            "output_schema": {
                "results": [{
                    "id": "integer matching input id",
                    "decision": "keep or replace",
                    "text": "non-empty Simplified Chinese subtitle",
                    "confidence": "number from 0 to 1",
                    "source_span": "verbatim non-empty span from source_text for replace; empty for keep",
                    "reason": "short Chinese justification citing canonical evidence and the Round 1 error",
                }]
            },
            "glossary": glossary,
            "items": payload,
        }), ensure_ascii=False, separators=(",", ":"))
    if source_language == "en":
        instructions = {
            "task": "复核英语到简体中文的 Reaction 字幕；只在明确 canonical English 证据表明 Round 1 有误时做最小修正。",
            "rules": [
                "source_text 是 canonical English（source of truth），是翻译和复核的唯一依据；primary_evidence 和 secondary_evidence 是 raw ASR，只提供 advisory diagnostic context，不得替代 source_text。",
                "禁止根据 primary_evidence、secondary_evidence 或其他上下文重新选择 source；Reviewer 不负责重新仲裁来源，也不得把 Round 1 当作草稿重新翻译整句。",
                "逐项检查 Round 1：omission、addition、negation、question、number、proper noun、terminology、subject-object、reaction intensity、literal-Chinese stiffness、hallucinated entity。",
                "以 Round 1 为锚，默认 KEEP（协议值为默认 keep）；含义、语气、数字和专名准确时，decision=keep 且 text 必须原样返回 Round 1。",
                "REPLACE 必须在 reason 中指出具体 canonical source span、对应的 Round 1 error、错误原因，并仅给出 minimal corrected translation；不能只写“翻译不自然”“优化表达”等空泛理由。",
                "replace 只能修正有明确 canonical English 和结构化 risk evidence 支持的错误，禁止为了润色改写正确内容。",
                "risk_reasons 中的 unknown_entity 或 hallucinated_entity 是 T7-C Entity Resolver 的风险证据；遇到这类证据必须更保守，禁止引入 glossary 或 required_name_terms 外的新中文人名、地名或专名，也不得自行音译。",
                "required_name_terms 只包含当前条已确认的人名或专名；普通动作短语不得按人名解释，例如 pulling for 表示抽角色，绝不是卜灵。",
                "risk_reasons 含 incomplete_fragment 时，可结合相邻上下文补足当前条被截断的语法成分，但不得重复翻译相邻条内容。",
                "context_before 和 context_after 仅供理解，不得翻译到当前 id，也不得增删、合并、拆分或改变 id。",
                "decision 只允许 keep 或 replace；results 必须逐一覆盖所有输入 items。",
                f"本次输入 {len(payload)} 条，results 也必须恰好 {len(payload)} 条。",
                "只返回 JSON 对象，不要 Markdown。",
            ],
            "output_schema": {
                "results": [{
                    "id": "integer, must exactly match an input id",
                    "decision": "keep or replace",
                    "text": "non-empty Simplified Chinese subtitle",
                    "confidence": "number from 0 to 1",
                    "reason": "short Chinese justification citing canonical English evidence",
                }]
            },
            "glossary": glossary,
            "items": payload,
        }
        return json.dumps(
            localized_review_prompt(instructions), ensure_ascii=False, separators=(",", ":"),
        )
    instructions = {
        "task": "高质量复核主播 Reaction 中文字幕。逐条比较英文证据与 Round 1，只做有依据的最小修正。",
        "rules": [
            "删除 [music]、(音乐)、[音效] 等舞台提示；只返回说话内容",
            "english 是实际翻译源；primary/secondary 只用于纠正 ASR，冲突时不要拼接两句",
            "context_before/context_after 只帮助判断语境，绝对不要翻译进当前字幕",
            "以 Round 1 为锚，默认 keep；只有能指出明确英文证据和确定错误时才 replace",
            "忠实表达英文的主语、宾语、否定、数字和语气，不解释、不扩写",
            "使用自然简洁的 B 站主播口语，避免逐字硬译和书面腔",
            "required_name_terms 只包含当前条已确认的人名或专名；普通动作短语不得按人名解释，例如 pulling for 表示抽角色，绝不是卜灵",
            "risk_reasons 含 incomplete_fragment 时，可结合相邻上下文补足当前条被截断的语法成分，但不得重复翻译相邻条内容",
            "遇到明显 ASR 音近词时优先比较双源证据；没有独立证据就保留 Round 1 或给出保守最小修正，不得猜成其他游戏角色",
            "不得增删、合并、拆分或改变 id",
            "decision 只能是 keep 或 replace",
            "Round 1 的含义、语气和专名都准确时 decision=keep，text 必须原样返回 Round 1",
            "存在漏译、错译、英文残留、数字、否定或 required_name_terms 错误时必须 decision=replace",
            "replace 时只修正错误部分，不要为了润色而改写正确内容",
            "confidence 是 0 到 1 的数字；reason 必须说明具体错误和对应英文证据，不能只写优化表达",
            "results 必须逐一覆盖所有输入 items；即使 Round 1 正确也必须原样返回",
            f"本次输入 {len(payload)} 条，results 也必须恰好 {len(payload)} 条",
            "只输出一个 JSON 对象，不要 Markdown 代码块",
        ],
        "output_schema": {
            "results": [
                {
                    "id": "integer, must exactly match an input id",
                    "decision": "keep or replace",
                    "text": "non-empty Chinese subtitle",
                    "confidence": "number from 0 to 1",
                    "reason": "short Chinese justification",
                }
            ]
        },
        "glossary": glossary,
        "items": payload,
    }
    return json.dumps(instructions, ensure_ascii=False, separators=(",", ":"))


def _review_application_route(item: dict) -> str:
    from pipeline.translate.review_policy import application_route
    return application_route(item)


def _evaluate_evidence_review_decision(item: dict, decision: dict, glossary: dict) -> dict:
    """The legacy heuristics only validate shape; application also needs authority."""
    from pipeline.translate.review_policy import POLICY_VERSION, patch_proofs, bound_term_evidence
    bound_glossary = {**glossary, **{proof['source']: proof['target']
                                   for proof in bound_term_evidence(item)}}
    outcome = _evaluate_round_two_decision(item, decision, bound_glossary)
    outcome.update(application_policy=POLICY_VERSION,
                   suggestion_text=str(decision.get('text', '')),
                   patch_proofs=[])
    if str(decision.get('decision', '')).lower() == 'replace':
        proofs, failures = patch_proofs(item, decision)
        outcome['patch_proofs'] = proofs
        reasons = list(dict.fromkeys(outcome['validation_reasons'] + failures))
        if reasons:
            # Also prevent the historical round2_review residue exception from
            # publishing an unproved semantic rewrite.
            outcome.update(accepted=False, applied='round1',
                           text=strip_music_annotations(str(item.get('translated', ''))),
                           validation_reasons=reasons)
    elif _review_application_route(item) != 'proven_patch':
        outcome.update(accepted=False, applied='round1',
                       validation_reasons=list(dict.fromkeys(outcome['validation_reasons'] + ['model_keep_is_not_verification'])))
    return outcome


_AUTO_REPLACE_REASONS = AUTOMATIC_REVIEW_REASONS
_MOJIBAKE_RE = re.compile(r"[\u00c0-\u00ff]{2,}|(?:Ã|Â|æ|ç|å|Î|Ö|Ä|Ê|µ)")


def _requires_blocking_round_two(item: dict) -> bool:
    """Only deterministic, potentially auto-fixable risks block export.

    原因可能带证据后缀（如 `unknown_entity:Froolova`），按冒号前缀
    与自动审查集合匹配（2026-08-10 EN 实证：65 条风险因精确匹配
    失败全部 defer，Round 2 eligible=0）。
    """
    if item.get("review_input_conflict"):
        # Keep original risk records, but do not ask one ID to stand for
        # conflicting canonical sources or evidence contracts.
        return False
    reasons = set(item.get("reasons") or [])
    prefixes = {str(reason).split(":", 1)[0] for reason in reasons}
    return bool(prefixes.intersection(_AUTO_REPLACE_REASONS))


def _merge_arbitration_risks(
    risks, candidates, round1_subtitles, data_dir, source_language,
    is_pure_music=None,
):
    """阶段 C：仲裁风险接入。

    - source_unresolved：两源严重冲突且无法仲裁 → 必须人工（BLOCKING 级）
    - unknown_entity：canonical 含未知专名（如 메카우터）→ 人工确认，不自动交付
    - hallucinated_entity：canonical 有未知专名且中文输出出现新词 → 疑似幻觉
    """
    from dataclasses import replace as _dc_replace
    from pipeline.preprocess.source_arbitration import (
        ArbitrationKnowledge, arbitrate_candidates, detect_hallucinated_entities,
        _extract_entity_candidates,
    )
    from pipeline.risk_queue import RiskItem

    units = arbitrate_candidates(
        candidates, source_language=source_language, data_dir=data_dir,
    )
    if not units:
        return risks
    knowledge = ArbitrationKnowledge.from_data_dir(
        data_dir, game="wuwa", source_language=source_language,
    )
    for candidate in candidates:
        unit = units.get(candidate.key)
        if (unit is not None and candidate.canonical_source_text
                and candidate.canonical_source_text != unit.canonical_source_text):
            unit.canonical_source_text = candidate.canonical_source_text
            # Preserve unresolved raw evidence while checking reconstructed names.
            unit.unknown_entities = list(dict.fromkeys(
                unit.unknown_entities + _extract_entity_candidates(unit.canonical_source_text, knowledge)
            ))
    # Build canonical map: for ja/ko, build_risk_queue sets source_text to
    # preferred_source_text (primary evidence), but the canonical from
    # arbitration may differ. Update existing risk items so the Round 2
    # Reviewer sees the same source_text that was used for Round 1.
    canonical_map = {
        unit.key: unit.canonical_source_text
        for unit in units.values()
        if unit.canonical_source_text
    }
    merged = list(risks)
    if canonical_map:
        for idx, item in enumerate(merged):
            item_key = str(
                getattr(item, "key", None)
                or (item.get("key") if isinstance(item, dict) else "")
            ).strip()
            base_key = (
                item_key.split("arbitration:", 1)[-1]
                if item_key.startswith("arbitration:")
                else item_key
            )
            canonical = canonical_map.get(base_key)
            if canonical:
                if isinstance(item, dict):
                    item["source_text"] = canonical
                else:
                    item.source_text = canonical
    by_key = {candidate.key: candidate for candidate in candidates}
    translated_by_time = {
        (sub.start, sub.end): sub for sub in round1_subtitles
    }
    existing_keys = set()
    existing_by_base_key: dict[str, int] = {}
    existing_by_id: dict[int, int] = {}
    for idx, item in enumerate(merged):
        item_key = str(
            getattr(item, "key", None)
            or (item.get("key") if isinstance(item, dict) else "")
        ).strip()
        if item_key:
            existing_keys.add(item_key)
            base_key = (
                item_key.split("arbitration:", 1)[-1]
                if item_key.startswith("arbitration:")
                else item_key
            )
            existing_by_base_key.setdefault(base_key, idx)
        sub_id = int(
            getattr(item, "subtitle_id", 0)
            if not isinstance(item, dict)
            else item.get("subtitle_id", 0)
        )
        if sub_id > 0:
            existing_by_id.setdefault(sub_id, idx)

    changed = False
    for unit in units.values():
        candidate = by_key.get(unit.key)
        if not candidate:
            continue
        source_text = unit.canonical_source_text or candidate.primary_evidence
        if is_pure_music is not None and is_pure_music(source_text):
            # Pure music/SFX rows are intentionally absent from Round 1.
            # Turning their missing translation into subtitle ID 0 creates a
            # blocking Round 2 item that no model can validly translate.
            continue
        translated = translated_by_time.get((candidate.start, candidate.end))
        chinese = translated.text if translated else ""
        reasons = []
        score = 0
        source_unreliable = (
            unit.source_decision == "unresolved"
            or (unit.source_conflict and unit.source_confidence < 0.4)
        )
        if source_unreliable:
            reasons.append("source_unresolved")
            score += 10
        hallucinated = []
        if chinese and unit.unknown_entities:
            # dry-run 占位符（[待翻译]）不参与幻觉检查
            if "待翻译" not in chinese:
                hallucinated = detect_hallucinated_entities(
                    chinese, unit, knowledge,
                )
        # unknown 风险只在源不可靠或中文疑似幻觉时升级（避免普通词噪声）
        if unit.unknown_entities and (source_unreliable or hallucinated):
            reasons.append(
                "unknown_entity:" + ",".join(unit.unknown_entities[:5])
            )
            score += 8
            if hallucinated:
                reasons.append(
                    "hallucinated_entity:" + ",".join(hallucinated[:5])
                )
                score += 10
        if not reasons:
            continue
        key = f"arbitration:{unit.key}"
        if key in existing_keys:
            continue
        sub_id = translated.id if translated else 0
        existing_idx = existing_by_base_key.get(unit.key)
        if existing_idx is None and sub_id > 0:
            existing_idx = existing_by_id.get(sub_id)
        if existing_idx is not None:
            existing = merged[existing_idx]
            if isinstance(existing, dict):
                merged_reasons = sorted(set(existing.get("reasons") or ()) | set(reasons))
                merged_score = max(int(existing.get("score", 0)), score)
                updated = {
                    **existing,
                    "reasons": merged_reasons,
                    "score": merged_score,
                    "severity": "high" if merged_score >= 6 else existing.get("severity", "medium"),
                    "review_required": True,
                    "needs_audio_evidence": bool(existing.get("needs_audio_evidence")) or bool(unit.source_conflict),
                }
            else:
                merged_reasons = sorted(set(existing.reasons) | set(reasons))
                merged_score = max(existing.score, score)
                updated = _dc_replace(
                    existing,
                    reasons=merged_reasons,
                    score=merged_score,
                    severity="high" if merged_score >= 6 else existing.severity,
                    review_required=True,
                    needs_audio_evidence=bool(existing.needs_audio_evidence) or bool(unit.source_conflict),
                )
            merged[existing_idx] = updated
            existing_keys.add(key)
            changed = True
            continue
        new_item = RiskItem(
            key=key, subtitle_id=sub_id,
            start=candidate.start, end=candidate.end, score=score,
            reasons=sorted(set(reasons)),
            english=source_text,
            capcut_en=candidate.primary_evidence,
            whisper_en=candidate.secondary_evidence,
            translated=chinese,
            severity="high" if score >= 6 else "medium",
            source_language=source_language,
            source_text=source_text,
            primary_evidence=candidate.primary_evidence,
            secondary_evidence=candidate.secondary_evidence,
            review_required=True,
            needs_audio_evidence=bool(unit.source_conflict),
        )
        new_idx = len(merged)
        merged.append(new_item)
        existing_keys.add(key)
        existing_by_base_key.setdefault(unit.key, new_idx)
        if sub_id > 0:
            existing_by_id.setdefault(sub_id, new_idx)
        changed = True
    if not changed:
        return risks  # risks already updated with canonical above
    return sorted(merged, key=lambda item: (-item.score, item.start, item.key))


def _verified_locative(name, source, chinese, hard_terms):
    """Ignore only a unique detector hit contained in a bilingual location lock."""
    start = chinese.find(name)
    if not name or start < 0 or start != chinese.rfind(name):
        return False
    for term, place in hard_terms.items():
        if not term or len(place) < 2:
            continue
        pos = chinese.find(place)
        if pos <= 0 or pos != chinese.rfind(place):
            continue
        end = pos + len(place)
        if chinese[pos - 1] not in "在于" or end >= len(chinese) or chinese[end] not in "里中内":
            continue
        if not (pos <= start < end and start + len(name) <= end + 1):
            continue
        if re.search(rf"\b(?:in|inside|within)\s+(?:the\s+)?{re.escape(term)}(?![\w'’-])", source, re.I):
            return True
    return False


def _merge_english_entity_guard_risks(
    risks, candidates, round1_subtitles, data_dir, *,
    source_language="en", game="wuwa", is_pure_music=None,
    entity_policy='legacy-title-case-v1',
):
    """Merge English Entity Guard evidence without entering source arbitration."""
    from dataclasses import replace as _dc_replace
    from pipeline.candidates import preferred_source_text
    from pipeline.entity_resolution import resolve_entity_candidates
    from pipeline.preprocess.source_arbitration import (
        ArbitrationKnowledge, ArbitratedUnit, detect_hallucinated_entities,
    )
    from pipeline.risk_queue import RiskItem

    knowledge = ArbitrationKnowledge.from_data_dir(
        data_dir, game=game, source_language=source_language,
    )
    hard_tricky: dict[str, str] = {}
    if source_language == "en" and entity_policy != "legacy-title-case-v1":
        tricky_path = Path(data_dir or (PROJECT_ROOT / "data")) / "tricky_terms.json"
        if tricky_path.is_file():
            try:
                for entry in json.loads(tricky_path.read_text(encoding="utf-8")):
                    if entry.get("hard", True) is False:
                        continue
                    pat = str(entry.get("pattern", "")).strip()
                    tgt = str(entry.get("correct", "")).strip()
                    if pat and tgt:
                        hard_tricky[pat.casefold()] = tgt
            except (OSError, ValueError):
                hard_tricky = {}
    translated_by_time = {
        (subtitle.start, subtitle.end): subtitle for subtitle in round1_subtitles
    }
    merged_risks = list(risks)
    existing_keys = set()
    existing_index_by_key: dict[str, int] = {}
    for idx, item in enumerate(merged_risks):
        item_key = str(
            getattr(item, "key", None)
            or (item.get("key") if isinstance(item, dict) else "")
        ).strip()
        if item_key:
            existing_keys.add(item_key)
            existing_index_by_key.setdefault(item_key, idx)
    added = []
    mutated = False
    candidate_list = list(candidates)
    for candidate_index, candidate in enumerate(candidate_list):
        source_text = preferred_source_text(candidate)
        if not source_text or (
            is_pure_music is not None and is_pure_music(source_text)
        ):
            continue
        discoveries = resolve_entity_candidates(
            source_text, knowledge.source_to_target,
            source_language=source_language,
            policy=entity_policy,
        )
        unknowns = [
            item["surface"] for item in discoveries
            if item.get("classification") == "possible_entity"
        ]
        translated = translated_by_time.get((candidate.start, candidate.end))
        chinese = translated.text if translated else ""
        if hard_tricky and chinese and "待翻译" not in chinese:
            unknowns = [
                surface for surface in unknowns
                if not (
                    surface.casefold() in hard_tricky
                    and hard_tricky[surface.casefold()] in chinese
                )
            ]
        unit = ArbitratedUnit(
            key=candidate.key,
            start_ms=0,
            end_ms=0,
            source_language=source_language,
            primary_evidence=source_text,
            secondary_evidence=candidate.secondary_evidence,
            canonical_source_text=source_text,
            source_decision="canonical_english",
            source_confidence=1.0,
            source_conflict=False,
            unknown_entities=unknowns,
        )
        hallucinated = []
        if chinese and "待翻译" not in chinese:
            hallucinated = detect_hallucinated_entities(chinese, unit, knowledge)
            if hallucinated and hard_tricky:
                hallucinated = [
                    name for name in hallucinated
                    if not _verified_locative(name, source_text, chinese, hard_tricky)
                ]
        reasons = []
        score = 0
        if unknowns:
            reasons.append("unknown_entity:" + ",".join(unknowns[:5]))
            score += 8
        if hallucinated:
            reasons.append("hallucinated_entity:" + ",".join(hallucinated[:5]))
            score += 10
        if not reasons:
            continue
        key = f"entity_guard:{candidate.key}"
        if key in existing_keys:
            continue
        context_before = ""
        context_after = ""
        if candidate_index:
            context_before = preferred_source_text(
                candidate_list[candidate_index - 1]
            )
        if candidate_index + 1 < len(candidate_list):
            context_after = preferred_source_text(
                candidate_list[candidate_index + 1]
            )
        if (
            entity_policy != "legacy-title-case-v1"
            and candidate.key in existing_index_by_key
        ):
            idx = existing_index_by_key[candidate.key]
            existing = merged_risks[idx]
            if isinstance(existing, RiskItem):
                combined_reasons = list(existing.reasons)
                for reason in reasons:
                    if reason not in combined_reasons:
                        combined_reasons.append(reason)
                next_severity = (
                    "high" if hallucinated or existing.severity == "high"
                    else ("medium" if existing.severity == "advisory" else existing.severity)
                )
                next_state = "pending" if existing.state == "advisory" else existing.state
                merged_risks[idx] = _dc_replace(
                    existing,
                    score=int(existing.score) + score,
                    reasons=combined_reasons,
                    severity=next_severity,
                    review_required=True,
                    state=next_state,
                    context_before=existing.context_before or context_before,
                    context_after=existing.context_after or context_after,
                )
                mutated = True
                continue
            if isinstance(existing, dict):
                updated = dict(existing)
                combined_reasons = list(updated.get("reasons") or [])
                for reason in reasons:
                    if reason not in combined_reasons:
                        combined_reasons.append(reason)
                cur_sev = str(updated.get("severity") or "advisory")
                updated["reasons"] = combined_reasons
                updated["score"] = int(updated.get("score") or 0) + score
                updated["review_required"] = True
                updated["severity"] = (
                    "high" if hallucinated or cur_sev == "high"
                    else ("medium" if cur_sev == "advisory" else cur_sev)
                )
                if updated.get("state") == "advisory":
                    updated["state"] = "pending"
                if not updated.get("context_before") and context_before:
                    updated["context_before"] = context_before
                if not updated.get("context_after") and context_after:
                    updated["context_after"] = context_after
                merged_risks[idx] = updated
                mutated = True
                continue
        added.append(RiskItem(
            key=key,
            subtitle_id=translated.id if translated else 0,
            start=candidate.start,
            end=candidate.end,
            score=score,
            reasons=reasons,
            english=source_text,
            capcut_en=candidate.primary_evidence,
            whisper_en=candidate.secondary_evidence,
            translated=chinese,
            source_language=source_language,
            source_text=source_text,
            primary_evidence=candidate.primary_evidence,
            secondary_evidence=candidate.secondary_evidence,
            context_before=context_before,
            context_after=context_after,
            severity="high" if hallucinated else "medium",
            review_required=True,
        ))
    if not added and not mutated:
        return risks
    return sorted(
        merged_risks + added,
        key=lambda item: (
            -(int(item.score) if hasattr(item, "score") else int(item.get("score", 0))),
            str(item.start if hasattr(item, "start") else item.get("start", "")),
            str(item.key if hasattr(item, "key") else item.get("key", "")),
        ),
    )


def _blocking_risk_keys(items) -> set[str]:
    """Return blocking keys from either generated RiskItem objects or dicts."""
    keys: set[str] = set()
    for item in items:
        if isinstance(item, dict):
            payload = item
        else:
            to_dict = getattr(item, "to_dict", None)
            if not callable(to_dict):
                raise TypeError(
                    f"Unsupported risk item type: {type(item).__name__}"
                )
            payload = to_dict()
        key = str(payload.get("key", "")).strip()
        if key and _requires_blocking_round_two(payload):
            keys.add(key)
    return keys


def _source_local_review_terms(item, terms):
    from pipeline.translate.term_senses import scoped_term_hints
    source = str(item.get('source_text', item.get('english', '')))
    task_terms = {proof['source']: proof['target']
                  for proof in item.get('task_term_evidence') or []}
    task_keys = {term.casefold() for term in task_terms}
    scoped = scoped_term_hints(source, {term: target for term, target in terms.items()
                                      if term.casefold() not in task_keys},
                              str(item.get('source_language', 'en') or 'en'))
    scoped.update(task_terms)
    return scoped


def _evaluate_round_two_decision(
    item: dict,
    decision: dict,
    glossary: dict[str, str],
) -> dict:
    """Apply a deterministic gate before a model candidate may replace Round 1."""
    action = str(decision.get("decision", "")).lower()
    candidate = strip_music_annotations(str(decision.get("text", "")))
    round1_text = strip_music_annotations(str(item.get("translated", "")))
    confidence = float(decision.get("confidence", 0.0) or 0.0)
    reasons = set(item.get("reasons") or [])
    # 风险原因可能带证据后缀（unknown_entity:Froolova），前缀用于集合匹配
    prefixes = {str(reason).split(":", 1)[0] for reason in reasons}
    source_language = str(item.get("source_language", "en") or "en")
    rejection_reasons: list[str] = []
    from pipeline.translate.context_evidence import context_resolution_unverified
    from pipeline.translate.term_senses import kinship_gender_unverified

    if action == "keep":
        unresolved = prefixes.intersection(_AUTO_REPLACE_REASONS)
        semantic_unresolved = []
        canonical = str(item.get('source_text', item.get('english', '')))
        if context_resolution_unverified(canonical, round1_text, item.get('context_evidence'), source_language):
            semantic_unresolved.append('context_resolution_unverified')
        if kinship_gender_unverified(canonical, round1_text, source_language):
            semantic_unresolved.append('kinship_gender_unverified')
        if _requires_condition_review(source_language, canonical, prefixes):
            semantic_unresolved.append("condition_marker_missing")
        if unresolved or semantic_unresolved:
            return {
                "accepted": False,
                "applied": "round1",
                "text": strip_music_annotations(
                    str(item.get("translated", ""))
                ),
                "validation_reasons": [
                    f"keep_does_not_fix:{reason}"
                    for reason in sorted(unresolved)
                ] + semantic_unresolved,
            }
        return {
            "accepted": True,
            "applied": "round1",
            "text": strip_music_annotations(str(item.get("translated", ""))),
            "validation_reasons": [],
        }
    localized_item = {**item, "translated": round1_text}
    localized_decision = {**decision, "text": candidate}
    localized_issues = validate_review_evidence(localized_item, localized_decision)
    discarded_unmapped_rewrite = localized_issues == ['nonminimal_rewrite']
    if discarded_unmapped_rewrite:
        candidate = apply_review_patches(localized_item, localized_decision)
        localized_issues = []
    rejection_reasons.extend(localized_issues)
    if source_language == "en":
        # Preserve a name already correct in R1 when this task supplies its
        # binding. Ordinary Over-as-duration hints are filtered at aggregation.
        name_bindings = dict(item.get("term_hints") or {})
        for entity in item.get("entity_candidates") or []:
            if isinstance(entity, dict) and entity.get("authority") == "glossary":
                source = entity.get("official_source") or entity.get("canonical_entity")
                target = entity.get("official_target") or entity.get("canonical_target")
                if source and target:
                    name_bindings[str(source)] = str(target)
        name_bindings = _source_local_review_terms(item, name_bindings)
        for source, target in name_bindings.items():
            if target and target in round1_text and target not in candidate:
                rejection_reasons.append(f"verified_term_dropped:{source}")
        from pipeline.entity_resolution import resolve_entity_candidates
        latin_names = re.findall(
            r"(?<![A-Za-z0-9_])[A-Z][a-z]{2,}(?:[ -][A-Z][a-z]{2,})*(?![A-Za-z0-9_])",
            candidate,
        )
        introduced = resolve_entity_candidates(" ".join(latin_names), {}, source_language="en")
        for entity in introduced:
            surface = str(entity.get("surface", ""))
            if surface and surface not in round1_text and entity.get("classification") == "possible_entity":
                rejection_reasons.append(f"unverified_entity_introduced:{surface}")
        canonical = str(item.get("source_text", item.get("english", "")))
        if (re.search(r"\b(?:the\s+goat|everyone.{0,35}\bgoat)\b", canonical, re.I)
                and re.search(r"GOAT|史上最强|最佳", round1_text, re.I)
                and "山羊" in candidate):
            rejection_reasons.append("goat_praise_literalized")
    if context_resolution_unverified(str(item.get('source_text', item.get('english', ''))),
                                    candidate, item.get('context_evidence'), source_language):
        rejection_reasons.append('context_resolution_unverified')
    if kinship_gender_unverified(str(item.get('source_text', item.get('english', ''))), candidate, source_language):
        rejection_reasons.append('kinship_gender_unverified')
    if action != "replace":
        rejection_reasons.append("legacy_or_invalid_decision")
    if source_language in {"ja", "ko"}:
        canonical = str(item.get("source_text", item.get("english", ""))).strip()
        source_span = str(decision.get("source_span", "")).strip()
        if not decision.get("errors") and (not source_span or source_span not in canonical):
            rejection_reasons.append("canonical_evidence_invalid")
    if confidence < ROUND_TWO_CONFIDENCE_THRESHOLD:
        rejection_reasons.append("low_confidence")
    if not reasons.intersection(_AUTO_REPLACE_REASONS):
        prefixes = {str(reason).split(":", 1)[0] for reason in reasons}
        if not prefixes.intersection(_AUTO_REPLACE_REASONS):
            rejection_reasons.append("weak_risk_only")
    if not candidate:
        rejection_reasons.append("empty_candidate")
    if candidate.strip() == round1_text.strip():
        rejection_reasons.append("replacement_unchanged")
    if _MOJIBAKE_RE.search(candidate):
        rejection_reasons.append("mojibake")
    if source_language == "en" and _has_english_residue(candidate):
        rejection_reasons.append("english_residue")
    if source_language == "ja" and re.search(r"[\u3040-\u30ff]", candidate):
        rejection_reasons.append("kana_residue")
    if source_language == "ko" and re.search(
        r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]", candidate,
    ):
        rejection_reasons.append("hangul_residue")

    comparable_round1 = re.sub(r"[\W_]+", "", round1_text)
    comparable_candidate = re.sub(r"[\W_]+", "", candidate)
    # excessive_rewrite 只拦截"低置信或证据不足的大幅改写"：Round 1 本身
    # 错得离谱时，正确修复与错误原文差异大是必然（JA gl8vjOL1xWI 实证：
    # confidence 0.97-0.98 的正确修复曾被相似度 <0.3 硬拒）。豁免条件：
    # ①高置信（≥0.95）②reasons 含结构化可修原因（否定/数字/残缺等，
    # 证明 Round 1 有明确错误、修正有依据）。term_mismatch / 实体类原因
    # 不豁免——术语/人名修正应是小改，整句重写仍需相似度把关。
    _STRUCTURED_FIX_REASONS = {
        "negation_missing", "number_mismatch", "incomplete_fragment",
        "semantic_marker_missing", "empty_translation",
    }
    if (
        not (
            confidence >= ROUND_TWO_CONFIDENCE_THRESHOLD_HIGH
            and prefixes.intersection(_STRUCTURED_FIX_REASONS)
        )
        and "empty_translation" not in reasons
        and min(len(comparable_round1), len(comparable_candidate)) >= 6
        and difflib.SequenceMatcher(
            None, comparable_round1, comparable_candidate
        ).ratio() < 0.3
    ):
        rejection_reasons.append("excessive_rewrite")

    english = str(item.get("source_text", item.get("english", "")))
    source_numbers = _numbers(english)
    candidate_numbers = _numbers(candidate)
    if (
        "number_mismatch" in reasons
        and source_numbers
        and candidate_numbers
        and source_numbers != candidate_numbers
    ):
        rejection_reasons.append("number_validation_failed")
    required_terms = dict(item.get("term_hints") or {})
    if "term_mismatch" in reasons and not required_terms:
        # Legacy generated queues did not persist per-item hard terms.
        required_terms = _relevant_glossary([item], glossary)
    from pipeline.translate.term_senses import has_term_translation
    required_terms = _source_local_review_terms(item, required_terms)
    from pipeline.translate.context_evidence import context_term_bindings
    local_definitions = context_term_bindings(english, item.get('context_evidence'), glossary, source_language)
    for error in decision.get('errors') or []:
        if not isinstance(error, dict):
            continue
        quoted_word = str(error.get('translation_span', '')).strip(" '‘’\"“”")
        for term, chinese in local_definitions.items():
            if quoted_word.casefold() == term.casefold() and not has_term_translation(
                term, chinese, str(error.get('replacement', '')), english,
                source_language, item.get('context_evidence'),
            ):
                rejection_reasons.append(f'literal_patch_mismatch:{term}')
    for term, chinese in required_terms.items():
        if term and not has_term_translation(term, chinese, candidate, english, source_language, item.get('context_evidence')):
            rejection_reasons.append(f"term_missing:{term}")
    # 幻觉名防护（2026-08-10 审计 + 2026-08-11 Phase 7 泛化）：
    # unknown_entity / hallucinated_entity 风险进自动 Reviewer 后，replace
    # 候选不得引入 glossary + term_hints 之外的新中文专名（"泽尔卡恩"类
    # 必须拒绝）。但 JA 长句实证（rerun-ja 30 个 replace_rejected）显示
    # 纯 re.findall 2~4 字 run + 静态词表过滤会把"也就是说/这个锚点/
    # 是完全/蕾姆塔洛"等普通短语误判为幻觉名，正确修复整句被拒。
    # 组合信号（不再无限追加静态词表）：
    #   ① 与 round1 相同的 run 不是"新引入"（蕾姆塔洛斯 round1 已有）
    #   ② 含高频虚词/功能字的 run 不可能是专名（"也就是说"含 也/说/是）
    #   ③ 未知专名的中文音译需要人工确认，字形重叠不能证明官方译名。
    #   ④ glossary/term_hints 命中 → 已知，跳过
    #   ⑤ 其余才标记为疑似幻觉名
    entity_risk_prefixes = {
        reason.split(":", 1)[0] for reason in reasons
        if reason.startswith(("unknown_entity:", "hallucinated_entity:"))
    }
    if prefixes and prefixes.issubset({"unknown_entity", "hallucinated_entity"}):
        flagged_hallucinations = [
            surface.strip()
            for reason in reasons
            if reason.startswith("hallucinated_entity:")
            for surface in reason.split(":", 1)[1].split(",")
            if surface.strip()
        ]
        if flagged_hallucinations and all(
            surface in candidate for surface in flagged_hallucinations
        ):
            rejection_reasons.append("entity_risk_not_addressed")
    if entity_risk_prefixes or source_language in {"ja", "ko"}:
        from pipeline.preprocess.source_arbitration import (
            _ZH_COMMON, _ZH_HONORIFIC_SUFFIX_RE, _ZH_STRUCTURAL_BOUNDARY_RE,
            _extract_zh_transliteration_spans,
        )
        known_zh = {
            str(v).strip()
            for v in (set(glossary.values()) | set(required_terms.values()))
            if str(v).strip()
        }
        masked_candidate = candidate
        for term in sorted((t for t in known_zh if len(t) >= 2), key=len, reverse=True):
            if term in masked_candidate:
                masked_candidate = masked_candidate.replace(term, " ")
        masked_candidate = _ZH_HONORIFIC_SUFFIX_RE.sub(" ", masked_candidate)
        masked_candidate = _ZH_STRUCTURAL_BOUNDARY_RE.sub(" ", masked_candidate)
        candidate_has_round1 = bool(candidate and round1_text)
        for run in dict.fromkeys(_extract_zh_transliteration_spans(masked_candidate)):
            if any(k and (k in run or run in k) for k in known_zh):
                continue
            if any(common and (common in run or run in common) for common in _ZH_COMMON):
                continue
            # ① 与 round1 相同 → 不是新引入
            if candidate_has_round1 and run in round1_text:
                continue
            # 字形或假名相似度不能授权新译名；保留 Round 1 并交给人工。
            rejection_reasons.append(f"introduced_hallucinated_name:{run}")
    semantic_issues = _semantic_marker_issues(
        english, candidate, source_language,
    )
    # A proven numeric or term patch alone cannot restore a dropped condition.
    if _requires_condition_review(source_language, english, semantic_issues):
        rejection_reasons.append("condition_marker_missing")
    source_has_negation = bool(re.search(
        r"\b(?:no|not|never|without|neither|nor|don'?t|doesn'?t|"
        r"didn'?t|isn'?t|aren'?t|wasn'?t|weren'?t|can'?t|won'?t)\b",
        english,
        re.IGNORECASE,
    ))
    negative_markers = ("不", "没", "未", "无", "别", "绝不", "从不")
    if source_language == "en" and (
        not source_has_negation
        and not any(marker in round1_text for marker in negative_markers)
        and any(marker in candidate for marker in negative_markers)
    ):
        rejection_reasons.append("introduced_negation")
    # For high-confidence corrections (≥ 0.95), skip semantic marker
    # validation — the heuristic can produce false positives (e.g. Korean
    # 없 in 없애다 "to eliminate" is not a negation), and a 95%+
    # confidence correction is more trustworthy than the heuristic.
    if confidence < 0.95 and (
        (
            "negation_missing" in reasons
            or "semantic_marker_missing" in reasons
        )
        and "negation_missing" in semantic_issues
    ):
        rejection_reasons.append("semantic_marker_validation_failed")
    if (
        "incomplete_fragment" in reasons
        and _is_incomplete_fragment(english, candidate, source_language)
    ):
        rejection_reasons.append("incomplete_fragment_validation_failed")

    try:
        from pipeline.parser.srt_parser import timestamp_to_ms

        duration = (
            timestamp_to_ms(str(item["end"]))
            - timestamp_to_ms(str(item["start"]))
        ) / 1000
    except (KeyError, TypeError, ValueError):
        duration = 0.0
    visible_characters = len(re.sub(r"\s+", "", candidate))
    if duration > 0 and visible_characters / duration > 15:
        rejection_reasons.append("reading_speed_validation_failed")

    source_residue_cleanup_for_review = False
    if set(rejection_reasons) == {"low_confidence"} and action == "replace":
        if (
            source_language == "ja"
            and "kana_residue" in prefixes
            and re.search(r"[\u3040-\u30ff]", round1_text)
            and not re.search(r"[\u3040-\u30ff]", candidate)
        ):
            source_residue_cleanup_for_review = True
        elif (
            source_language == "ko"
            and "hangul_residue" in prefixes
            and re.search(
                r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]", round1_text,
            )
            and not re.search(
                r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]", candidate,
            )
        ):
            source_residue_cleanup_for_review = True

    return {
        "accepted": not rejection_reasons,
        "discarded_unmapped_rewrite": discarded_unmapped_rewrite,
        "applied": (
            "round2"
            if not rejection_reasons
            else "round2_review"
            if source_residue_cleanup_for_review
            else "round1"
        ),
        "text": (
            candidate
            if not rejection_reasons or source_residue_cleanup_for_review
            else strip_music_annotations(str(item.get("translated", "")))
        ),
        "validation_reasons": rejection_reasons,
    }


def _parse_round_two_response(
    response: str,
    expected_ids: set[int],
    *,
    allow_partial: bool = False,
) -> dict[int, dict]:
    text = response.strip()
    if text.startswith("```"):
        text = re.sub(r"^```(?:json)?\s*", "", text, flags=re.IGNORECASE)
        text = re.sub(r"\s*```$", "", text)
    start = text.find("{")
    end = text.rfind("}")
    if start < 0 or end < start:
        raise ValueError("Round 2 response is not a JSON object")
    payload = json.loads(text[start:end + 1])
    results = payload.get("results")
    if not isinstance(results, list):
        raise ValueError("Round 2 response is missing results[]")

    parsed: dict[int, dict] = {}
    unexpected: set[int] = set()
    for item in results:
        if not isinstance(item, dict):
            continue
        try:
            subtitle_id = int(item.get("id"))
        except (TypeError, ValueError):
            continue
        translated = strip_music_annotations(str(item.get("text", "")))
        decision = str(item.get("decision", "")).strip().lower()
        reason = str(item.get("reason", "")).strip()
        try:
            confidence = float(item.get("confidence"))
        except (TypeError, ValueError):
            confidence = -1.0
        if subtitle_id not in expected_ids:
            unexpected.add(subtitle_id)
            continue
        if (
            subtitle_id in parsed
            or not translated
            or decision not in {"keep", "replace"}
            or not 0.0 <= confidence <= 1.0
            or not reason
        ):
            continue
        parsed[subtitle_id] = {
            "id": subtitle_id,
            "decision": decision,
            "text": translated,
            "confidence": confidence,
            "reason": reason,
        }
        if "errors" in item:
            parsed[subtitle_id]["errors"] = item["errors"]
        if "source_span" in item:
            parsed[subtitle_id]["source_span"] = str(item["source_span"]).strip()
    if not allow_partial and set(parsed) != expected_ids:
        missing = sorted(expected_ids - set(parsed))
        raise ValueError(
            "Round 2 ids do not match; "
            f"missing={missing}, unexpected={sorted(unexpected)}"
        )
    return parsed


def _aggregate_round_two_items(items: list[dict]) -> list[dict]:
    """Review each stable unit once without deleting its separate risk records."""
    groups = {}
    for item in items:
        groups.setdefault(int(item["subtitle_id"]), []).append(item)
    aggregated = []
    for subtitle_id, records in groups.items():
        merged = dict(records[0])
        keys = sorted({str(key) for record in records
                       for key in ([record.get("key", "")] + list(record.get("risk_keys") or []))})
        merged["risk_keys"] = keys
        merged["reasons"] = sorted({str(reason) for record in records for reason in record.get("reasons", [])})
        contracts = {(str(record.get("source_language", "en")),
                      str(record.get("source_text", record.get("english", ""))),
                      str(record.get("translated", "")),
                      str(record.get("start", "")), str(record.get("end", "")))
                     for record in records}
        conflicting = len(contracts) != 1 or any(record.get("review_input_conflict") for record in records)
        terms = {}
        for record in records:
            for source, target in (record.get("term_hints") or {}).items():
                if source in terms and terms[source] != target:
                    conflicting = True
                terms[source] = target
        canonical = str(merged.get("source_text", merged.get("english", "")))
        if re.search(r"\bover\s+(?:(?:a|an|the|one|two|three|ten)\s+)?(?:decade|year|month|week|day|hour|minute|second|\d)", canonical, re.I):
            terms = {source: target for source, target in terms.items() if source.casefold() != "over"}
        merged["term_hints"] = terms
        for field in ("entity_candidates", "verified_terms", "task_term_evidence"):
            unique = {}
            for record in records:
                for evidence in record.get(field) or []:
                    unique[json.dumps(evidence, ensure_ascii=False, sort_keys=True)] = evidence
            if unique:
                merged[field] = list(unique.values())
        contexts = {json.dumps(record["context_evidence"], sort_keys=True, ensure_ascii=False)
                    for record in records if record.get("context_evidence")}
        if len(contexts) > 1:
            conflicting = True
        elif contexts:
            merged["context_evidence"] = json.loads(next(iter(contexts)))
        merged["review_input_conflict"] = conflicting
        merged["needs_audio_evidence"] = any(record.get("needs_audio_evidence") for record in records)
        merged["review_required"] = any(record.get("review_required") for record in records) or conflicting
        merged["score"] = max(float(record.get("score") or 0) for record in records)
        if conflicting:
            merged["reasons"].append("canonical_review_input_conflict")
        aggregated.append(merged)
    return aggregated


def _review_input_fingerprint(item: dict) -> str:
    fields = ("key", "subtitle_id", "source_language", "source_text", "english",
              "canonical_source_text", "translated", "primary_evidence",
              "secondary_evidence", "capcut_en", "whisper_en", "reasons",
              "term_hints", "context_evidence", "local_evidence_text",
              "entity_candidates", "arbitration", "neighbor_before", "neighbor_after")
    values = {key: item.get(key) for key in fields}
    values['task_term_evidence'] = item.get('task_term_evidence') or []
    for key in ("term_hints", "context_evidence", "arbitration"):
        values[key] = values[key] or {}
    for key in ("entity_candidates", "reasons"):
        values[key] = values[key] or []
    return hashlib.sha256(json.dumps(
        values, ensure_ascii=False,
        sort_keys=True, separators=(",", ":"),
    ).encode("utf-8")).hexdigest()


def _round_two_reusable_results(
    manifest: dict,
    active_items: list[dict],
) -> dict[int, dict]:
    """Keep reviewed outputs only when both subtitle ID and stable key match."""
    active_keys = {
        int(item["subtitle_id"]): str(item.get("key", ""))
        for item in active_items
    }
    old_keys = {
        int(item["id"]): str(item.get("key", ""))
        for item in manifest.get("entries", [])
        if item.get("id") is not None
    }
    old_fingerprints = {int(item["id"]): item.get("review_input_fingerprint")
                        for item in manifest.get("entries", []) if item.get("id") is not None}
    legacy_schema = (
        str((manifest.get("options") or {}).get("schema", ""))
        != ROUND_TWO_SCHEMA
    )
    active_by_id = {
        int(item["subtitle_id"]): item for item in active_items
    }
    reusable: dict[int, dict] = {}
    for batch in (manifest.get("batches") or {}).values():
        for result in batch.get("results") or []:
            try:
                subtitle_id = int(result.get("id"))
            except (TypeError, ValueError):
                continue
            translated = str(result.get("translated", "")).strip()
            active = active_by_id.get(subtitle_id, {})
            # Old manifests have no language contract.  Never reuse one for
            # a Japanese risk queue: that would silently carry English-era
            # evidence/decisions into a different source language.
            language_source_changed = bool(
                legacy_schema
                and str((manifest.get("options") or {}).get("source_language", ""))
                != str(active.get("source_language", "en") or "en")
                and str(active.get("source_language", "en") or "en") != "en"
            )
            if (
                translated
                and subtitle_id in active_keys
                and old_keys.get(subtitle_id) in ({active_keys[subtitle_id]} | set(active.get("risk_keys") or []))
                and not language_source_changed
                and (not old_fingerprints.get(subtitle_id)
                     or old_fingerprints[subtitle_id] == _review_input_fingerprint(active))
            ):
                decision = str(result.get("decision", "")).lower()
                reusable[subtitle_id] = {
                    "id": subtitle_id,
                    "decision": (
                        decision if not legacy_schema and decision in {"keep", "replace"} else "review"
                    ),
                    "text": translated,
                    "confidence": float(result.get("confidence", 0.0) or 0.0),
                    "source_span": str(result.get("source_span", "")),
                    "errors": result.get("errors", []),
                    "reason": str(
                        result.get("reason", "旧版 Round 2 候选，仅供人工比较")
                    ),
                }
    return reusable


def _create_round_two_manifest(
    input_path: str,
    options: dict,
    active_items: list[dict],
    reusable: dict[int, dict] | None = None,
) -> dict:
    """Create a Round 2 checkpoint, optionally seeding reviewed ID results."""
    reusable = reusable or {}
    normalised_reusable = {
        subtitle_id: (
            value
            if isinstance(value, dict)
            else {
                "id": subtitle_id,
                "decision": "review",
                "text": str(value),
                "confidence": 0.0,
                "reason": "旧版 Round 2 候选，仅供人工比较",
            }
        )
        for subtitle_id, value in reusable.items()
    }
    manifest = create_manifest(
        input_path,
        options,
        ({"id": int(item["subtitle_id"]), "key": item.get("key", ""),
          "review_input_fingerprint": _review_input_fingerprint(item)}
         for item in active_items),
    )
    for batch_index, offset in enumerate(
        range(0, len(active_items), ROUND_TWO_BATCH_SIZE)
    ):
        batch = active_items[offset:offset + ROUND_TWO_BATCH_SIZE]
        ids = [int(item["subtitle_id"]) for item in batch]
        results = [
            {
                "id": subtitle_id,
                "translated": normalised_reusable[subtitle_id]["text"],
                "decision": normalised_reusable[subtitle_id]["decision"],
                "confidence": normalised_reusable[subtitle_id]["confidence"],
                "reason": normalised_reusable[subtitle_id]["reason"],
                "source_span": normalised_reusable[subtitle_id].get("source_span", ""),
                "errors": normalised_reusable[subtitle_id].get("errors", []),
            }
            for subtitle_id in ids
            if subtitle_id in normalised_reusable
        ]
        set_batch(
            manifest,
            str(batch_index),
            "success" if len(results) == len(ids) else "pending",
            ids=ids,
            results=results,
            metrics={
                **_request_metrics([], legacy_incomplete=bool(results)),
                "tokens_in": 0,
                "tokens_out": 0,
                "cost": 0.0,
                "elapsed_seconds": 0.0,
                "glossary_terms": 0,
                "response_attempts": 0,
                "migrated_results": len(results),
            },
        )
    manifest["metrics"] = {
        **_summarize_manifest_with_requests(manifest),
        "migrated_results": len(reusable),
        "seeded_batches": sum(
            bool(batch.get("results"))
            for batch in manifest.get("batches", {}).values()
        ),
    }
    return manifest


def _round_two_serial(
    items: list[dict],
    model: str,
    api_key: str,
    game: str,
    base_url: str = None,
    proxy: str = None,
    cancel_check=None,
    data_dir: str = None,
    manifest_path: str | None = None,
    input_path: str | None = None,
    resume: bool = False,
    evidence_fingerprint: str = "",
    translator=None,
    source_language: str = "en",
) -> dict[int, dict]:
    """Review risk subtitles using strict JSON and an independent manifest."""
    active_items = [item for item in _aggregate_round_two_items(items)
                    if not item.get("review_input_conflict")]
    glossary = (
        _load_glossary(game, data_dir)
        if source_language == "en" else _load_glossary(
            game, data_dir, source_language=source_language,
        )
    )
    if translator is None:
        translator = create_translator(
            api_key=api_key,
            model=model,
            temperature=0.1,
            max_tokens=Config.LLM_MAX_TOKENS,
            base_url=base_url,
            proxy=proxy,
            cancel_check=cancel_check,
        )
    options = {
        "stage": "round2",
        "schema": ROUND_TWO_SCHEMA,
        "model": model,
        "provider": Config.provider_fingerprint(base_url),
        "game": game,
        "source_language": source_language,
        "batch_size": ROUND_TWO_BATCH_SIZE,
        "evidence_fingerprint": evidence_fingerprint,
        "llm_disable_thinking": thinking_policy_report(translator),
    }
    manifest = None
    if manifest_path and input_path:
        if resume and Path(manifest_path).exists():
            manifest = load_manifest(manifest_path)
            try:
                validate_resume(manifest, input_path, options)
                active_by_id = {int(item["subtitle_id"]): item for item in active_items}
                if any(entry.get("review_input_fingerprint")
                       and int(entry["id"]) in active_by_id
                       and entry["review_input_fingerprint"] != _review_input_fingerprint(active_by_id[int(entry["id"])])
                       for entry in manifest.get("entries", [])):
                    raise ValueError("复核内容或证据已变化，需要按单元重新绑定")
            except ValueError:
                reusable = _round_two_reusable_results(manifest, active_items)
                backup = Path(manifest_path).with_suffix(
                    Path(manifest_path).suffix + ".before-rebase.bak"
                )
                if not backup.exists():
                    shutil.copy2(manifest_path, backup)
                manifest = _create_round_two_manifest(
                    input_path, options, active_items, reusable
                )
                save_manifest(manifest_path, manifest)
                log.info(
                    "Round 2 manifest rebased after risk/schema change; "
                    "preserved %d valid results",
                    len(reusable),
                )
        else:
            manifest = _create_round_two_manifest(
                input_path, options, active_items
            )
            save_manifest(manifest_path, manifest)

    decisions: dict[int, dict] = {}
    stage_started = time.time()
    total_batches = (len(active_items) + ROUND_TWO_BATCH_SIZE - 1) // ROUND_TWO_BATCH_SIZE
    for batch_index, offset in enumerate(
        range(0, len(active_items), ROUND_TWO_BATCH_SIZE),
        start=1,
    ):
        try:
            raise_if_cancelled(cancel_check)
        except PipelineCancelled:
            if manifest:
                manifest["status"] = "cancelled"
                manifest["metrics"] = _summarize_manifest_with_requests(manifest)
                save_manifest(manifest_path, manifest)
            raise
        batch = active_items[offset:offset + ROUND_TWO_BATCH_SIZE]
        batch_id = str(batch_index - 1)
        expected_ids = {int(item["subtitle_id"]) for item in batch}
        previous_metrics = dict((manifest or {}).get("batches", {}).get(batch_id, {}).get("metrics") or {})
        if manifest:
            saved = successful_batch_results(manifest, batch_id)
            if saved:
                for item in saved:
                    subtitle_id = int(item["id"])
                    decision = str(item.get("decision", "")).lower()
                    decisions[subtitle_id] = {
                        "id": subtitle_id,
                        "decision": (
                            decision if decision in {"keep", "replace"} else "review"
                        ),
                        "text": str(item["translated"]),
                        "confidence": float(item.get("confidence", 0.0) or 0.0),
                    "source_span": str(item.get("source_span", "")),
                    "errors": item.get("errors", []),
                        "reason": str(
                            item.get("reason", "旧版 Round 2 候选，仅供人工比较")
                        ),
                    }
                log.info("Round 2 batch %d/%d restored from manifest", batch_index, total_batches)
                continue
            reusable = partial_batch_results(manifest, batch_id)
            batch_corrections = {
                int(item["id"]): {
                    "id": int(item["id"]),
                    "decision": (
                        str(item.get("decision", "")).lower()
                        if str(item.get("decision", "")).lower()
                        in {"keep", "replace"}
                        else "review"
                    ),
                    "text": str(item["translated"]),
                    "confidence": float(item.get("confidence", 0.0) or 0.0),
                    "source_span": str(item.get("source_span", "")),
                    "errors": item.get("errors", []),
                    "reason": str(
                        item.get("reason", "旧版 Round 2 候选，仅供人工比较")
                    ),
                }
                for item in reusable
                if int(item["id"]) in expected_ids
            }
            set_batch(
                manifest,
                batch_id,
                "running",
                ids=sorted(expected_ids),
                results=[
                    {
                        "id": subtitle_id,
                        "translated": result["text"],
                        "decision": result["decision"],
                        "confidence": result["confidence"],
                        "reason": result["reason"],
                        "source_span": result.get("source_span", ""),
                        "errors": result.get("errors", []),
                    }
                    for subtitle_id, result in sorted(batch_corrections.items())
                ],
            )
            save_manifest(manifest_path, manifest)
        else:
            batch_corrections = {}

        relevant_terms = _relevant_glossary(batch, glossary)
        last_error: Exception | None = None
        tokens_in = int(previous_metrics.get("tokens_in") or 0)
        tokens_out = int(previous_metrics.get("tokens_out") or 0)
        response_attempts = int(previous_metrics.get("response_attempts") or 0)
        batch_started = time.time()
        previous_elapsed = float(previous_metrics.get("elapsed_seconds") or 0)
        request_observations, legacy_request_stats = _previous_request_metrics(previous_metrics)
        budget_factory = getattr(translator, "new_batch_budget", None)
        batch_budget = budget_factory() if callable(budget_factory) else None
        for attempt in range(2):
            pending = [
                item for item in batch
                if int(item["subtitle_id"]) not in batch_corrections
            ]
            if not pending:
                break
            pending_ids = {int(item["subtitle_id"]) for item in pending}
            prompt = _round_two_prompt(
                pending,
                _relevant_glossary(pending, glossary),
                source_language=source_language,
            )
            try:
                response_attempts += 1
                budgeted_call = getattr(translator, "call_with_batch_budget", None)
                before_observation = _request_observation_marker(translator)
                try:
                    if batch_budget is not None and callable(budgeted_call):
                        response, call_tokens_in, call_tokens_out = budgeted_call(prompt, batch_budget)
                    else:
                        response, call_tokens_in, call_tokens_out = translator._call_api(prompt)
                finally:
                    request_observations.append(_capture_request_observation(translator, before_observation))
                    if manifest:
                        set_batch(manifest, batch_id, "running", metrics={
                            **previous_metrics,
                            **_request_metrics(request_observations, legacy_request_stats),
                            "tokens_in": tokens_in, "tokens_out": tokens_out,
                            "response_attempts": response_attempts,
                            "elapsed_seconds": round(previous_elapsed + time.time() - batch_started, 3),
                        })
                        manifest["metrics"] = _summarize_manifest_with_requests(manifest)
                        save_manifest(manifest_path, manifest)
                tokens_in += int(call_tokens_in)
                tokens_out += int(call_tokens_out)
                raise_if_cancelled(cancel_check)
                parsed = _parse_round_two_response(
                    response,
                    pending_ids,
                    allow_partial=True,
                )
                pending_by_id = {
                    int(item["subtitle_id"]): item for item in pending
                }
                for subtitle_id, result in list(parsed.items()):
                    risk_prefixes = {
                        str(reason).split(":", 1)[0]
                        for reason in (
                            pending_by_id[subtitle_id].get("reasons") or []
                        )
                    }
                    translated = str(result.get("text", ""))
                    residue_issue = None
                    if source_language == "ja" and re.search(
                        r"[\u3040-\u30ff]", translated,
                    ):
                        residue_issue = "kana_residue"
                    elif source_language == "ko" and re.search(
                        r"[\u1100-\u11ff\u3130-\u318f\uac00-\ud7af]",
                        translated,
                    ):
                        residue_issue = "hangul_residue"
                    required_fix = risk_prefixes.intersection({
                        "kana_residue", "hangul_residue",
                    })
                    if (
                        residue_issue
                        or (
                            required_fix
                            and str(result.get("decision", "")).lower()
                            != "replace"
                        )
                    ):
                        parsed.pop(subtitle_id)
                        log.warning(
                            "Round 2 rejected subtitle #%d because source "
                            "script residue was not fixed (%s)",
                            subtitle_id,
                            residue_issue or "keep_for_residue_risk",
                        )
                batch_corrections.update(parsed)
                missing_ids = sorted(pending_ids - set(parsed))
                if manifest and parsed:
                    set_batch(
                        manifest,
                        batch_id,
                        "running",
                        ids=sorted(expected_ids),
                        results=[
                            {
                                "id": subtitle_id,
                                "translated": result["text"],
                                "decision": result["decision"],
                                "confidence": result["confidence"],
                                "reason": result["reason"],
                                "source_span": result.get("source_span", ""),
                                "errors": result.get("errors", []),
                            }
                            for subtitle_id, result
                            in sorted(batch_corrections.items())
                        ],
                    )
                    save_manifest(manifest_path, manifest)
                if missing_ids:
                    last_error = ValueError(
                        f"Round 2 missing ids after attempt {attempt + 1}: "
                        f"{missing_ids}"
                    )
                    log.warning(
                        "Round 2 batch %d/%d accepted %d results; "
                        "retrying only %d missing ids: %s",
                        batch_index,
                        total_batches,
                        len(parsed),
                        len(missing_ids),
                        missing_ids,
                    )
                else:
                    last_error = None
                    break
            except PipelineCancelled:
                if manifest:
                    set_batch(
                        manifest, batch_id, "pending", error="任务已取消",
                        error_code="cancelled",
                        metrics={
                            **_request_metrics(request_observations, legacy_request_stats),
                            "tokens_in": tokens_in, "tokens_out": tokens_out, "cost": 0.0,
                            "elapsed_seconds": round(previous_elapsed + time.time() - batch_started, 3),
                            "glossary_terms": len(relevant_terms),
                            "response_attempts": response_attempts,
                        },
                    )
                    manifest["status"] = "cancelled"
                    manifest["metrics"] = _summarize_manifest_with_requests(manifest)
                    save_manifest(manifest_path, manifest)
                raise
            except LLMAPIError as error:
                fields = error.public_fields()
                if manifest:
                    set_batch(
                        manifest,
                        batch_id,
                        "failed",
                        ids=sorted(expected_ids),
                        results=[
                            {
                                "id": subtitle_id,
                                "translated": result["text"],
                                "decision": result["decision"],
                                "confidence": result["confidence"],
                                "reason": result["reason"],
                                "source_span": result.get("source_span", ""),
                                "errors": result.get("errors", []),
                            }
                            for subtitle_id, result
                            in sorted(batch_corrections.items())
                        ],
                        error=fields["message"],
                        error_code=fields["error_code"],
                        upstream_status=fields["upstream_status"],
                        metrics={
                            **_request_metrics(request_observations, legacy_request_stats),
                            "tokens_in": tokens_in,
                            "tokens_out": tokens_out,
                            "cost": 0.0,
                            "elapsed_seconds": round(
                                previous_elapsed + time.time() - batch_started, 3
                            ),
                            "glossary_terms": len(relevant_terms),
                            "response_attempts": response_attempts,
                        },
                    )
                    manifest["status"] = "failed"
                    manifest["metrics"] = _summarize_manifest_with_requests(manifest)
                    save_manifest(manifest_path, manifest)
                raise
            except Exception as error:
                last_error = error
                log.warning(
                    "Round 2 batch %d/%d returned invalid structured output "
                    "(attempt %d/2); response details were discarded",
                    batch_index,
                    total_batches,
                    attempt + 1,
                )

        missing_ids = sorted(expected_ids - set(batch_corrections))
        if missing_ids:
            if manifest:
                fields = TranslationIncompleteError("round2", batch_id, missing_ids).public_fields()
                set_batch(
                    manifest,
                    batch_id,
                    "failed",
                    ids=sorted(expected_ids),
                    results=[
                        {
                            "id": subtitle_id,
                            "translated": result["text"],
                            "decision": result["decision"],
                            "confidence": result["confidence"],
                            "reason": result["reason"],
                            "source_span": result.get("source_span", ""),
                            "errors": result.get("errors", []),
                        }
                        for subtitle_id, result
                        in sorted(batch_corrections.items())
                    ],
                    error=fields["message"],
                    error_code=fields["error_code"],
                    upstream_status=fields["upstream_status"],
                    diagnostic=fields["diagnostic"],
                    metrics={
                        **_request_metrics(request_observations, legacy_request_stats),
                        "tokens_in": tokens_in,
                        "tokens_out": tokens_out,
                        "cost": 0.0,
                        "elapsed_seconds": round(
                            previous_elapsed + time.time() - batch_started, 3
                        ),
                        "glossary_terms": len(relevant_terms),
                        "response_attempts": response_attempts,
                    },
                )
                manifest["status"] = "partial"
                save_manifest(manifest_path, manifest)
            decisions.update(batch_corrections)
            continue

        decisions.update(batch_corrections)
        if manifest:
            estimate_cost = getattr(translator, "_estimate_cost", None)
            batch_cost = (
                float(estimate_cost(tokens_in, tokens_out))
                if callable(estimate_cost) else 0.0
            )
            set_batch(
                manifest,
                batch_id,
                "success",
                ids=sorted(expected_ids),
                results=[
                    {
                        "id": subtitle_id,
                        "translated": batch_corrections[subtitle_id]["text"],
                        "decision": batch_corrections[subtitle_id]["decision"],
                        "confidence": batch_corrections[subtitle_id]["confidence"],
                        "reason": batch_corrections[subtitle_id]["reason"],
                        "source_span": batch_corrections[subtitle_id].get("source_span", ""),
                        "errors": batch_corrections[subtitle_id].get("errors", []),
                    }
                    for subtitle_id in sorted(batch_corrections)
                ],
                metrics={
                    **_request_metrics(request_observations, legacy_request_stats),
                    "tokens_in": int(tokens_in),
                    "tokens_out": int(tokens_out),
                    "cost": round(batch_cost, 8),
                    "elapsed_seconds": round(
                        previous_elapsed + time.time() - batch_started, 3
                    ),
                    "glossary_terms": len(relevant_terms),
                    "response_attempts": response_attempts,
                },
            )
            save_manifest(manifest_path, manifest)
        log.info("Round 2 batch %d/%d completed", batch_index, total_batches)

    if manifest:
        failed = any(
            batch.get("state") == "failed"
            for batch in manifest.get("batches", {}).values()
        )
        manifest["status"] = "partial" if failed else "completed"
        manifest["metrics"] = {
            **_summarize_manifest_with_requests(manifest),
            "parallelism": 1,
            "wall_seconds": round(
                time.time() - stage_started, 3
            ),
        }
        save_manifest(manifest_path, manifest)
    return decisions


def _round_two(
    items: list[dict],
    model: str,
    api_key: str,
    game: str,
    base_url: str = None,
    proxy: str = None,
    cancel_check=None,
    data_dir: str = None,
    manifest_path: str | None = None,
    input_path: str | None = None,
    resume: bool = False,
    evidence_fingerprint: str = "",
    source_language: str = "en",
    parallelism: int | None = None,
) -> dict[int, dict]:
    """Run independent Round 2 batches concurrently (2..4 workers) with safe 429 fallback."""
    active_items = [item for item in _aggregate_round_two_items(items)
                    if not item.get("review_input_conflict")]
    if len(active_items) <= ROUND_TWO_BATCH_SIZE:
        return _round_two_serial(
            active_items, model, api_key, game,
            base_url=base_url,
            proxy=proxy,
            cancel_check=cancel_check,
            data_dir=data_dir,
            manifest_path=manifest_path,
            input_path=input_path,
            resume=resume,
            evidence_fingerprint=evidence_fingerprint,
            source_language=source_language,
        )

    prior_manifest = None
    prior_decisions = {}
    if resume and manifest_path and input_path and Path(manifest_path).exists():
        prior_manifest = load_manifest(manifest_path)
        prior_decisions = _round_two_reusable_results(prior_manifest, active_items)
        expected_options = {
            "stage": "round2", "schema": ROUND_TWO_SCHEMA, "model": model,
            "provider": Config.provider_fingerprint(base_url), "game": game,
            "source_language": source_language, "batch_size": ROUND_TWO_BATCH_SIZE,
            "evidence_fingerprint": evidence_fingerprint,
            "llm_disable_thinking": thinking_policy_report(None),
        }
        try:
            validate_resume(prior_manifest, input_path, expected_options)
        except ValueError:
            backup = Path(manifest_path + ".before-rebase.bak")
            if not backup.exists():
                shutil.copy2(manifest_path, backup)
        else:
            if (set(prior_decisions) == {int(item["subtitle_id"]) for item in active_items}
                    and all(batch.get("state") == "success"
                            for batch in prior_manifest.get("batches", {}).values())):
                log.info("Round 2 restored entirely from manifest; no API preflight required")
                raise_if_cancelled(cancel_check)
                return prior_decisions

    # One translator owns one thread-safe httpx.Client, so all Round 2
    # requests share keep-alive connections instead of handshaking per batch.
    shared_translator = create_translator(
        api_key=api_key,
        model=model,
        temperature=0.1,
        max_tokens=Config.LLM_MAX_TOKENS,
        base_url=base_url,
        proxy=proxy,
        cancel_check=cancel_check,
    )
    preflight = getattr(shared_translator, "preflight", None)
    if callable(preflight):
        log.info("Round 2 API/model permission preflight")
        preflight()

    from concurrent.futures import FIRST_COMPLETED, ThreadPoolExecutor, wait

    batches = [
        active_items[offset:offset + ROUND_TWO_BATCH_SIZE]
        for offset in range(0, len(active_items), ROUND_TWO_BATCH_SIZE)
    ]
    decisions: dict[int, dict] = dict(prior_decisions)
    batch_metrics: dict[int, dict] = {}
    part_paths: dict[int, Path] = {}
    rate_limited = False
    fatal_error: BaseException | None = None
    stage_started = time.time()
    options = {
        "stage": "round2", "schema": ROUND_TWO_SCHEMA, "model": model,
        "provider": Config.provider_fingerprint(base_url), "game": game,
        "source_language": source_language, "batch_size": ROUND_TWO_BATCH_SIZE,
        "evidence_fingerprint": evidence_fingerprint,
        "llm_disable_thinking": thinking_policy_report(shared_translator),
    }
    if prior_manifest:
        for index, batch in enumerate(batches):
            ids = {int(item["subtitle_id"]) for item in batch}
            previous = prior_manifest.get("batches", {}).get(str(index), {})
            if set(previous.get("ids") or []) == ids:
                batch_metrics[index] = dict(previous.get("metrics") or {})
    work_indices = [index for index, batch in enumerate(batches)
                    if any(int(item["subtitle_id"]) not in decisions for item in batch)]
    if len(work_indices) > 1:
        # Coarse 200-char bucketed LPT: dispatch substantially heavier Round 2
        # batches first to cut tail latency while preserving chronological order
        # across similarly sized batches.
        work_indices.sort(
            key=lambda idx: (
                -(
                    sum(
                        len(str(item.get("english") or item.get("source_text") or ""))
                        + len(str(item.get("translated") or ""))
                        for item in batches[idx]
                    )
                    // 200
                ),
                idx,
            )
        )

    def part_manifest(index: int) -> str | None:
        if not manifest_path:
            return None
        path = Path(f"{manifest_path}.part-{index:04d}")
        part_paths[index] = path
        if prior_manifest and input_path:
            # Seed this original batch, including accepted partial IDs. Each
            # worker writes a private checkpoint; only the coordinator writes
            # the combined manifest, so there is no concurrent JSON writer.
            seed_decisions = dict(decisions)
            if path.exists():
                old_part = load_manifest(str(path))
                try:
                    validate_resume(old_part, input_path, options)
                except ValueError:
                    pass
                else:
                    seed_decisions.update(_round_two_reusable_results(old_part, batches[index]))
            seed = _create_round_two_manifest(input_path, options, batches[index], seed_decisions)
            if index in batch_metrics:
                seed["batches"]["0"]["metrics"] = dict(batch_metrics[index])
            save_manifest(str(path), seed)
        return str(path)

    def run_batch(index: int) -> tuple[int, dict[int, dict], dict]:
        part_path = part_manifest(index)
        result = _round_two_serial(
            batches[index],
            model,
            api_key,
            game,
            base_url=base_url,
            proxy=proxy,
            cancel_check=cancel_check,
            data_dir=data_dir,
            manifest_path=part_path,
            input_path=input_path,
            resume=True,
            evidence_fingerprint=evidence_fingerprint,
            translator=shared_translator,
            source_language=source_language,
        )
        metrics: dict = {}
        if part_path and Path(part_path).exists():
            part = load_manifest(part_path)
            metrics = dict(
                (part.get("batches", {}).get("0", {}).get("metrics") or {})
            )
        return index, result, metrics

    r2_workers = 2 if parallelism is None else max(2, min(4, int(parallelism)))
    pool = ThreadPoolExecutor(max_workers=r2_workers)
    pending = {}
    next_index = 0
    try:
        while next_index < len(work_indices) and len(pending) < r2_workers:
            index = work_indices[next_index]
            future = pool.submit(run_batch, index)
            pending[future] = index
            next_index += 1
        while pending:
            raise_if_cancelled(cancel_check)
            completed, _ = wait(
                pending,
                timeout=0.2,
                return_when=FIRST_COMPLETED,
            )
            for future in completed:
                pending.pop(future, None)
                try:
                    index, result, metrics = future.result()
                    decisions.update(result)
                    batch_metrics[index] = metrics
                except LLMTransientError as error:
                    if error.status_code == 429:
                        rate_limited = True
                        log.warning(
                            "Round 2 provider rate-limited concurrent requests; "
                            "remaining batches will run serially"
                        )
                    else:
                        fatal_error = error
                except BaseException as error:
                    fatal_error = error
            if not rate_limited and fatal_error is None:
                while next_index < len(work_indices) and len(pending) < 2:
                    index = work_indices[next_index]
                    future = pool.submit(run_batch, index)
                    pending[future] = index
                    next_index += 1
    except BaseException as error:
        fatal_error = error
    finally:
        for future in pending:
            future.cancel()
        pool.shutdown(wait=True, cancel_futures=True)

    # Workers can finish while cancellation/failure is being handled. Their
    # checkpoints are authoritative and include accepted partial ID results.
    part_records: dict[int, dict] = {}
    for index, part_path in part_paths.items():
        if part_path.exists():
            part = load_manifest(str(part_path))
            part_records[index] = dict(part.get("batches", {}).get("0") or {})
            decisions.update(_round_two_reusable_results(part, batches[index]))
            batch_metrics[index] = dict(part_records[index].get("metrics") or {})

    options = {
        "stage": "round2",
        "schema": ROUND_TWO_SCHEMA,
        "model": model,
        "provider": Config.provider_fingerprint(base_url),
        "game": game,
        "source_language": source_language,
        "batch_size": ROUND_TWO_BATCH_SIZE,
        "evidence_fingerprint": evidence_fingerprint,
        "llm_disable_thinking": thinking_policy_report(shared_translator),
    }

    def save_combined_manifest() -> None:
        if not manifest_path or not input_path:
            return
        combined = _create_round_two_manifest(
            input_path,
            options,
            active_items,
            decisions,
        )
        for index, metrics in batch_metrics.items():
            batch = combined.get("batches", {}).get(str(index))
            if batch is not None:
                batch["metrics"] = dict(metrics)
                part = part_records.get(index, {})
                if part.get("state") in {"failed", "pending"}:
                    batch["state"] = part["state"]
                for key in ("error", "error_code", "upstream_status", "diagnostic", "attempts"):
                    if key in part:
                        batch[key] = part[key]
        combined["metrics"] = {
            **_summarize_manifest_with_requests(combined),
            "parallelism": 2,
            "rate_limit_downgraded": rate_limited,
            "wall_seconds": round(time.time() - stage_started, 3),
            "cumulative_wall_seconds": round(
                float((prior_manifest or {}).get("metrics", {}).get(
                    "cumulative_wall_seconds", (prior_manifest or {}).get("metrics", {}).get("wall_seconds", 0),
                )) + time.time() - stage_started, 3,
            ),
            "resumed_batches_skipped": len(batches) - len(work_indices),
        }
        combined["status"] = (
            "cancelled" if isinstance(fatal_error, PipelineCancelled) else
            "failed" if fatal_error is not None else
            "completed" if all(
                batch.get("state") == "success"
                for batch in combined["batches"].values()
            ) else "partial"
        )
        save_manifest(manifest_path, combined)

    save_combined_manifest()
    if fatal_error is not None:
        raise fatal_error

    if rate_limited or next_index < len(work_indices):
        result = _round_two_serial(
            active_items,
            model,
            api_key,
            game,
            base_url=base_url,
            proxy=proxy,
            cancel_check=cancel_check,
            data_dir=data_dir,
            manifest_path=manifest_path,
            input_path=input_path,
            resume=bool(manifest_path and input_path),
            evidence_fingerprint=evidence_fingerprint,
            translator=shared_translator,
            source_language=source_language,
        )
        if manifest_path and Path(manifest_path).exists():
            combined = load_manifest(manifest_path)
            combined.setdefault("metrics", {}).update({
                "parallelism": 1,
                "rate_limit_downgraded": True,
            })
            save_manifest(manifest_path, combined)
        decisions = result

    if manifest_path and Path(manifest_path).exists():
        for part_path in part_paths.values():
            part_path.unlink(missing_ok=True)
            Path(str(part_path) + ".before-rebase.bak").unlink(missing_ok=True)
    return decisions


def _collect_local_evidence(
    video_path: str,
    risk_path: str,
    results_path: str,
    evidence_dir: str,
    model: str,
    cancel_check=None,
    include_keys: set[str] | None = None,
    source_language: str = "en",
    media_offset_ms: int = 0,
    media_end_ms: int | None = None,
    youtube_single_source: bool = False,
    warm_listener=None,
) -> None:
    """Load Whisper once and transcribe all audio-dependent risk windows."""
    generated_items = load_generated_risks(risk_path)
    results_payload = load_round2_results(results_path)
    result_by_key = {
        item["key"]: dict(item)
        for item in results_payload.get("items", [])
        if item.get("key")
    }
    if youtube_single_source and source_language == "en":
        from pipeline.listening import collect
        collect(video_path, evidence_dir, generated_items, result_by_key, include_keys or set(),
                _run_cancellable, cancel_check, media_offset_ms=media_offset_ms,
                media_end_ms=media_end_ms, warm=warm_listener)
        save_round2_results(results_path, result_by_key.values(),
                            metrics=results_payload.get("metrics", {}),
                            risk_sha256=file_sha256(risk_path))
        return
    evidence_items = [
        item
        for item in generated_items
        if item.get("needs_audio_evidence", False)
        and (
            include_keys is None
            or str(item.get("key", "")) in include_keys
        )
    ]
    windows = build_windows(evidence_items)
    if not windows:
        log.info("No risk item needs local audio evidence")
        return

    evidence_path = Path(evidence_dir)
    evidence_path.mkdir(parents=True, exist_ok=True)
    import uuid
    from pipeline.local_transcribe import window_evidence
    attempt_id = uuid.uuid4().hex
    items_by_key = {item["key"]: item for item in evidence_items}
    windows_path = evidence_path / "windows.json"
    specifications = []
    selected_windows = []
    for index, window in enumerate(windows, start=1):
        start_ms = max(window.start_ms, int(media_offset_ms))
        end_ms = min(window.end_ms, media_end_ms) if media_end_ms is not None else window.end_ms
        if end_ms <= start_ms:
            continue
        selected_windows.append(window)
        specifications.append({
            "index": index,
            "start": (start_ms - media_offset_ms) / 1000,
            "end": (end_ms - media_offset_ms) / 1000,
            "source_start_ms": start_ms,
            "source_end_ms": end_ms,
            "media_offset_ms": media_offset_ms,
            "output": str(evidence_path / f"risk-window-{index:03d}-{attempt_id}.whisper.srt"),
        })
    if not specifications:
        log.info("No local audio evidence window overlaps the selected video")
        return
    _atomic_json(str(windows_path), specifications)
    # Keep the shared diagnostic snapshot, but bind the worker to this invocation.
    request_path = evidence_path / f"windows-{attempt_id}.json"
    _atomic_json(str(request_path), specifications)
    script = PROJECT_ROOT / "pipeline" / "tools" / "whisper_transcribe.py"
    command = [
        sys.executable,
        str(script),
        video_path,
        "--windows-json",
        str(request_path),
        "--model",
        model,
        "--language",
        normalize_language_pair({"source_language": source_language})[
            "source_language"
        ],
        "--beam-size",
        "5",
    ]
    try:
        returncode = _run_cancellable(command, cancel_check)
    finally:
        request_path.unlink(missing_ok=True)
    raise_if_cancelled(cancel_check)

    collected = {}
    for window, specification in zip(selected_windows, specifications):
        output = Path(specification["output"])
        raise_if_cancelled(cancel_check)
        rows = []
        if output.is_file():
            try:
                rows = parse_srt(str(output))
                if media_offset_ms:
                    for row in rows:
                        row.start = ms_to_timestamp(timestamp_to_ms(row.start) + media_offset_ms)
                        row.end = ms_to_timestamp(timestamp_to_ms(row.end) + media_offset_ms)
                    staging = output.with_suffix(".tmp")
                    try:
                        save_srt(str(staging), rows)
                        os.replace(staging, output)
                    finally:
                        staging.unlink(missing_ok=True)
            except (OSError, ValueError):
                rows = []
        for key, matched in window_evidence(rows, items_by_key, window.keys):
            group = collected.setdefault(key, [])
            group.append((output, matched, rows if len(window.keys) == 1 else []))
    for index, (key, group) in enumerate(collected.items()):
        item = result_by_key.setdefault(key, {"key": key})
        matched = [row for _, part, _ in group for row in part]
        output, _, context = group[0]
        nearby = not matched and len(group) == 1 and any(r.text.strip() for r in context)
        incomplete = len(group) > 1 and any(not part for _, part, _ in group)
        if len(group) > 1 and matched:
            # Keep the complete evidence artifact per key, including partial recovery.
            output = evidence_path / f"risk-key-{index:03d}-{attempt_id}.srt"
            staging = output.with_suffix(".tmp")
            try:
                save_srt(str(staging), [Subtitle(i, r.start, r.end, r.text)
                                        for i, r in enumerate(matched, 1)])
                os.replace(staging, output)
            finally:
                staging.unlink(missing_ok=True)
        item["local_evidence"] = str(output) if matched or nearby else ""
        item["local_evidence_text"] = " ".join(r.text for r in (context if nearby else matched))
        item["state"] = "pending" if matched and not incomplete else "failed"
        item["local_error"] = ("local whisper partial" if incomplete else "" if matched
                               else "local whisper context only" if nearby
                               else f"local whisper exit {returncode}" if returncode
                               else "local whisper empty")
    save_round2_results(
        results_path,
        result_by_key.values(),
        metrics=results_payload.get("metrics", {}),
        risk_sha256=file_sha256(risk_path),
    )


def _run_cancellable(command: list[str], cancel_check=None, emit=None) -> int:
    """Stream a child process through logging and stop its process group on cancel."""
    options = {
        "cwd": PROJECT_ROOT,
        "stdout": subprocess.PIPE,
        "stderr": subprocess.STDOUT,
        "text": True,
        "encoding": "utf-8",
        "errors": "replace",
    }
    if os.name == "nt":
        options["creationflags"] = subprocess.CREATE_NEW_PROCESS_GROUP
    else:
        options["start_new_session"] = True
    process = subprocess.Popen(command, **options)
    from pipeline.process_output import OutputBuffer
    lines = OutputBuffer()

    def read_output() -> None:
        try:
            assert process.stdout is not None
            for line in process.stdout:
                if not lines.offer(line):
                    break
        finally:
            lines.offer(None)
            if process.stdout is not None:
                process.stdout.close()

    reader = threading.Thread(target=read_output, daemon=True)

    def stop_process() -> None:
        if process.poll() is not None:
            return
        try:
            if os.name == "nt":
                process.send_signal(signal.CTRL_BREAK_EVENT)
            else:
                os.killpg(process.pid, signal.SIGTERM)
            process.wait(timeout=3)
        except (OSError, subprocess.TimeoutExpired):
            try:
                if os.name != "nt":
                    os.killpg(process.pid, signal.SIGKILL)
                process.kill()
            except OSError:
                pass
            try:
                process.wait(timeout=3)
            except (OSError, subprocess.TimeoutExpired):
                log.warning("Whisper 子进程未确认退出")

    try:
        reader.start()
        while True:
            raise_if_cancelled(cancel_check)
            try:
                line = lines.get(timeout=0.2)
            except queue.Empty:
                if process.poll() is not None:
                    # A descendant can inherit the pipe after the worker exits.
                    reader.join(timeout=1)
                    if reader.is_alive() or lines.empty():
                        break
                continue
            if line is None:
                break
            message = _whisper_progress(line)
            if message:
                log.info(message)
                if emit is not None:
                    emit(message)
        process.wait(timeout=5)
        return process.returncode
    except BaseException:
        stop_process()
        raise
    finally:
        lines.stopped.set()
        if reader.ident is not None:
            reader.join(timeout=1)
        if process.stdout is not None and not reader.is_alive():
            process.stdout.close()


def _whisper_progress(line: str) -> str:
    """Only publish known status messages. Tracebacks can contain local paths."""
    status = re.sub(r"^\d\d:\d\d:\d\d \[(?:INFO|WARNING|ERROR)\]\s*", "", line.strip()).strip()
    if re.fullmatch(
        r"Whisper loading complete|Whisper 语音识别|音频提取完成 \(16kHz, mono, WAV\)"
        r"|\[1/3\] 加载模型\.\.\.|\[2/3\] 开始识别\.\.\.|\[2/3\] 识别进度: \d{1,3}%"
        r"|模型加载耗时: [\d.]+s|识别耗时: [\d.]+s|字幕条数: \d+|完成!"
        r"|Loading Whisper model once for \d+ risk windows|Risk window \d+/\d+: [\d.]+s-[\d.]+s",
        status,
    ):
        return f"Whisper: {status}"
    if "out of memory" in status.lower():
        return "Whisper: 显存或内存不足"
    return ""


def _atomic_json(path: str, payload: dict) -> None:
    target = Path(path)
    temp = target.with_suffix(target.suffix + ".tmp")
    temp.write_text(
        json.dumps(payload, ensure_ascii=False, indent=2),
        encoding="utf-8",
    )
    os.replace(temp, target)


def _evidence_fingerprint(items: list[dict], video_context: dict | None = None) -> str:
    evidence = [{
        "key": item.get("key", ""),
        "source_text": item.get("source_text", item.get("english", "")),
        "translated": item.get("translated", ""),
        "context_evidence": item.get("context_evidence") or {},
        "local_evidence_text": item.get("local_evidence_text", ""),
        "local_error": item.get("local_error", ""),
        "term_hints": item.get("term_hints") or {},
        "entity_candidates": item.get("entity_candidates") or [],
    } for item in items]
    if video_context:
        local = {k: video_context[k] for k in ("video_context", "job_glossary_overrides")
                 if video_context.get(k)}
        if local:
            evidence.append({"job_context": local})
        evidence.append({"scope": {key: video_context.get(key)
                                    for key in ("clip_start_ms", "clip_end_ms", "task_evidence_sha256")}})
    encoded = json.dumps(
        evidence,
        ensure_ascii=False,
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return hashlib.sha256(encoded).hexdigest()


def _manifest_metrics(path: str) -> dict:
    if not Path(path).exists():
        return {}
    manifest = load_manifest(path)
    return {**(manifest.get("metrics") or {}),
            "request_stats": _summarize_manifest_with_requests(manifest)["request_stats"]}


def _write_pipeline_metrics(
    paths: dict[str, str],
    candidates: list,
    risks: list,
    primary_count: int,
    secondary_count: int,
) -> dict:
    dual_source_matches = sum(
        bool(item.capcut_en.strip() and item.whisper_en.strip())
        for item in candidates
    )
    risk_count = len(risks)
    review_required_count = sum(
        bool(
            item.get("review_required", False)
            if isinstance(item, dict)
            else item.review_required
        )
        for item in risks
    )
    audio_count = sum(
        bool(
            item.get("needs_audio_evidence", False)
            if isinstance(item, dict)
            else item.needs_audio_evidence
        )
        for item in risks
    )
    union_count = len(candidates)
    display_metrics = {}
    if Path(paths["final"]).is_file():
        from pipeline.postprocess.validate import validate_display_cues
        final_cues = parse_srt(paths["final"])
        dry_run_placeholders = any(
            str(item.text).lstrip().startswith("[待翻译]")
            for item in final_cues
        )
        display_report = validate_display_cues(
            final_cues, raise_on_error=False,
            allow_source_residue=dry_run_placeholders,
        )
        durations = [
            timestamp_to_ms(item.end) - timestamp_to_ms(item.start)
            for item in final_cues
        ]
        from pipeline.preprocess.cue_classifier import (
            has_cjk_content, is_pure_sfx_annotation,
        )
        untranslated_source_cues = sum(
            1 for item in final_cues
            if str(item.text or "").strip()
            and not has_cjk_content(str(item.text))
            and not is_pure_sfx_annotation(str(item.text))
        )
        display_metrics = {
            "display_cues": len(final_cues),
            "display_errors": len(display_report.errors),
            "display_warnings": len(display_report.warnings),
            "short_display_rate": round(
                sum(duration < 1_000 for duration in durations)
                / max(len(durations), 1), 4,
            ),
            "long_display_rate": round(
                sum(duration > 7_000 for duration in durations)
                / max(len(durations), 1), 4,
            ),
            "untranslated_source_cues": untranslated_source_cues,
        }
    request_observations = []
    legacy_request_batches = 0
    for stage in ("round1_manifest", "round2_manifest"):
        if Path(paths[stage]).is_file():
            stage_manifest = load_manifest(paths[stage])
            stage_stats = _summarize_manifest_with_requests(stage_manifest)["request_stats"]
            legacy_request_batches += stage_stats["legacy_batches_without_stats"]
            for batch in (stage_manifest.get("batches") or {}).values():
                observations, _ = _previous_request_metrics(batch.get("metrics"))
                request_observations.extend(observations)
    round2_metrics = _manifest_metrics(paths['round2_manifest'])
    if paths.get('round2_results') and Path(paths['round2_results']).is_file():
        result_metrics = load_round2_results(paths['round2_results']).get('metrics') or {}
        if 'round2_summary' in result_metrics:
            round2_metrics['round2_summary'] = result_metrics['round2_summary']
    payload = {
        "schema_version": 1,
        "round1": _manifest_metrics(paths["round1_manifest"]),
        "round2": round2_metrics,
        "request_stats": _aggregate_request_observations(request_observations, legacy_request_batches),
        "quality": {
            "primary_subtitles": primary_count,
            "secondary_subtitles": secondary_count,
            "union_subtitles": union_count,
            "dual_source_matches": dual_source_matches,
            "dual_source_match_rate": round(
                dual_source_matches / max(union_count, 1), 4
            ),
            "risk_count": risk_count,
            "risk_rate": round(risk_count / max(union_count, 1), 4),
            "review_required_count": review_required_count,
            "review_required_rate": round(
                review_required_count / max(union_count, 1), 4
            ),
            "advisory_count": risk_count - review_required_count,
            "audio_evidence_count": audio_count,
            "audio_evidence_rate": round(
                audio_count / max(risk_count, 1), 4
            ),
            **display_metrics,
        },
    }
    _atomic_json(paths["metrics"], payload)
    return payload


def _apply_accepted_reconstructions(
    union_path: str,
    units: dict,
    rebuilt: dict,
) -> tuple[int, set[str]]:
    """将 acceptance gate 通过的 canonical_after 原子式写回 Round1 union。"""
    union_subs = parse_srt(union_path)
    by_time = {
        (unit.start_ms, unit.end_ms): unit for unit in units.values()
    }
    replaced = 0
    applied_keys: set[str] = set()
    for sub in union_subs:
        unit = by_time.get((
            timestamp_to_ms(sub.start), timestamp_to_ms(sub.end),
        ))
        entry = rebuilt.get(unit.key) if unit else None
        if (
            entry
            and entry.get("acceptance") == "accepted"
            and entry.get("text")
        ):
            sub.text = entry["text"]
            replaced += 1
            applied_keys.add(unit.key)
    save_srt(union_path, union_subs)
    return replaced, applied_keys


def run_long_video(
    capcut_en: str,
    whisper_en: str,
    output: str,
    model: str,
    api_key: str,
    batch_size: int,
    game: str,
    resume: bool,
    video: str | None = None,
    local_whisper: bool = False,
    dry_run: bool = False,
    base_url: str = None,
    proxy: str = None,
    cancel_check=None,
    progress_callback=None,
    data_dir: str = None,
    round2_model: str | None = None,
    video_context: dict | None = None,
    source_language: str = "en",
    target_language: str = "zh-CN",
    progress_detail_callback=None,
    diagnostic_callback=None,
    translation_parallelism: int = 3,
    segment_ready_callback=None,
    segment_seconds: float = 900,
    source_locator: dict | None = None,
    manifest_storage: str | None = None,
    display_layout: str = "legacy",
) -> int:
    language_pair = normalize_language_pair({
        "source_language": source_language,
        "target_language": target_language,
    })
    source_language = language_pair["source_language"]
    target_language = language_pair["target_language"]
    round2_model = str(round2_model or model).strip()
    paths = _stage_paths(output, source_language)
    if display_layout not in ("legacy", "balanced-v1"):
        raise ValueError("unsupported display layout")
    try:
        manifest_storage = manifest_storage_for_job(
            paths["round1_manifest"], manifest_storage, resume=resume)
    except (OSError, ValueError) as error:
        raise ValueError("源输入已冻结或清单存储格式不匹配；请用原快照和原格式续跑。") from error
    raise_if_cancelled(cancel_check)
    # A local clipped download is zero-based, while canonical cues use the
    # original coordinates. Never authorize bounds from title metadata.
    from pipeline.media_timeline import probe_media_duration_ms
    duration_ms = probe_media_duration_ms(video)
    video_context = dict(video_context or {})
    video_context.pop('_media_end_ms', None)
    if duration_ms is not None:
        video_context['_media_end_ms'] = duration_ms + int(video_context.get('clip_start_ms', 0) or 0)
    primary_source_srt = capcut_en
    task_pack = (video_context or {}).get("task_evidence")
    frozen_paid_source = False
    source_resume_checked = False
    if task_pack:
        from pipeline.task_evidence import validate_pack, apply_source_patches, pack_sha256
        original_primary = parse_srt(capcut_en)
        task_pack = validate_pack(task_pack, original_primary, source_language)
        patched_primary, patch_records = apply_source_patches(original_primary, task_pack)
        video_context = {**(video_context or {}), "task_evidence": task_pack,
                         "task_evidence_sha256": pack_sha256(task_pack)}
        if patch_records:
            task_source = str(Path(output).with_suffix(".task-source.srt"))
            same_source = Path(capcut_en).resolve() == Path(whisper_en).resolve()
            effective_secondary = task_source if same_source else whisper_en
            if resume:
                frozen_paid_source = _validate_paid_source_resume(
                    paths, task_source, effective_secondary, source_language, data_dir, video_context)
                source_resume_checked = True
            if frozen_paid_source:
                # Reuse the frozen patch artifact; never rewrite it or its audit.
                if parse_srt(task_source) != patched_primary:
                    raise ValueError("付费任务的源输入已冻结；请用原快照续跑，或新建任务。")
            else:
                # A separate atomic source version keeps original media evidence intact.
                temporary = task_source + f".{os.getpid()}.tmp"
                save_srt(temporary, patched_primary)
                os.replace(temporary, task_source)
                _atomic_json(task_source + ".audit.json", {"patches": patch_records,
                    "evidence_sha256": pack_sha256(task_pack), "global_data_changed": False,
                    "human_gold": False})
            capcut_en = task_source
            if same_source:
                whisper_en = task_source
    if resume and not source_resume_checked:
        frozen_paid_source = _validate_paid_source_resume(
            paths, capcut_en, whisper_en, source_language, data_dir, video_context)
    candidates, primary_count, secondary_count = _write_union(
        capcut_en, whisper_en, paths["union"], source_language=source_language,
        display_map_path=paths["display_map"],
        resume=resume, data_dir=data_dir, video_context=video_context,
        **({"frozen_paid_source": frozen_paid_source} if frozen_paid_source else {}),
    )
    log.info(
        "%s union completed: %d entries -> %s",
        source_language, len(candidates), Path(paths["union"]).name,
    )
    from pipeline.main import run_pipeline, _round_one_entity_policy

    # 阶段 D：高风险源文本重建（仅 unresolved/低置信冲突句；en/dry-run/resume 保护）
    if source_language in {"ja", "ko"} and not dry_run and not frozen_paid_source and (
        not resume or not Path(paths["round1"]).exists()
    ):
        from pipeline.preprocess.source_arbitration import arbitrate_candidates
        from pipeline.preprocess.source_reconstruction import (
            reconstruct_sources, should_reconstruct,
        )
        from pipeline.translate.llm import OpenAICompatibleTranslator
        units = arbitrate_candidates(
            candidates, source_language=source_language, data_dir=data_dir,
        )
        high_risk = [u for u in units.values() if should_reconstruct(u)]
        if high_risk:
            log.info(
                "Source reconstruction: %d high-risk units (cap %d)",
                len(high_risk), 25,
            )
            from pipeline import reconstruction_binding
            preparation = reconstruction_binding.begin(paths, source_language, _atomic_json)
            translator = OpenAICompatibleTranslator(
                api_key=api_key, model=model, base_url=base_url,
                proxy=proxy, cancel_check=cancel_check,
            )
            try:
                rebuilt = reconstruct_sources(
                    units, candidates, source_language=source_language,
                    data_dir=data_dir, translator=translator, max_units=25,
                    trace_path=paths["reconstruction_trace"],
                    cancel_check=cancel_check,
                )
            finally:
                close = getattr(translator, "close", None)
                if close is not None:
                    close()
            replaced = reconstruction_binding.publish(
                paths, source_language, preparation, units, rebuilt,
                _apply_accepted_reconstructions, _atomic_json,
            )
            if rebuilt:
                log.info(
                    "Source reconstruction: replaced %d/%d union rows",
                    replaced, len(rebuilt),
                )
            else:
                log.info(
                    "Source reconstruction: 0 resolved results "
                    "(trace still saved at %s)",
                    paths["reconstruction_trace"],
                )
        else:
            log.info("Source reconstruction: 0 high-risk units eligible")

    if task_pack:
        from pipeline.task_evidence import rebind_terms_to_canonical
        task_pack = rebind_terms_to_canonical(task_pack, parse_srt(paths["union"]), source_language)
        video_context = {**video_context, "task_evidence": task_pack}
        _atomic_json(paths["final"] + ".task-evidence.json", task_pack)

    review_context = video_context
    if source_language == "en" and video_context.get("youtube_single_source"):
        from pipeline.preprocess.english_asr import english_alerts
        alerts = english_alerts(parse_srt(primary_source_srt),
                                profile="combined" if game == "wuwa" else "generic")
        review_context = {**video_context, "_asr_alerts": alerts}

    cue_classes: dict[int, CueClass] = {}
    round1_input = paths["union"]
    round1_output = paths["round1"]
    if source_language == "en":
        cue_classes = _prepare_en_translation_input(
            paths["union"], paths["translation_input"], data_dir=data_dir,
            **({"preserve_existing": True} if frozen_paid_source else {}),
        )
        round1_input = paths["translation_input"]
        round1_output = paths["round1_translation"]
        class_counts = {
            cue_class.value: sum(
                value == cue_class for value in cue_classes.values()
            )
            for cue_class in CueClass
        }
        log.info("English cue classification: %s", class_counts)

    if source_locator is not None:
        from tools.source_concerns import write_source_concerns
        report_terms = _load_glossary(game, data_dir, source_language=source_language)
        report_binding = {'source_sha256': file_sha256(paths['union']),
            'cue_classes_sha256': hashlib.sha256(json.dumps(cue_classes,sort_keys=True).encode('utf-8')).hexdigest(),
            'official_terms_sha256': hashlib.sha256(json.dumps(report_terms, sort_keys=True, ensure_ascii=False).encode('utf-8')).hexdigest(),
            'source_url': source_locator.get('source_url', ''),
            'generation': source_locator.get('generation'),
            'clip_start_ms': (video_context or {}).get('clip_start_ms', 0),
            'entity_policy': _round_one_entity_policy(paths['round1_manifest'], resume, False)}
        report_id = hashlib.sha256(json.dumps(report_binding, sort_keys=True).encode('utf-8')).hexdigest()
        report_path = Path(str(output) + '.source-concerns.' + report_id + '.json')
        write_source_concerns(paths['union'], report_path, source_language=source_language,
            source_url=report_binding['source_url'], generation=report_binding['generation'],
            clip_start_ms=report_binding['clip_start_ms'], entity_policy=report_binding['entity_policy'],
            official_terms=report_terms, reuse_existing=True, cue_classes=cue_classes)
        on_report = source_locator.get('report_ready_callback')
        if callable(on_report):
            on_report([str(report_path), str(report_path.with_suffix('.html'))])

    segment_collector = None
    if segment_ready_callback and not dry_run:
        from pipeline.segment_review import SegmentReviewCollector
        canonical_rows = parse_srt(paths["union"])
        segment_translation_rows = parse_srt(round1_input)
        segment_classes = dict(cue_classes)
        if source_language in {"ja", "ko"}:
            from pipeline.main import clean_japanese_source
            detector = load_music_detector(data_dir)
            active_rows = []
            for row in segment_translation_rows:
                source = clean_japanese_source(row.text)
                if Config.ENABLE_MUSIC_DETECTION:
                    source = detector.strip_markers(source)
                if source.strip():
                    active_rows.append(row)
                else:
                    segment_classes[row.id] = CueClass.MUSIC_SFX
            segment_translation_rows = active_rows

        def finalize_segment(segment_paths, rows, source_ids):
            return _finalize_translation(
                segment_paths, candidates, primary_count, secondary_count,
                source_language=source_language, game=game, data_dir=data_dir,
                task_pack=task_pack, canonical_rows=canonical_rows,
                cue_classes=cue_classes, display_layout=display_layout,
                target_ids=set(source_ids), cancel_check=cancel_check,
                video_context=review_context,
            )

        segment_collector = SegmentReviewCollector(
            canonical_rows, segment_translation_rows, paths, segment_classes,
            segment_seconds, video_context, finalize_segment,
            segment_ready_callback, _stage_paths,
        )
        segment_collector.emit_ready()

    has_translatable_cues = (
        source_language != "en"
        or CueClass.ENGLISH_REACTION in cue_classes.values()
        or CueClass.MIXED in cue_classes.values()
    )
    from pipeline.listening import prepare_listener
    can_warm = (
        has_translatable_cues and local_whisper and source_language == "en"
        and not dry_run and not frozen_paid_source and bool(review_context.get("_asr_alerts"))
        and bool(review_context.get("youtube_single_source"))
    )
    with prepare_listener(video, paths["evidence_dir"], _run_cancellable, can_warm) as warm:
        if has_translatable_cues:
            if frozen_paid_source:
                frozen_paid_source.validate()
            status = run_pipeline(
                round1_input,
                round1_output,
                model=model,
                api_key=api_key,
                batch_size=batch_size,
                game=game,
                term_anchor=True,
                manifest_path=paths["round1_manifest"],
                manifest_storage=manifest_storage,
                resume=resume,
                dry_run=dry_run,
                dedupe=False,
                preserve_skipped=False,
                base_url=base_url,
                proxy=proxy,
                cancel_check=cancel_check,
                progress_callback=progress_callback,
                data_dir=data_dir,
                # Media proof is an output constraint, not a paid prompt change.
                video_context={key: value for key, value in (video_context or {}).items()
                               if key != '_media_end_ms'},
                source_language=source_language,
                target_language=target_language,
                progress_detail_callback=progress_detail_callback,
                diagnostic_callback=diagnostic_callback,
                translation_parallelism=translation_parallelism,
                batch_ready_callback=(segment_collector.batch_ready if segment_collector else None),
            )
            if status:
                return status

        if source_language == "en":
            _merge_en_classified_round1(
                paths["union"],
                round1_output if has_translatable_cues else None,
                paths["round1"],
                cue_classes,
            )

        asr_conf = None
        if primary_source_srt:
            sidecar = Path(str(primary_source_srt) + ".whisper-confidence.json")
            if sidecar.exists():
                from pipeline.risk_queue import load_whisper_confidence
                asr_conf = load_whisper_confidence(
                    sidecar, source_path=primary_source_srt, source_language=source_language,
                ) or None
        return _finalize_translation(
            paths, candidates, primary_count, secondary_count,
            source_language=source_language, game=game, data_dir=data_dir,
            task_pack=task_pack, resume=resume, local_whisper=local_whisper,
            cue_classes=cue_classes, display_layout=display_layout,
            video=video, video_context=review_context, dry_run=dry_run,
            cancel_check=cancel_check, asr_confidence=asr_conf, warm_listener=warm,
        )

def _canonical_risk_candidates(candidates, canonical_rows):
    """Keep raw tracks as evidence. Never guess when timing keys collide."""
    from collections import Counter
    from dataclasses import replace
    by_time = {(r.start, r.end): r for r in canonical_rows}
    counts = Counter((r.start, r.end) for r in canonical_rows)
    counts.update((r.start, r.end) for r in candidates)
    result = []
    for candidate in candidates:
        stamp = (candidate.start, candidate.end)
        row = by_time.get(stamp)
        if row and counts[stamp] == 2 and row.text.strip():
            candidate = replace(candidate, canonical_source_text=row.text)
        result.append(candidate)
    return result


def _finalize_translation(
    paths, candidates, primary_count, secondary_count, *,
    source_language="en", game="wuwa", data_dir=None, task_pack=None,
    resume=False, local_whisper=False, video=None, video_context=None,
    dry_run=False, cancel_check=None, canonical_rows=None, target_ids=None,
    cue_classes=None, display_layout="legacy", asr_confidence=None, warm_listener=None,
) -> int:
    """Shared risk, evidence correction and display stage for full and candidate output."""
    from pipeline.main import _round_one_entity_policy
    raise_if_cancelled(cancel_check)
    cue_classes = cue_classes or {}
    round1_subtitles = parse_srt(paths["round1"])
    music_detector = load_music_detector(data_dir)
    canonical_rows = canonical_rows if canonical_rows is not None else parse_srt(paths['union'])
    if source_language in {"ja", "ko"}:
        candidates = _canonical_risk_candidates(candidates, canonical_rows)
    risk_evidence = _all_source_risk_evidence(candidates)
    if source_language == "en":
        risk_glossary = _add_fuzzy_name_hints(
            _load_review_glossary(game, data_dir), risk_evidence, game, data_dir,
        )
        known_people = _load_person_glossary(game, data_dir)
    else:
        risk_glossary = _add_fuzzy_name_hints(
            _load_review_glossary(
                game, data_dir, source_language=source_language,
            ), risk_evidence, game, data_dir, source_language=source_language,
        )
        known_people = _load_person_glossary(
            game, data_dir, source_language=source_language,
        )
    person_chinese = set(known_people.values())
    person_glossary = {
        **known_people,
        **{
            english: chinese
            for english, chinese in risk_glossary.items()
            if chinese in person_chinese
        },
    }
    person_glossary.update(
        _source_matched_person_aliases(
            known_people,
            risk_evidence,
            data_dir,
            source_language=source_language,
        )
    )
    context_terms = _load_glossary(game, data_dir, source_language=source_language)
    local_terms = (video_context or {}).get("job_glossary_overrides") or {}
    alerts = (video_context or {}).get("_asr_alerts")
    risks = build_risk_queue(
        candidates,
        round1_subtitles,
        risk_glossary,
        person_glossary,
        music_detector.is_pure_music,
        music_detector.strip_markers,
        source_language=source_language,
        context_glossary=context_terms,
        **({'english_alerts': alerts} if alerts else {}),
        asr_confidence=asr_confidence,
    )
    if source_language == "en":
        risks = _merge_cue_classification_risks(
            risks, candidates, round1_subtitles, cue_classes,
        )
        risks = _merge_english_entity_guard_risks(
            risks,
            candidates,
            round1_subtitles,
            data_dir,
            source_language=source_language,
            game=game,
            is_pure_music=music_detector.is_pure_music,
            entity_policy=_round_one_entity_policy(
                paths['round1_manifest'], True, False),
        )
    # ja/ko：仲裁风险接入（source_unresolved / unknown_entity / hallucinated_entity）
    if source_language in {"ja", "ko"}:
        risks = _merge_arbitration_risks(
            risks, candidates, round1_subtitles, data_dir, source_language,
            is_pure_music=music_detector.is_pure_music,
        )
    if target_ids is not None:
        risks = [risk for risk in risks if risk.subtitle_id in target_ids]
    from pipeline.translate.context_evidence import build_context_evidence
    canonical_context = build_context_evidence(canonical_rows, canonical_rows, source_language)
    by_time_context = {(row.start,row.end):canonical_context[row.id] for row in canonical_rows}
    positions = {(row.start, row.end): index for index, row in enumerate(canonical_rows)}
    round1_by_time = {(row.start, row.end): row.text for row in round1_subtitles}
    def neighbor(index):
        if not 0 <= index < len(canonical_rows):
            return None
        row = canonical_rows[index]
        return {'id': row.id, 'source_text': row.text, 'start': row.start, 'end': row.end,
                'round1_chinese': round1_by_time.get((row.start, row.end), '')}
    for risk in risks:
        risk.context_evidence = by_time_context.get((risk.start,risk.end), risk.context_evidence)
        position = positions.get((risk.start, risk.end))
        if position is not None:
            risk.neighbor_before = neighbor(position-1)
            risk.neighbor_after = neighbor(position+1)
        if local_terms:
            from pipeline.job_context import local_term_hints
            hints = local_term_hints(risk.source_text or risk.english, local_terms)
            if hints:
                risk.term_hints = {**(risk.term_hints or {}), **hints}
        if task_pack:
            from pipeline.task_evidence import term_evidence_for_cues
            cue = Subtitle(risk.subtitle_id, risk.start, risk.end, risk.source_text or risk.english)
            risk.task_term_evidence = term_evidence_for_cues(task_pack, [cue], source_language)[cue.id]
            task_keys = {proof['source'].casefold() for proof in risk.task_term_evidence}
            risk.term_hints = {**{term: target for term, target in (risk.term_hints or {}).items()
                                 if term.casefold() not in task_keys},
                               **{proof['source']: proof['target'] for proof in risk.task_term_evidence}}
    if source_language == "ko" and risks:
        from pipeline.preprocess.korean_overlap import annotate_listening_hints
        annotate_listening_hints(risks, context_terms)
    snapshot = risks
    if source_language == "en" and risks:
        from pipeline.job_context import grouped_snapshot
        snapshot = grouped_snapshot(risks, canonical_rows, {**context_terms, **local_terms})
    save_generated_risks(paths["risk_generated"], snapshot)
    ensure_review_state(paths["review_state"])
    if not resume or not Path(paths["round2_results"]).exists():
        save_round2_results(
            paths["round2_results"],
            [],
            risk_sha256=file_sha256(paths["risk_generated"]),
        )
    log.info(
        "Generated risks: %d entries -> %s",
        len(risks),
        paths["risk_generated"],
    )

    if local_whisper:
        if not video:
            raise ValueError("--local-whisper requires --video")
        blocking_keys = _blocking_risk_keys(risks)
        context = video_context or {}
        single = source_language == "en" and context.get("youtube_single_source")
        media_end = context.get("clip_end_ms")
        if single and context.get("_media_end_ms") is not None:
            media_end = min(media_end, context["_media_end_ms"]) if media_end is not None else context["_media_end_ms"]
        _collect_local_evidence(
            video,
            paths["risk_generated"],
            paths["round2_results"],
            paths["evidence_dir"],
            "medium",
            cancel_check=cancel_check,
            include_keys=blocking_keys,
            source_language=source_language,
            media_offset_ms=int((video_context or {}).get("clip_start_ms", 0) or 0),
            media_end_ms=media_end,
            **({"youtube_single_source": True} if single else {}),
            **({"warm_listener": warm_listener} if warm_listener is not None else {}),
        )

    if dry_run:
        generated_items = load_generated_risks(paths["risk_generated"])
        existing = load_round2_results(paths["round2_results"])
        existing_by_key = {
            item["key"]: dict(item)
            for item in existing.get("items", [])
            if item.get("key")
        }
        for item in generated_items:
            result = existing_by_key.setdefault(item["key"], {"key": item["key"]})
            result["state"] = "review"
            result["round2_status"] = "deferred_weak_risk"
        save_round2_results(
            paths["round2_results"],
            existing_by_key.values(),
            risk_sha256=file_sha256(paths["risk_generated"]),
        )
        save_srt(paths["round2"], round1_subtitles)
        _publish_final(
            paths["round2"], paths["final"], paths["display_map"],
            allow_source_residue=True, display_layout=display_layout,
            protected_terms=tuple(risk_glossary.values()) if display_layout != "legacy" else (),
            media_end_ms=(video_context or {}).get('_media_end_ms'),
        )
        _write_pipeline_metrics(
            paths, candidates, risks, primary_count, secondary_count
        )
        log.info("Dry run completed; Round 2 LLM was skipped")
        return 0

    generated_items = load_generated_risks(paths["risk_generated"])
    round2_payload = load_round2_results(paths["round2_results"])
    queue_items = merge_risk_views(
        generated_items,
        round2_payload.get("items", []),
    )
    review_queue_items = _aggregate_round_two_items(queue_items)
    aggregated_by_id = {int(item["subtitle_id"]): item for item in review_queue_items}
    route_by_id = {int(item['subtitle_id']): _review_application_route(item) for item in review_queue_items}
    strong_queue_items = [item for item in review_queue_items
                          if route_by_id[int(item['subtitle_id'])] == 'proven_patch']
    deferred_count = len(review_queue_items) - len(strong_queue_items)
    log.info(
        "证据修正: %d 条可验证补丁；%d 条保留诊断/原文待确认；不自动进行整批模型二审",
        len(strong_queue_items),
        deferred_count,
    )
    from pipeline.translate.review_policy import deterministic_decision, POLICY_VERSION
    decisions = {}
    for item in strong_queue_items:
        decision = deterministic_decision(item)
        if decision is not None:
            decisions[int(item['subtitle_id'])] = decision
    raise_if_cancelled(cancel_check)

    glossary = (
        _load_glossary(game, data_dir)
        if source_language == "en" else _load_glossary(
            game, data_dir, source_language=source_language,
        )
    )
    decision_outcomes: dict[int, dict] = {}
    publishable_replacements: dict[int, str] = {}
    for item in generated_items:
        subtitle_id = int(item["subtitle_id"])
        decision = decisions.get(subtitle_id)
        if decision is None:
            continue
        outcome = _evaluate_evidence_review_decision(aggregated_by_id[subtitle_id], decision, glossary)
        decision_outcomes[subtitle_id] = outcome
        if outcome["applied"] in {"round2", "round2_review"}:
            publishable_replacements[subtitle_id] = outcome["text"]

    round2_subtitles = [
        type(subtitle)(
            subtitle.id,
            subtitle.start,
            subtitle.end,
            strip_music_annotations(
                publishable_replacements.get(subtitle.id, subtitle.text)
            ),
        )
        for subtitle in round1_subtitles
    ]
    save_srt(paths["round2"], round2_subtitles)

    active_keys = {
        str(item.get("key")) for item in generated_items if item.get("key")
    }
    result_by_key = {
        item["key"]: dict(item)
        for item in round2_payload.get("items", [])
        if item.get("key") and str(item.get("key")) in active_keys
    }
    for item in generated_items:
        result = result_by_key.setdefault(item["key"], {"key": item["key"]})
        subtitle_id = int(item["subtitle_id"])
        is_blocking = _requires_blocking_round_two(item)
        result['review_route'] = route_by_id[subtitle_id]
        result['application_policy'] = POLICY_VERSION
        if subtitle_id in decisions:
            decision = decisions[subtitle_id]
            outcome = decision_outcomes[subtitle_id]
            result.update({
                "round2_text": outcome['text'] if outcome['applied'] in {'round2','round2_review'} else decision["text"],
                "raw_model_text": decision["text"],
                "discarded_unmapped_rewrite": outcome.get('discarded_unmapped_rewrite', False),
                "decision": decision["decision"],
                "confidence": decision["confidence"],
                "reason": decision["reason"],
                "source_span": decision.get("source_span", ""),
                "errors": decision.get("errors", []),
                "accepted": outcome["accepted"],
                "applied": outcome["applied"],
                "validation_reasons": outcome["validation_reasons"],
                "patch_proofs": outcome['patch_proofs'],
                "suggestion_text": outcome['suggestion_text'],
                "decision_origin": decision.get('origin', 'model'),
            })
            result["state"] = (
                "resolved" if outcome["accepted"] else "review"
            )
            dec = str(decision["decision"]).lower()
            if dec == "keep":
                result["round2_status"] = "keep"
            elif dec == "replace" and outcome["accepted"]:
                result["round2_status"] = "replace"
            elif dec == "replace" and not outcome["accepted"]:
                result["round2_status"] = "replace_rejected"
            else:
                result["round2_status"] = "unresolved"
        else:
            # Preserve prior paid proposals for comparison, but their old
            # resolved flag cannot authorize publication under a new policy.
            result['accepted'] = False
            result['applied'] = 'round1'
            result['state'] = 'review' if is_blocking else 'on_demand'
            result['round2_status'] = route_by_id[subtitle_id]
            result['validation_reasons'] = [route_by_id[subtitle_id]]

    if Path(paths["round2_manifest"]).exists():
        manifest = load_manifest(paths["round2_manifest"])
        manifest.setdefault("artifacts", {})["output"] = {
            "path": Path(paths["round2"]).name,
            "sha256": file_sha256(paths["round2"]),
        }
        save_manifest(paths["round2_manifest"], manifest)

    round2_metrics = _manifest_metrics(paths["round2_manifest"])
    # Build round2_summary with unambiguous status counts
    status_counts = {}
    for r in result_by_key.values():
        status = r.get("round2_status", "deferred_weak_risk")
        status_counts[status] = status_counts.get(status, 0) + 1
    round2_metrics["round2_summary"] = {
        "application_policy": POLICY_VERSION,
        "new_automatic_model_calls": 0,
        "deterministic_patch_units": len(decisions),
        "source_evidence_needed": sum(route == 'source_evidence_needed' for route in route_by_id.values()),
        "diagnostic_only": sum(route == 'diagnostic_only' for route in route_by_id.values()),
        "risk_total": len(generated_items),
        "round2_eligible": len(strong_queue_items),
        **{k: status_counts.get(k, 0) for k in [
            "keep", "replace", "replace_rejected",
            "unresolved", "no_result", "deferred_weak_risk",
        ]},
    }
    save_round2_results(
        paths["round2_results"],
        result_by_key.values(),
        metrics=round2_metrics,
        risk_sha256=file_sha256(paths["risk_generated"]),
    )
    _publish_final(
        paths["round2"], paths["final"], paths["display_map"],
        display_layout=display_layout,
        protected_terms=tuple(risk_glossary.values()) if display_layout != "legacy" else (),
        review_items=[dict(item, state=result_by_key.get(str(item.get("key", "")), {}).get("state"))
                      for item in generated_items],
        media_end_ms=(video_context or {}).get('_media_end_ms'),
    )

    _write_pipeline_metrics(
        paths, candidates, risks, primary_count, secondary_count
    )

    resolved_count = sum(
        1 for item in result_by_key.values() if item.get("state") == "resolved"
    )
    review_count = sum(
        1 for item in result_by_key.values() if item.get("state") == "review"
    )
    log.info(
        "Round 2 completed: %d resolved, %d require review -> %s",
        resolved_count,
        review_count,
        paths["round2_results"],
    )
    return 0


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Long-video subtitle translation with two same-language sources",
    )
    parser.add_argument(
        "--primary-srt", "--capcut-en", dest="capcut_en", required=True,
        help="Primary source-language SRT",
    )
    parser.add_argument(
        "--secondary-srt", "--whisper-en", dest="whisper_en", required=True,
        help="Secondary source-language SRT",
    )
    parser.add_argument("-o", "--output", required=True, help="Published Chinese SRT")
    parser.add_argument("--model", default=Config.LLM_MODEL)
    parser.add_argument(
        "--round2-model",
        default=None,
        help="Model used for Round 2 risk review; defaults to --model",
    )
    parser.add_argument("--api-key", default=Config.LLM_API_KEY)
    parser.add_argument(
        "--proxy",
        default=None,
        help="LLM HTTP/HTTPS proxy, for example http://127.0.0.1:7890",
    )
    parser.add_argument("--batch-size", type=int, default=20)
    parser.add_argument("--game", default="wuwa")
    parser.add_argument("--source-language", choices=("en", "ja"), default="en")
    parser.add_argument("--target-language", choices=("zh-CN",), default="zh-CN")
    parser.add_argument("--resume", action="store_true")
    parser.add_argument("--manifest-storage", choices=MANIFEST_STORAGE_CHOICES,
                        help="Round 1: legacy for new jobs unless selected; resume preserves storage")
    parser.add_argument("--display-layout", choices=("legacy", "balanced-v1"), default="legacy")
    parser.add_argument("--video", help="Video/audio used for local risk evidence")
    parser.add_argument(
        "--local-whisper",
        action="store_true",
        help="Collect local Whisper evidence only for audio-dependent risks",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        help="Validate orchestration without calling an LLM",
    )
    args = parser.parse_args()
    if not args.api_key and not args.dry_run:
        parser.error("Set LLM_API_KEY or pass --api-key")
    sys.exit(run_long_video(**vars(args)))


if __name__ == "__main__":
    main()
