"""Independent lifecycle regressions; all media work is synthetic/offline."""
from concurrent.futures import Future
import os
import hashlib
from pathlib import Path

import pytest

from tests.test_segment_delivery_oct09 import setup, run_final
from web import segment_delivery as segments
from pipeline import subtitle_burner as burner


def test_subtitle_edit_during_assembly_does_not_leave_running_forever(setup, monkeypatch):
    manager, workspace, video, subtitle, calls = setup
    actual = segments.split_by_size
    def edit_while_splitting(*args, **kwargs):
        result = actual(*args, **kwargs)
        subtitle.write_text(subtitle.read_text(encoding="utf-8").replace("你好", "您好"), encoding="utf-8")
        return result
    monkeypatch.setattr(segments, "split_by_size", edit_while_splitting)
    result = run_final(manager, video, subtitle)
    assert not result["burned_video_current"]
    assert result["exports"]["burned_video"]["status"] not in {"queued", "running"}
    assert "final.part01.mp4" not in result["artifacts"]


def test_internal_review_candidate_alias_is_not_downloadable(setup):
    manager, workspace, video, subtitle, calls = setup
    candidate = workspace / "final.zh.srt.segments" / "segment-0000" / "candidate.zh.srt"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(subtitle.read_bytes())
    job = manager._load("segment-case")
    job["artifacts"]["candidate-alias.srt"] = str(candidate)
    manager._save(job)
    with pytest.raises(FileNotFoundError):
        manager.artifact_path("segment-case", "candidate-alias.srt")


@pytest.mark.parametrize("suffix", [".srt", ".txt"])
def test_internal_candidate_hardlink_alias_cannot_change_extension_to_download(setup, suffix):
    manager, workspace, video, subtitle, calls = setup
    candidate = workspace / "final.zh.srt.segments" / "segment-0000" / "candidate.zh.srt"
    candidate.parent.mkdir(parents=True)
    candidate.write_bytes(subtitle.read_bytes())
    alias = workspace / ("linked-candidate" + suffix)
    os.link(candidate, alias)
    job = manager._load("segment-case")
    job["artifacts"][alias.name] = str(alias)
    manager._save(job)
    with pytest.raises(FileNotFoundError):
        manager.artifact_path("segment-case", alias.name)


def test_organize_waits_for_active_early_encoder(setup):
    manager, workspace, video, subtitle, calls = setup
    pending = Future()
    manager.segment_futures[("segment-case", 2, 1)] = pending
    try:
        with pytest.raises(ValueError):
            manager.organize("segment-case")
        assert video.is_file()
    finally:
        pending.cancel()


def test_identical_segment_resumes_across_generation_without_reencoding(setup):
    manager, workspace, video, subtitle, calls = setup
    local = workspace / 'local.srt'
    segments.cut_display(subtitle, local, 0, 300)
    subtitle = local
    first = manager._encode_segment("segment-case", 2, manager._load("segment-case"),
        video, None, 1, 0, 300, subtitle)
    assert len(calls) == 1
    job = manager._load("segment-case")
    job["generation"] = 3
    manager._save(job)
    second = manager._encode_segment("segment-case", 3, job, video, None, 1, 0, 300, subtitle)
    assert second == first
    assert len(calls) == 1


def test_old_worker_cannot_accept_content_cache_after_generation_changes(setup):
    manager, workspace, video, subtitle, calls = setup
    local = workspace / 'local.srt'
    segments.cut_display(subtitle, local, 0, 300)
    subtitle = local
    original_job = manager._load("segment-case")
    manager._encode_segment("segment-case", 2, original_job, video, None, 1, 0, 300, subtitle)
    job = manager._load("segment-case")
    job["generation"] = 3
    manager._save(job)
    with pytest.raises(burner.BurnError):
        manager._encode_segment("segment-case", 2, original_job, video, None, 1, 0, 300, subtitle)
    assert manager._load("segment-case")["generation"] == 3
    assert len(calls) == 1


def test_generation_change_during_encoding_prevents_receipt_and_completion(setup, monkeypatch):
    manager, workspace, video, subtitle, calls = setup
    local = workspace / 'local.srt'
    segments.cut_display(subtitle, local, 0, 300)
    subtitle = local
    actual = burner.burn_subtitles
    def supersede(request, **kwargs):
        result = actual(request, **kwargs)
        job = manager._load("segment-case")
        job["generation"] = 3
        manager._save(job)
        return result
    monkeypatch.setattr(burner, "burn_subtitles", supersede)
    with pytest.raises(burner.BurnError):
        manager._encode_segment("segment-case", 2, manager._load("segment-case"),
            video, None, 1, 0, 300, subtitle)
    assert not list((workspace / "segment-delivery").glob("segment-*.json"))
    states = manager._load("segment-case")["exports"]["processing_segments"]["items"]
    assert not any(item["status"] == "completed" for item in states)


def test_early_encode_has_live_disk_budget_guard_after_translation_finishes(setup, monkeypatch):
    manager, workspace, video, subtitle, calls = setup
    risk = workspace / "candidate-risk.json"
    review = workspace / "candidate-review.json"
    risk.write_text('{"items":[]}', encoding="utf-8")
    review.write_text('{"items":[]}', encoding="utf-8")
    observed = []
    actual = burner.burn_subtitles
    def observe_guard(request, **kwargs):
        observed.append(any(ident == "segment-case" and gen == 2 for ident, gen, kind in manager._runtime_guards))
        return actual(request, **kwargs)
    monkeypatch.setattr(burner, "burn_subtitles", observe_guard)
    payload = {"final_srt_path": str(subtitle), "risks_path": str(risk),
        "round2_results_path": str(review), "candidate_path": str(subtitle),
        "start_seconds": 0, "end_seconds": 300}
    local = workspace / 'candidate.local.srt'
    segments.cut_display(subtitle, local, 0, 300)
    payload['candidate_path'] = str(local)
    for path_key, hash_key in [("final_srt_path", "subtitle_sha256"),
                             ("risks_path", "risks_sha256"),
                             ("round2_results_path", "review_sha256")]:
        payload[hash_key] = hashlib.sha256(Path(payload[path_key]).read_bytes()).hexdigest()
    manager._encode_early_segment("segment-case", 2, 1, payload)
    assert observed == [True]


def test_final_subtitle_change_cancels_current_render_checkpoint(setup, monkeypatch):
    manager, workspace, video, subtitle, calls = setup
    actual = burner.burn_subtitles
    observed = []
    def edit_before_encoding(request, **kwargs):
        subtitle.write_text(subtitle.read_text(encoding="utf-8").replace("你好", "您好"), encoding="utf-8")
        observed.append(kwargs["cancel_check"]())
        return actual(request, **kwargs)
    monkeypatch.setattr(burner, "burn_subtitles", edit_before_encoding)
    result = run_final(manager, video, subtitle)
    assert not result["burned_video_current"]
    assert observed == [True]
