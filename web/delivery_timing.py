"""Observed delivery wall time. Subtitle completion is not video delivery.

Old jobs are deliberately unmeasured. Milestones survive retries and process
restarts; overlapping phases must never be added to invent end-to-end time.
"""
from __future__ import annotations

from web.job_storage import parse_activity_timestamp


def new_timing(submitted_at: str) -> dict:
    return {"schema_version": 1, "submitted_at": submitted_at}


def _seconds(start, end):
    left, right = parse_activity_timestamp(start), parse_activity_timestamp(end)
    if left is None or right is None:
        return None
    value = (right - left).total_seconds()
    return round(value, 3) if value >= 0 else None


def observe_milestones(job: dict) -> None:
    """Only track jobs whose submit time was explicitly observed at creation."""
    timing = job.get("delivery_timing")
    if not isinstance(timing, dict) or timing.get("schema_version") != 1:
        return
    updated = job.get("updated_at")
    if job.get("status") == "ready_for_translation" and job.get("inputs"):
        timing.setdefault("captions_ready_at", updated)
    if (job.get("status") == "completed"
            and not (job.get("options") or {}).get("dry_run")
            and (job.get("artifacts") or {}).get("final.zh.srt")):
        # These are first subtitle availability, not proof of review/quality.
        timing.setdefault("subtitles_ready_at", job.get("completed_at") or updated)


def permission_binding(job: dict) -> dict:
    export = (job.get("exports") or {}).get("burned_video") or {}
    parts = ((job.get("exports") or {}).get("video_parts") or {}).get("parts") or []
    return {"generation": job.get("generation", 0),
            "input_fingerprint": export.get("input_fingerprint"),
            "export_completed_at": export.get("completed_at"),
            "parts": [{"artifact": part.get("artifact"), "file_signature": list(part.get("file_signature") or [])}
                      for part in parts] if (job.get("options") or {}).get("segment_pipeline") else []}


def _current_permission_binding(job: dict, current_binding: dict | None) -> dict | None:
    base = permission_binding(job)
    if (not isinstance(current_binding, dict) or not current_binding.get("output_files")
            or any(current_binding.get(key) != value for key, value in base.items())):
        return None
    return current_binding


def observe_download_permission(job: dict, artifact: str, observed_at: str,
                                *, current_binding: dict | None = None) -> bool:
    """Called only after artifact_path's complete file/permission checks succeed.

    Preserve prior versions, and freeze the first observation of *all* downloads.
    This is an observed permission endpoint, not the physical ready instant.
    """
    timing = job.get("delivery_timing")
    export = (job.get("exports") or {}).get("burned_video") or {}
    binding = _current_permission_binding(job, current_binding)
    if (not isinstance(timing, dict) or timing.get("schema_version") != 1
            or binding is None or not binding["input_fingerprint"] or export.get("status") != "completed"
            or (job.get("options") or {}).get("dry_run")
            or _seconds(timing.get("submitted_at"), observed_at) is None
            or _seconds(export.get("completed_at"), observed_at) is None):
        return False
    if ((job.get("options") or {}).get("segment_pipeline")
            and not binding["parts"]):
        return False
    expected = ["final.zh.burned.mp4"] + [part["artifact"] for part in binding["parts"]]
    if artifact not in expected or any(not name for name in expected):
        return False
    records = timing.setdefault("permission_observations", [])
    record = next((row for row in records if row.get("binding") == binding), None)
    if record is None:
        record = {"binding": binding, "artifacts": {}, "required_artifacts": expected}
        records.append(record)
    if artifact in record["artifacts"]:
        return False
    record["artifacts"][artifact] = observed_at
    if all(name in record["artifacts"] for name in expected):
        record.setdefault("all_downloads_observed_at", observed_at)
    return True


def summarize_delivery(job: dict, *, video_current: bool, review_ready: bool,
                       observed_at: str, current_binding: dict | None = None) -> dict:
    timing = job.get("delivery_timing") or {}
    export = (job.get("exports") or {}).get("burned_video") or {}
    if (job.get("options") or {}).get("segment_pipeline"):
        parts_export = (job.get("exports") or {}).get("video_parts") or {}
        parts = parts_export.get("parts") or []
        video_current = (video_current and job.get("video_parts_current") is True
                         and parts_export.get("status") == "completed" and bool(parts)
                         and all(part.get("status", "completed") == "completed"
                                 and part.get("artifact") in (job.get("artifacts") or {})
                                 for part in parts))
    measured = (timing.get("schema_version") == 1
                and parse_activity_timestamp(timing.get("submitted_at")) is not None)
    ready = (video_current and review_ready and export.get("status") == "completed"
             and not (job.get("options") or {}).get("dry_run"))
    binding = _current_permission_binding(job, current_binding)
    record = next((row for row in timing.get("permission_observations", [])
                   if binding is not None and row.get("binding") == binding), {})
    completed_at = record.get("all_downloads_observed_at") if ready else None
    total = _seconds(timing.get("submitted_at"), completed_at) if measured and ready else None
    return {
        "schema_version": 1,
        "objective": "downloadable_burned_video",
        "target_time_ratio": 0.2,
        "measurement_status": ("measured" if total is not None else
                               "pending" if measured and not ready else "not_observed"),
        "video_ready": bool(ready),
        "completed_at": completed_at,
        "completion_basis": "first_all_download_permissions_observed" if completed_at else None,
        "end_to_end_seconds": total,
        "elapsed_to_now_seconds": (_seconds(timing.get("submitted_at"), observed_at)
                                    if measured and not ready else None),
        "caption_preparation_seconds": (_seconds(timing.get("submitted_at"), timing.get("captions_ready_at"))
                                        if measured else None),
        "subtitle_ready_seconds": (_seconds(timing.get("submitted_at"), timing.get("subtitles_ready_at"))
                                   if measured else None),
        "burn_queue_seconds": _seconds(export.get("queued_at"), export.get("started_at")),
        "burn_seconds": _seconds(export.get("started_at"), export.get("completed_at")) if ready else None,
        "includes_waits_and_retries": measured,
        # A measured delivery is not a measured speedup or a semantic quality gate.
        "speed_target_verified": False,
    }
