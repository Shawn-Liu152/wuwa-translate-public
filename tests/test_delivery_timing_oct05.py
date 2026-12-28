import copy
import pytest

from web.delivery_timing import new_timing, observe_milestones, summarize_delivery, observe_download_permission, permission_binding


def job():
    return {"created_at": "2026-10-05T08:00:00+08:00",
            "delivery_timing": new_timing("2026-10-05T08:00:00+08:00"),
            "status": "completed", "completed_at": "2026-10-05T08:10:00+08:00",
            "updated_at": "2026-10-05T08:20:00+08:00",
            "options": {}, "artifacts": {"final.zh.srt": "final.zh.srt"},
            "exports": {"burned_video": {"status": "completed",
                "queued_at": "2026-10-05T08:12:00+08:00",
                "started_at": "2026-10-05T08:15:00+08:00",
                "completed_at": "2026-10-05T08:20:00+08:00"}}}


def summary(value, **kwargs):
    return summarize_delivery(value, video_current=True, review_ready=True,
                              observed_at="2026-10-05T08:30:00+08:00", current_binding=synthetic_binding(value), **kwargs)


def synthetic_binding(value):
    return {**permission_binding(value), 'output_files': [{'artifact': 'final.zh.burned.mp4',
            'path': 'synthetic/full.mp4', 'file_signature': [10,20,30]}]}


def observe_permission(value):
    value['exports']['burned_video']['input_fingerprint'] = 'current'
    observe_download_permission(value, 'final.zh.burned.mp4', value['exports']['burned_video'].get('completed_at'),
                                current_binding=synthetic_binding(value))


def test_video_total_includes_review_queue_and_encode_after_subtitle_finish():
    value = job()
    observe_milestones(value)
    observe_permission(value)
    result = summary(value)
    assert result["subtitle_ready_seconds"] == 600
    assert result["end_to_end_seconds"] == 1200
    assert result["burn_queue_seconds"] == 180
    assert result["burn_seconds"] == 300
    assert result["measurement_status"] == "measured"
    assert not result["speed_target_verified"]
    assert value["completed_at"] == "2026-10-05T08:10:00+08:00"


@pytest.mark.parametrize("field", ["video_current", "review_ready"])
def test_stale_or_blocked_video_has_no_completed_delivery_time(field):
    params = dict(video_current=True, review_ready=True)
    params[field] = False
    result = summarize_delivery(job(), **params, observed_at="2026-10-05T08:30:00+08:00")
    assert not result["video_ready"]
    assert result["end_to_end_seconds"] is None
    assert result["elapsed_to_now_seconds"] == 1800
    assert result["measurement_status"] == "pending"


def test_legacy_and_missing_burn_timestamp_are_unknown_not_zero():
    value = job()
    value.pop("delivery_timing")
    observe_milestones(value)
    assert "delivery_timing" not in value
    assert summary(value)["end_to_end_seconds"] is None
    value = job()
    value["exports"]["burned_video"].pop("completed_at")
    assert summary(value)["measurement_status"] == "not_observed"


def test_resume_and_metadata_changes_preserve_submission_and_first_subtitle_time():
    value = job()
    observe_milestones(value)
    original = copy.deepcopy(value["delivery_timing"])
    value.update(status="running", completed_at=None, updated_at="2026-10-05T10:00:00+08:00")
    observe_milestones(value)
    assert value["delivery_timing"] == original
    value.update(status="completed", completed_at="2026-10-05T10:05:00+08:00")
    observe_milestones(value)
    assert value["delivery_timing"] == original
    value["exports"]["burned_video"]["completed_at"] = "2026-10-05T10:20:00+08:00"
    # A later export finish is not a download permission observation.
    assert summary(value)["end_to_end_seconds"] is None


@pytest.mark.parametrize("timestamp", [None, "not-a-date", "2026-10-05T07:59:59+08:00"])
def test_invalid_or_reversed_clock_does_not_manufacture_zero_success(timestamp):
    value = job()
    value["exports"]["burned_video"]["completed_at"] = timestamp
    assert summary(value)["end_to_end_seconds"] is None


def test_dry_run_cannot_be_reported_as_video_delivery():
    value = job()
    value["options"]["dry_run"] = True
    observe_milestones(value)
    assert "subtitles_ready_at" not in value["delivery_timing"]
    assert not summary(value)["video_ready"]
