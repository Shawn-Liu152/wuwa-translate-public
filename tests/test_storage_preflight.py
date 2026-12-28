"""Space forecasts use synthetic metadata and tiny files, never real media."""
import io
import json
from pathlib import Path
from types import SimpleNamespace

import pytest

from web.storage_preflight import (
    StoragePreflightError, check_storage, estimate_burn_storage,
    estimate_download_storage,
)
from web import downloads
from pipeline import subtitle_burner as burner


def test_selected_streams_need_merge_peak_not_only_final_size():
    estimate = estimate_download_storage({"requested_formats": [
        {"filesize": 7_500_000_000}, {"filesize": 370_000_000},
    ]})
    assert estimate.media_bytes == 7_870_000_000
    assert estimate.additional_bytes == 15_740_000_000
    assert estimate.estimate_type == "metadata"
    with pytest.raises(StoragePreflightError) as error:
        check_storage(estimate, Path("."), task_limit_bytes=10 * 1024**3,
                      free_bytes=100 * 1024**3)
    assert error.value.error_code == "disk_budget_insufficient"


def test_bitrate_is_explicit_estimate_and_does_not_count_all_formats():
    estimate = estimate_download_storage({"duration": 100, "requested_formats": [
        {"tbr": 8000}, {"tbr": 128},
    ], "formats": [{"filesize": 10**15}]})
    assert estimate.media_bytes == 101_600_000
    assert estimate.additional_bytes == 203_200_000
    assert estimate.estimate_type == "bitrate_estimate"


@pytest.mark.parametrize("bad", [None, {}, {"duration": "nan", "tbr": 500},
    {"filesize": -1}, {"filesize": True}, {"filesize": "inf"},
    {"requested_formats": [{"filesize": 100}, {}]},
    {"formats": [{"filesize": 999999}]}])
def test_unknown_metadata_has_no_invented_precise_size(bad):
    estimate = estimate_download_storage(bad)
    assert estimate.media_bytes is None
    assert estimate.additional_bytes is None
    assert estimate.estimate_type == "unknown"


def test_single_stream_still_reserves_possible_remux():
    assert estimate_download_storage({"filesize": 100}).additional_bytes == 200


def test_space_and_aggregate_quota_are_separate_checks():
    estimate = estimate_download_storage({"filesize": 100})
    with pytest.raises(StoragePreflightError) as error:
        check_storage(estimate, Path("."), task_limit_bytes=10000,
                      task_usage_bytes=0, free_bytes=199, reserve_bytes=0)
    assert error.value.error_code == "disk_space_insufficient"
    with pytest.raises(StoragePreflightError) as error:
        check_storage(estimate, Path("."), task_limit_bytes=1000,
                      task_usage_bytes=801, free_bytes=10000, reserve_bytes=0)
    assert error.value.error_code == "disk_budget_insufficient"
    report = check_storage(estimate, Path("."), task_limit_bytes=1000,
                           task_usage_bytes=800, free_bytes=200, reserve_bytes=0)
    assert report["required_bytes"] == 200
    assert report["free_bytes"] == 200


def test_unknown_estimate_keeps_disk_reserve_and_does_not_claim_full_fit():
    report = check_storage(estimate_download_storage(None), Path("."),
                           free_bytes=256, reserve_bytes=128)
    assert report["estimate_type"] == "unknown"
    assert report["required_bytes"] is None
    with pytest.raises(StoragePreflightError):
        check_storage(estimate_download_storage(None), Path("."),
                      free_bytes=127, reserve_bytes=128)


def test_disk_lookup_uses_nearest_existing_ancestor_and_fails_closed(tmp_path, monkeypatch):
    calls = []
    def usage(path):
        calls.append(Path(path))
        return SimpleNamespace(free=1000)
    monkeypatch.setattr("web.storage_preflight.shutil.disk_usage", usage)
    check_storage(estimate_download_storage(None), tmp_path / "new" / "job",
                  reserve_bytes=0)
    assert calls == [tmp_path]
    monkeypatch.setattr("web.storage_preflight.shutil.disk_usage",
                        lambda _: (_ for _ in ()).throw(OSError("private path")))
    with pytest.raises(StoragePreflightError) as error:
        check_storage(estimate_download_storage(None), tmp_path)
    assert error.value.error_code == "disk_space_unknown"
    assert "private path" not in str(error.value)


def test_burn_forecast_includes_staging_and_output_not_just_original():
    estimate = estimate_burn_storage(7_870_000_000, duration_seconds=18340.354,
                                     width=1920, height=1080)
    assert estimate.media_bytes >= 15_740_000_000
    assert estimate.additional_bytes == 7_870_000_000 + estimate.media_bytes
    assert estimate.estimate_type == "burn_estimate"


def test_burn_retry_does_not_charge_already_staged_source_twice():
    estimate = estimate_burn_storage(100, source_staged=True)
    assert estimate.additional_bytes == 200
    check_storage(estimate, Path("."), task_usage_bytes=200,
                  task_limit_bytes=400, free_bytes=200, reserve_bytes=0)


def test_preflight_report_never_carries_raw_metadata():
    estimate = estimate_download_storage({"filesize": 10, "url": "secret", "cookies": "secret"})
    report = check_storage(estimate, Path("."), free_bytes=999, reserve_bytes=0)
    assert "secret" not in json.dumps(report)
    assert "url" not in report
    assert estimate.as_dict() == {"stage": "download", "media_bytes": 10,
                                   "additional_bytes": 20, "estimate_type": "metadata"}


def test_known_insufficient_download_never_starts_child(tmp_path, monkeypatch):
    monkeypatch.setattr(downloads, "_build_js_runtime_args", lambda *_: [])
    monkeypatch.setattr(downloads, "_build_ffmpeg_args", lambda *_: [])
    monkeypatch.setattr(downloads.subprocess, "Popen",
                        lambda *_a, **_k: pytest.fail("started media process"))
    def check(estimate):
        check_storage(estimate, tmp_path, task_limit_bytes=100, free_bytes=10000, reserve_bytes=0)
    with pytest.raises(StoragePreflightError) as error:
        downloads.run_download("https://youtu.be/synthetic", str(tmp_path),
                               storage_metadata={"filesize": 100}, storage_check=check,
                               download_subtitles=False, download_thumbnail=False)
    assert error.value.error_code == "disk_budget_insufficient"


def test_metadata_probe_is_private_then_blocks_media_child(tmp_path, monkeypatch):
    calls, messages = [], []
    monkeypatch.setattr(downloads, "_build_js_runtime_args", lambda *_: [])
    monkeypatch.setattr(downloads, "_build_ffmpeg_args", lambda *_: [])
    class Process:
        returncode = 0
        def __init__(self, command, **_options):
            calls.append(command)
            assert "--skip-download" in command
            self.stdout = io.StringIO(json.dumps({"filesize": 100, "url": "secret-query"}) + "\n")
        def poll(self): return self.returncode
        def wait(self, timeout=None): return self.returncode
    monkeypatch.setattr(downloads.subprocess, "Popen", Process)
    def check(estimate):
        check_storage(estimate, tmp_path, task_limit_bytes=100, free_bytes=10000, reserve_bytes=0)
    with pytest.raises(StoragePreflightError):
        downloads.run_download("https://youtu.be/synthetic", str(tmp_path),
            probe_storage_metadata=True, storage_check=check, emit=messages.append,
            download_subtitles=False, download_thumbnail=False)
    assert len(calls) == 1
    assert "--dump-single-json" in calls[0]
    assert "secret-query" not in "\n".join(messages)


def test_cancelled_download_does_not_start_metadata_or_media(tmp_path, monkeypatch):
    from pipeline.pipeline_manifest import PipelineCancelled
    monkeypatch.setattr(downloads.subprocess, "Popen",
                        lambda *_a, **_k: pytest.fail("started cancelled process"))
    with pytest.raises(PipelineCancelled):
        downloads.run_download("https://youtu.be/synthetic", str(tmp_path),
            probe_storage_metadata=True, cancel_check=lambda: True)


def test_network_probe_failure_is_unknown_forecast_then_normal_download_error(tmp_path, monkeypatch):
    calls, estimates = [], []
    monkeypatch.setattr(downloads, "_build_js_runtime_args", lambda *_: [])
    monkeypatch.setattr(downloads, "_build_ffmpeg_args", lambda *_: [])
    class Process:
        returncode = 1
        def __init__(self, command, **_options):
            calls.append(command)
            self.stdout = io.StringIO("ERROR: HTTP Error 400\n")
        def poll(self): return 1
        def wait(self, timeout=None): return 1
    monkeypatch.setattr(downloads.subprocess, "Popen", Process)
    with pytest.raises(RuntimeError) as error:
        downloads.run_download("https://youtu.be/synthetic", str(tmp_path),
            probe_storage_metadata=True, storage_check=estimates.append,
            download_subtitles=False, download_thumbnail=False)
    assert not isinstance(error.value, StoragePreflightError)
    assert "400" in str(error.value)
    assert len(calls) == 2
    assert estimates[0].estimate_type == "unknown"


def test_probe_reuses_authenticated_prefix_without_publishing_raw_json(tmp_path, monkeypatch):
    cookie = tmp_path / "synthetic-cookies.txt"
    cookie.write_text("synthetic", encoding="utf-8")
    calls, estimates, messages = [], [], []
    monkeypatch.setattr(downloads, "_build_js_runtime_args", lambda *_: [])
    monkeypatch.setattr(downloads, "_build_ffmpeg_args", lambda *_: [])
    class Process:
        returncode = 0
        def __init__(self, command, **options):
            calls.append(command)
            if "--dump-single-json" in command:
                self.stdout = io.StringIO(json.dumps({"filesize": 100, "url": "secret"}) + "\n")
            else:
                self.stdout = io.StringIO("")
                Path(options["cwd"], "synthetic.mp4").write_bytes(b"downloaded")
        def poll(self): return 0
        def wait(self, timeout=None): return 0
    monkeypatch.setattr(downloads.subprocess, "Popen", Process)
    artifacts = downloads.run_download("https://youtu.be/synthetic", str(tmp_path),
        cookies_file=str(cookie), proxy="http://synthetic.invalid:1234",
        probe_storage_metadata=True, storage_check=estimates.append, emit=messages.append,
        download_subtitles=False, download_thumbnail=False)
    assert Path(artifacts["video"]).read_bytes() == b"downloaded"
    assert len(calls) == 2
    assert all(command[command.index("--cookies") + 1] == str(cookie) for command in calls)
    assert all("--ignore-config" in command and "--no-plugin-dirs" in command for command in calls)
    assert estimates[0].media_bytes == 100
    assert "secret" not in "\n".join(messages)


def test_fallback_merge_can_block_before_child_without_losing_fragments(tmp_path, monkeypatch):
    fragment = tmp_path / "synthetic.f123.mp4"
    fragment.write_bytes(b"synthetic fragment")
    monkeypatch.setattr(downloads, "_installed_tool", lambda *_: "synthetic-ffmpeg")
    monkeypatch.setattr(downloads.subprocess, "Popen", lambda *_a, **_k: pytest.fail("started merge"))
    def check(estimate):
        check_storage(estimate, tmp_path, free_bytes=0, reserve_bytes=0)
    with pytest.raises(StoragePreflightError):
        downloads._merge_with_ffmpeg(tmp_path, "synthetic", cancel_check=lambda: False,
                                    storage_check=check)
    assert fragment.read_bytes() == b"synthetic fragment"


def burn_inputs(tmp_path):
    video, subtitle, output = (tmp_path / name for name in ("in.mp4", "in.srt", "out.mp4"))
    video.write_bytes(b"synthetic media")
    subtitle.write_text("1\n00:00:00,000 --> 00:00:01,000\n你好\n", encoding="utf-8")
    return burner.BurnRequest(video, subtitle, output)


def test_known_burn_space_failure_is_before_probe_or_capability(tmp_path, monkeypatch):
    request = burn_inputs(tmp_path)
    monkeypatch.setattr(burner, "check_burn_capability", lambda: pytest.fail("started capability process"))
    def check(_info):
        raise StoragePreflightError("disk_space_insufficient")
    with pytest.raises(burner.BurnError) as error:
        burner.burn_subtitles(request, storage_check=check)
    assert error.value.error_code == "disk_space_insufficient"
    assert not list(tmp_path.glob(".subtitle-burn-*"))


def setup_burn(tmp_path, monkeypatch):
    font = tmp_path / "font.ttf"
    font.write_bytes(b"synthetic font")
    monkeypatch.setattr(burner, "check_burn_capability", lambda: burner.BurnCapability(
        True, None, None, "fake-ffmpeg", "fake-ffprobe", burner.FontChoice("Synthetic", font)))
    monkeypatch.setattr(burner, "_probe_video", lambda *_: (1920, 1080, 18340.354))
    monkeypatch.setattr(burner, "select_encoder", lambda *_, **kwargs: burner.EncoderChoice("libx264", False))


def test_full_burn_forecast_blocks_renderer_before_staging(tmp_path, monkeypatch):
    request = burn_inputs(tmp_path)
    setup_burn(tmp_path, monkeypatch)
    monkeypatch.setattr(burner, "_run_ffmpeg", lambda *_a, **_k: pytest.fail("started renderer"))
    def check(info):
        estimate = estimate_burn_storage(**info)
        check_storage(estimate, tmp_path, free_bytes=1000000, reserve_bytes=0)
    with pytest.raises(burner.BurnError) as error:
        burner.burn_subtitles(request, storage_check=check)
    assert error.value.error_code == "disk_space_insufficient"
    assert not list(tmp_path.glob(".subtitle-burn-*"))


def test_enough_space_keeps_atomic_burn_and_audio_fallback(tmp_path, monkeypatch):
    request = burn_inputs(tmp_path)
    setup_burn(tmp_path, monkeypatch)
    checks, attempts = [], []
    def check(info):
        checks.append(info)
        check_storage(estimate_burn_storage(**info), tmp_path, free_bytes=10**12, reserve_bytes=0)
    def run(command, **kwargs):
        attempts.append(command)
        if command[command.index("-c:a") + 1] == "copy":
            kwargs["diagnostics"].append({"completed_seconds": 0, "stderr": "codec not currently supported in container"})
            return 1
        (kwargs["cwd"] / "output.tmp.mp4").write_bytes(b"rendered")
        return 0
    monkeypatch.setattr(burner, "_run_ffmpeg", run)
    result = burner.burn_subtitles(request, storage_check=check)
    assert result.output_path.read_bytes() == b"rendered"
    assert len(checks) >= 2
    assert len(attempts) == 2
    assert not list(tmp_path.glob(".subtitle-burn-*"))


def test_free_space_lost_between_attempts_does_not_repeat_whole_render(tmp_path, monkeypatch):
    request = burn_inputs(tmp_path)
    setup_burn(tmp_path, monkeypatch)
    calls = []
    def check(info):
        if calls:
            raise StoragePreflightError("disk_space_insufficient")
    def run(_command, **_kwargs):
        calls.append(True)
        _kwargs["diagnostics"].append({"completed_seconds": 0, "stderr": "codec not currently supported in container"})
        return 1
    monkeypatch.setattr(burner, "_run_ffmpeg", run)
    with pytest.raises(burner.BurnError) as error:
        burner.burn_subtitles(request, storage_check=check)
    assert error.value.error_code == "disk_space_insufficient"
    assert len(calls) == 1


def test_runtime_guard_stops_for_other_disk_writers_without_quota_exhaustion():
    from web.runtime_budget import DiskBudgetGuard
    calls, free = [], [100]
    guard = DiskBudgetGuard(lambda: 1, 10000, lambda: calls.append("quota"),
                            free_bytes=lambda: free[0],
                            on_disk_limit=lambda: calls.append("disk"), reserve_bytes=50)
    assert not guard.sample()
    free[0] = 49
    assert guard.sample()
    assert guard.reason == "disk_space_insufficient"
    assert calls == ["disk"]
    assert guard.sample()
    assert calls == ["disk"]


def test_runtime_guard_preserves_quota_priority_and_incoming_bytes():
    from web.runtime_budget import DiskBudgetGuard
    calls = []
    guard = DiskBudgetGuard(lambda: 90, 100, lambda: calls.append("quota"),
                            free_bytes=lambda: 0,
                            on_disk_limit=lambda: calls.append("disk"), reserve_bytes=50)
    assert guard.sample(11)
    assert guard.reason == "disk_budget_exceeded"
    assert calls == ["quota"]


def test_runtime_free_query_failure_blocks_writes_instead_of_guessing():
    from web.runtime_budget import DiskBudgetGuard
    calls = []
    def broken_free():
        raise OSError("synthetic inaccessible disk")
    guard = DiskBudgetGuard(lambda: 1, 1000, lambda: calls.append("quota"),
                            free_bytes=broken_free, on_disk_limit=lambda: calls.append("unknown"))
    assert guard.sample()
    assert guard.reason == "disk_space_unknown"
    assert calls == ["unknown"]
