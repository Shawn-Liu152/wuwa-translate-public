"""Internal early candidates; the job owner must reconcile against final output."""
from __future__ import annotations

import math
import shutil
from pathlib import Path

from pipeline.parser.srt_parser import Subtitle, save_srt, timestamp_to_ms
from pipeline.pipeline_manifest import file_sha256
from pipeline.preprocess.cue_classifier import CueClass
from pipeline.risk_queue_store import load_generated_risks, load_round2_results, merge_risk_views


def plan_segments(rows, seconds=900, video_context=None):
    """Use whole cue windows, moving a cut past all overlapping cues."""
    seconds = float(seconds)
    if not math.isfinite(seconds) or seconds <= 0:
        raise ValueError("segment_seconds must be positive and finite")
    if not rows:
        return []
    context = video_context or {}
    from pipeline.media_timeline import constrain_media_end
    media_end_ms = context.get('_media_end_ms')
    rows = constrain_media_end(rows, media_end_ms)
    default_start = 0 if context.get("duration_seconds") or media_end_ms is not None else timestamp_to_ms(rows[0].start)
    start = float(context.get("clip_start_ms", default_start)) / 1000
    source_end = max(timestamp_to_ms(row.end) for row in rows) / 1000
    extent = context.get("clip_end_ms")
    end = float(extent) / 1000 if extent is not None else float(context.get("duration_seconds") or source_end)
    end = min(end, media_end_ms / 1000) if media_end_ms is not None else max(end, source_end)
    if media_end_ms is not None and extent is None:
        end = media_end_ms / 1000
    if not math.isfinite(start) or not math.isfinite(end) or start < 0 or end <= start:
        raise ValueError("Invalid original media extent")
    result, group = [], []
    covered_end = start
    for row in rows:
        row_start = timestamp_to_ms(row.start) / 1000
        if group and covered_end - start >= seconds and row_start >= covered_end:
            result.append({"index": len(result), "start_seconds": start,
                           "end_seconds": covered_end, "source_ids": [r.id for r in group]})
            start, group = covered_end, []
        group.append(row)
        covered_end = max(covered_end, timestamp_to_ms(row.end) / 1000)
    result.append({"index": len(result), "start_seconds": start,
                   "end_seconds": end, "source_ids": [r.id for r in group]})
    return result


class SegmentReviewCollector:
    def __init__(self, rows, translation_rows, paths, classes, seconds,
                 video_context, finalize, callback, stage_paths):
        self.rows = rows
        self.by_id = {row.id: row for row in rows}
        self.required = {row.id for row in translation_rows}
        self.paths = paths
        self.classes = classes
        self.finalize = finalize
        self.callback = callback
        self.stage_paths = stage_paths
        self.segments = plan_segments(rows, seconds, video_context)
        self.ready = {}
        self.emitted = set()
        if len(self.by_id) != len(rows) or not self.required.issubset(self.by_id):
            raise ValueError("Segment source IDs must be unique and canonical")

    def batch_ready(self, payload):
        ids = [int(value) for value in payload["source_ids"]]
        results = list(payload["results"])
        result_ids = [int(row.id) for row in results]
        if (len(ids) != len(set(ids)) or len(result_ids) != len(set(result_ids))
                or set(ids) != set(result_ids) or not set(ids).issubset(self.required)):
            raise ValueError("Only complete canonical translation batches can form candidates")
        for result in results:
            prior = self.ready.get(int(result.id))
            if prior is not None and prior != result.translated:
                raise ValueError("Completed translation changed during segment collection")
        self.ready.update({int(row.id): row.translated for row in results})
        self.emit_ready()

    def emit_ready(self):
        for segment in self.segments:
            index, ids = segment["index"], segment["source_ids"]
            if index in self.emitted or not (set(ids) & self.required).issubset(self.ready):
                continue
            directory = Path(self.paths["final"] + ".segments") / f"segment-{index:04d}"
            directory.mkdir(parents=True, exist_ok=True)
            # The source extension is irrelevant: all full canonical evidence stays read only.
            paths = self.stage_paths(str(directory / "candidate.zh.srt"))
            paths["union"] = self.paths["union"]
            if Path(self.paths["display_map"]).is_file():
                shutil.copyfile(self.paths["display_map"], paths["display_map"])
            translated = []
            for source_id in ids:
                row = self.by_id[source_id]
                text = self.ready.get(source_id, row.text)
                if self.classes.get(source_id) == CueClass.MUSIC_SFX:
                    text = ""
                translated.append(Subtitle(row.id, row.start, row.end, text))
            save_srt(paths["round1"], translated)
            if self.finalize(paths, translated, ids):
                continue
            generated = load_generated_risks(paths["risk_generated"])
            automatic = load_round2_results(paths["round2_results"])
            if automatic.get("risk_sha256") != file_sha256(paths["risk_generated"]):
                raise ValueError("Candidate review is not bound to current risks")
            views = merge_risk_views(generated, automatic.get("items", []))
            required = any(item.get("review_required") and item.get("state") not in {
                "resolved", "verified", "auto_resolved",
            } for item in views)
            payload = {**segment, "srt_path": paths["final"], "final_srt_path": paths["final"],
                       "review_required": required, "candidate_only": True,
                       "is_last": index == len(self.segments) - 1,
                       "risks_path": paths["risk_generated"],
                       "round2_results_path": paths["round2_results"],
                       "source_sha256": file_sha256(self.paths["union"]),
                       "subtitle_sha256": file_sha256(paths["final"]),
                       "risks_sha256": file_sha256(paths["risk_generated"]),
                       "review_sha256": file_sha256(paths["round2_results"])}
            self.callback(payload)
            self.emitted.add(index)
